# Сайт РНП Ozon: собирает данные ТОЛЬКО из API Ozon (Seller + Performance, ключи rnp-svodka/keys/ozon.txt)
# и кладёт их в шаблон template/ozon_rnp.html -> site/ozon/rnp.html. Формулы страницы — те же, что в РНП.
# Своё (чего у Ozon нет): себестоимость — seb.csv, налог — settings.json.
# Запуск: python -I build_ozon.py [ДАТА последнего дня, по умолчанию вчера по Москве]
import sys, json, csv, pathlib, collections, datetime as dt, time, math, re
from io import StringIO
from urllib.request import urlopen
sys.stdout.reconfigure(encoding='utf-8')
H = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(H))
import ozon_api as A
from rnp_site_lib import label_size, postings_day, accruals_day, msk_day, MSK
import margin_extra
import journal

BR_LAG, BR_WIN = 12, 21  # % выкупа и логистика — по закрытым заказам старше 12 дн за 21 день
now_msk = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + MSK
DATE = sys.argv[1] if len(sys.argv) > 1 else (now_msk.date() - dt.timedelta(days=1)).isoformat()
d1 = dt.date.fromisoformat(DATE)
previous_month = (d1.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
window_start = min(previous_month, d1 - dt.timedelta(days=29))
NDAYS = (d1 - window_start).days + 1
days = [(window_start + dt.timedelta(days=i)).isoformat() for i in range(NDAYS)]
last30 = set(days[-30:])
DI = {d: i for i, d in enumerate(days)}
CACHE = H / 'cache'
SET = json.loads((H / 'settings.json').read_text(encoding='utf-8'))
NALOG, TAXB = SET.get('nalog_pct', 6.0), SET.get('tax_base', 'paid')
PRICE_TAX = TAXB == 'price'   # налог с цены продавца со скидкой, до СПП (так в таблице ALLAMODA, лист «Юнит Юбаер»)
if PRICE_TAX: TAXB = 'paid'
t0 = time.time()
def log(*a): print(f'[{time.time() - t0:5.0f} c]', *a, flush=True)
def num(s):
    s = str(s if s is not None else '').replace('\xa0', '').replace(' ', '').replace(',', '.')
    try: return float(s) if s and s.lower() != 'none' else 0.0
    except ValueError: return 0.0
def chunks(a, n):
    for i in range(0, len(a), n): yield a[i:i + n]

# ---------- себестоимость (своя таблица) ----------
SEB = {}
with open(H / 'seb.csv', encoding='utf-8-sig', newline='') as f:
    for r in csv.DictReader(f, delimiter=';'):
        k = (r.get('артикул') or '').strip(); v = num(r.get('себес'))
        if k and v > 0: SEB[k] = v

# ---------- товары ----------
pids, last = [], ''
while True:
    j = A.seller('/v3/product/list', {'filter': {'visibility': 'ALL'}, 'last_id': last, 'limit': 1000})['result']
    pids += [x['product_id'] for x in j['items']]; last = j.get('last_id') or ''
    if not last or len(j['items']) < 1000: break
info = []
for c in chunks(pids, 1000): info += A.seller('/v3/product/info/list', {'product_id': [str(p) for p in c]})['items']
prices, cur = {}, ''
while True:
    j = A.seller('/v5/product/info/prices', {'filter': {'visibility': 'ALL'}, 'cursor': cur, 'limit': 1000})
    for x in j['items']: prices[x['product_id']] = x
    cur = j.get('cursor') or ''
    if not cur or len(j['items']) < 1000: break
stocks, cur = {}, ''
while True:
    j = A.seller('/v4/product/info/stocks', {'filter': {'visibility': 'ALL'}, 'cursor': cur, 'limit': 1000})
    for x in j['items']: stocks[x['product_id']] = {s['type']: s for s in x.get('stocks', [])}
    cur = j.get('cursor') or ''
    if not cur or len(j['items']) < 1000: break
SKUS = [x.get('sku') or (x.get('sources') or [{}])[0].get('sku') for x in info]
RATING = {}
for c in chunks([s for s in SKUS if s], 100):
    for p in A.seller('/v1/product/rating-by-sku', {'skus': c}).get('products', []): RATING[p['sku']] = round(p['rating'])
log('товаров', len(info), '| цен', len(prices), '| остатков', len(stocks), '| рейтингов', len(RATING))

# ---------- воронка и заказы по дням (Аналитика Ozon) ----------
MET = ['ordered_units', 'revenue', 'hits_view', 'session_view', 'hits_view_pdp', 'session_view_pdp', 'hits_tocart', 'hits_tocart_pdp', 'position_category']
FK = ['orders', 'rub', 'fv', 'fs', 'fpv', 'fps', 'fc', 'fcp', 'fpos']
AN = collections.defaultdict(dict)
date_windows = [(batch[0], batch[-1]) for batch in chunks(days, 30)]
for start, end in date_windows:
    off = 0
    while True:
        j = A.seller('/v1/analytics/data', {'date_from': start, 'date_to': end, 'metrics': MET, 'dimension': ['sku', 'day'], 'limit': 1000, 'offset': off})['result']
        for r in j['data']: AN[int(r['dimensions'][0]['id'])][r['dimensions'][1]['id']] = dict(zip(FK, r['metrics']))
        if len(j['data']) < 1000: break
        off += 1000
log('аналитика: SKU', len(AN))

# ---------- поиск: «Запросы моего товара» (/v1/analytics/product-queries) по дням ----------
# unique_view_users — сколько людей увидели товар в поисковой выдаче; view_conversion — % из них, кто открыл карточку.
# Это CTR именно из поиска (без каталога и рекомендаций); показы рекламы в поиске Ozon сюда тоже включает.
PQ = collections.defaultdict(dict)   # sku -> день -> [увидели в поиске, перешли из поиска]
pq_skus = [str(s) for s in SKUS if s]
def pq_day(day):
    f = CACHE / 'pq' / f'{day}.json'
    if f.exists() and (d1 - dt.date.fromisoformat(day)).days > 3: return json.loads(f.read_text(encoding='utf-8'))
    out = {}
    for c in chunks(pq_skus, 1000):
        page = 0
        while True:
            try:
                j = A.seller('/v1/analytics/product-queries', {'date_from': day + 'T00:00:00Z', 'date_to': day + 'T23:59:59Z',
                                                               'skus': c, 'page': page, 'page_size': 100})
            except RuntimeError as e:
                if 'no data for the specified period' in str(e): return None   # Ozon ещё не посчитал этот день — не кэшируем
                raise
            it = j.get('items') or []
            for x in it:
                v = num(x.get('unique_view_users')); out[str(x['sku'])] = [round(v), round(v * num(x.get('view_conversion')) / 100)]
            if len(it) < 100: break
            page += 1
    f.parent.mkdir(parents=True, exist_ok=True); f.write_text(json.dumps(out), encoding='utf-8')
    return out
try:
    PQ_DAYS = set()
    for d in days:
        r = pq_day(d)
        if r is None: continue
        PQ_DAYS.add(d)
        for s, v in r.items(): PQ[int(s)][d] = v
    log('поиск: SKU с показами в поиске', len(PQ), '| дней с данными', len(PQ_DAYS), 'из', len(days))
except Exception as e:
    log('поиск: «Запросы моего товара» не получены —', str(e)[:200]); PQ.clear()
if not sum(v.get(DATE, {}).get('orders', 0) for v in AN.values()):
    log('NO_DATA: за', DATE, 'в аналитике Ozon пока нет заказов — страницу не трогаю'); sys.exit(3)

# ---------- отправления: отмены, доехало, % выкупа ----------
first = min(days[0], (d1 - dt.timedelta(days=BR_LAG + BR_WIN)).isoformat())
alld = [(dt.date.fromisoformat(first) + dt.timedelta(days=i)).isoformat() for i in range((d1 - dt.date.fromisoformat(first)).days + 1)]
POST = {}
for d in alld:   # свежие 45 дней перекачиваем (статусы ещё меняются), старше — из кэша
    POST[d] = postings_day(CACHE / 'postings', d, refresh=(d1 - dt.date.fromisoformat(d)).days <= 45)
log('отправлений', sum(len(v) for v in POST.values()), 'за', len(alld), 'дн')

# ---------- возвраты (по дате возврата на склад) ----------
def returns_day(day, refresh):
    f = CACHE / 'returns' / f'{day}.json'
    if f.exists() and not refresh: return json.loads(f.read_text(encoding='utf-8'))
    d0 = dt.datetime.fromisoformat(day) - MSK
    flt = {'logistic_return_date': {'time_from': d0.strftime('%Y-%m-%dT%H:%M:%SZ'), 'time_to': (d0 + dt.timedelta(days=1, seconds=-1)).strftime('%Y-%m-%dT%H:%M:%SZ')}}
    out, lid = [], 0
    while True:
        j = A.seller('/v1/returns/list', {'filter': flt, 'limit': 500, 'last_id': lid})
        R = j.get('returns') or []
        out += [{'sku': r['product']['sku'], 'q': r['product'].get('quantity', 1), 'type': r.get('type'), 'pn': r.get('posting_number')} for r in R]
        if not j.get('has_next') or not R: break
        lid = R[-1]['id']
    f.parent.mkdir(parents=True, exist_ok=True); f.write_text(json.dumps(out, ensure_ascii=False), encoding='utf-8')
    return out
RET = {d: returns_day(d, refresh=(d1 - dt.date.fromisoformat(d)).days <= 3) for d in alld}
client_ret_pn = {r['pn'] for v in RET.values() for r in v if r['type'] != 'Cancellation'}   # вернули ПОСЛЕ выкупа
log('возвратов', sum(len(v) for v in RET.values()))

# ---------- реализация по дням: выкупы факт, цена клиенту, соинвест ----------
# Дневной отчёт Ozon доступен за 32 календарных дня, включая текущий день.
REALIZATION_PATH = '/v1/finance/realization/by-day'
REALIZATION_START = now_msk.date() - dt.timedelta(days=31)

def real_day(day):
    f = CACHE / 'realization' / f'{day}.json'
    date = dt.date.fromisoformat(day)
    old = (d1 - date).days > 7
    if date < REALIZATION_START or (old and f.exists()):
        return json.loads(f.read_text(encoding='utf-8')) if f.exists() else None
    try:
        rows = A.seller(REALIZATION_PATH, {
            'day': date.day, 'month': date.month, 'year': date.year,
        }).get('rows') or []
    except RuntimeError as error:
        # При отказе Ozon за отдельный день оставляем финансовый факт пустым
        # или берём последнюю успешную выгрузку. Остальной отчёт можно собрать.
        if not str(error).startswith(f'400 {A.SELLER}{REALIZATION_PATH}:'):
            raise
        log('реализация недоступна за', day, '(HTTP 400)')
        return json.loads(f.read_text(encoding='utf-8')) if f.exists() else None
    out = []
    for r in rows:
        dc, rc = r.get('delivery_commission'), r.get('return_commission')
        out.append({'sku': r['item']['sku'], 'sp': r.get('seller_price_per_instance') or 0,
                    'q': dc['quantity'] if dc else 0, 'cli': dc['amount'] if dc else 0, 'fee': dc.get('standard_fee', 0) if dc else 0,
                    'tot': dc.get('total', 0) if dc else 0, 'rq': rc['quantity'] if rc else 0})
    if rows:
        f.parent.mkdir(parents=True, exist_ok=True); f.write_text(json.dumps(out, ensure_ascii=False), encoding='utf-8')
    return out if rows else None
REAL = {d: real_day(d) for d in days}
log('реализация: дней с данными', sum(1 for v in REAL.values() if v))

# ---------- деньги кабинета по дням: логистика, хранение, услуги, штрафы ----------
def bal_day(day):
    f = CACHE / 'balance' / f'{day}.json'
    if f.exists() and (d1 - dt.date.fromisoformat(day)).days > 7: return json.loads(f.read_text(encoding='utf-8'))
    j = A.seller('/v1/finance/balance', {'date_from': day, 'date_to': day})
    sv = {x['name']: x['amount']['value'] for x in (j.get('cashflows') or {}).get('services', [])}
    f.parent.mkdir(parents=True, exist_ok=True); f.write_text(json.dumps(sv, ensure_ascii=False), encoding='utf-8')
    return sv
BAL = {d: bal_day(d) for d in days}
STORE_K = ('product_placement_in_ozon_warehouses',)
SVC_K = ('booking_space_and_staff_for_partial_shipment', 'processing_of_identified_surpluses_in_shipment', 'ozon_warehouse_pickup',
         'ozon_warehouse_pickup_assortment', 'temporary_placement_agent', 'goods_shelf_life_processing')   # приёмка, бронирование, излишки
def pick(sv, keys, pref=()):
    return round(-sum(v for k, v in sv.items() if k in keys or any(k.startswith(p) for p in pref)))
store = [pick(BAL[d], STORE_K) for d in days]
svc = [pick(BAL[d], SVC_K, ('supply_', 'acceptance', 'cargo_place', 'booking_')) for d in days]
pen = [round(-sum(v for k, v in BAL[d].items() if 'penalt' in k or 'fine' in k)) for d in days]
L_dir = -sum(BAL[d].get('logistics', 0) for d in days)
L_rev = -sum(BAL[d].get('reverse_logistics', 0) + BAL[d].get('partner_returns_cancellations_processing', 0) + BAL[d].get('decompensation_and_return_to_warehouse', 0) for d in days)

# ---------- реклама (Performance API) ----------
rows = []
for start, end in date_windows:
    rows.extend(A.perf('/api/client/statistics/daily/json', params={'dateFrom': start, 'dateTo': end})['rows'])
CL = {c['id']: c for c in A.perf('/api/client/campaign')['list']}
need = {r['id'] for r in rows if num(r['moneySpent']) or int(num(r['views'])) or int(num(r['orders']))}
OBJ = {}
for cid in need:
    try: OBJ[cid] = [int(o['id']) for o in A.perf(f'/api/client/campaign/{cid}/objects')['list']]
    except Exception: OBJ[cid] = []
BYSKU = {}
def sku_report(ids, start, end):
    u = A.perf('/api/client/statistics/json', {'campaigns': ids, 'dateFrom': start, 'dateTo': end, 'groupBy': 'DATE'})['UUID']
    for _ in range(90):
        st = A.perf(f'/api/client/statistics/{u}').get('state')
        if st == 'OK': break
        if st == 'ERROR': raise RuntimeError('отчёт Ozon с ошибкой')
        time.sleep(5)
    else:
        raise RuntimeError('отчёт Ozon не готов')
    rep = json.loads(A.perf('/api/client/statistics/report', params={'UUID': u}, raw=True).decode('utf-8'))
    if 'report' in rep: rep = {ids[0]: rep}
    for cid, body in rep.items():
        m = BYSKU.setdefault(cid, {}).setdefault((start, end), {})
        for x in (body.get('report') or {}).get('rows', []):
            d = dt.datetime.strptime(x['date'], '%d.%m.%Y').date().isoformat()
            a = m.setdefault((d, int(x['sku'])), [0.0, 0, 0, 0, 0.0])
            a[0] += num(x.get('moneySpent')); a[1] += int(num(x.get('views'))); a[2] += int(num(x.get('clicks')))
            a[3] += int(num(x.get('orders'))); a[4] += num(x.get('ordersMoney'))
window_by_day = {day: window for batch, window in zip(chunks(days, 30), date_windows) for day in batch}
for start, end in date_windows:
    multi = sorted({r['id'] for r in rows if start <= r['date'] <= end and len(OBJ.get(r['id'], [])) > 1})
    for c in chunks(multi, 10):
        try: sku_report(c, start, end)
        except Exception as e: log('отчёт по товарам не получен:', str(e)[:200])
ADS = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0, 0, 0, 0.0]))  # sku -> день -> [₽, показы, клики, заказы, выручка]
ADD = {d: {'spent': 0.0, 'views': 0, 'clicks': 0, 'orders': 0, 'ordrub': 0.0} for d in days}
nosku = collections.defaultdict(float)   # расход кампаний без товаров — раскладываем по заказам дня
for r in rows:
    cid, d = r['id'], r['date']
    if d not in DI: continue
    sp, vw, ck, od, om = num(r['moneySpent']), int(num(r['views'])), int(num(r['clicks'])), int(num(r['orders'])), num(r['ordersMoney'])
    a = ADD[d]; a['spent'] += sp; a['views'] += vw; a['clicks'] += ck; a['orders'] += od; a['ordrub'] += om
    sk = OBJ.get(cid) or []
    if not sk: nosku[d] += sp; continue
    report = BYSKU.get(cid, {}).get(window_by_day[d])
    if report is not None:
        for (dd, s), v in report.items():
            if dd == d:
                b = ADS[s][d]
                for i in range(5): b[i] += v[i]
        continue
    for s in sk:
        b = ADS[s][d]; b[0] += sp / len(sk); b[1] += vw / len(sk); b[2] += ck / len(sk); b[3] += od / len(sk); b[4] += om / len(sk)
for d, sp in nosku.items():
    tot = sum(AN[s].get(d, {}).get('orders', 0) for s in AN)
    if tot:
        for s in AN:
            o = AN[s].get(d, {}).get('orders', 0)
            if o: ADS[s][d][0] += sp * o / tot
log('реклама: кампаний', len(need), '| расход', round(sum(a['spent'] for a in ADD.values())))

# ---------- габариты упаковки из карточки Ozon (для литров по размерам) ----------
DIMS, last = {}, ''
try:
    while True:
        j = A.seller('/v4/product/info/attributes', {'filter': {'visibility': 'ALL'}, 'last_id': last, 'limit': 1000})
        for x in j.get('result') or []:
            k = {'mm': 1, 'cm': 10, 'in': 25.4}.get(x.get('dimension_unit') or 'mm', 1)
            d3 = [round(num(x.get(n)) * k) for n in ('depth', 'width', 'height')]
            if all(d3):
                w = num(x.get('weight')) * {'g': 1, 'kg': 1000, 'lb': 453.6}.get(x.get('weight_unit') or 'g', 1)
                DIMS[x['id']] = d3 + [round(w)]
        last = j.get('last_id') or ''
        if not last or len(j.get('result') or []) < 1000: break
    log('габариты: товаров', len(DIMS))
except Exception as e:   # габариты не должны ронять сборку РНП
    log('габариты не получены:', str(e)[:200])

# ---------- сборка по SKU ----------
def vweight(x): return num((prices.get(x['id']) or {}).get('volume_weight')) or 1.0
cnt = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0, 0, 0.0]))   # sku -> день -> [заказы, отмены, доехало, доехало ₽]
BR = collections.defaultdict(lambda: [0, 0])   # sku -> [закрытые заказы, выкуплено]
br_to = (d1 - dt.timedelta(days=BR_LAG)).isoformat(); br_from = (d1 - dt.timedelta(days=BR_LAG + BR_WIN)).isoformat()
for d, P in POST.items():
    for p in P:
        for sku, q, pr in p['items']:
            if d in DI:
                a = cnt[sku][d]; a[0] += q
                if p['st'] == 'cancelled': a[1] += q
                if p['st'] == 'delivered': a[2] += q; a[3] += pr * q
            if br_from < d <= br_to and p['st'] in ('delivered', 'cancelled'):
                b = BR[sku]; b[0] += q
                if p['st'] == 'delivered' and p['n'] not in client_ret_pn: b[1] += q
# 23.11.2026: куда ушли закрытые заказы того же окна (для плитки «Итог заказов»). Невыкуп на Ozon — статус «отменён»,
# а вернувшись на склад, он ещё и появляется в возвратах с типом Cancellation — поэтому «отмены + возвраты» > заказов.
# [выкупили и оставили, вернули после покупки, не забрали / отказ при получении, отменили до доставки, ещё не закрыт]
canc_ret_pn = {r['pn'] for v in RET.values() for r in v if r['type'] == 'Cancellation'}
OC = collections.defaultdict(lambda: [0, 0, 0, 0, 0])
for d, P in POST.items():
    if not (br_from < d <= br_to): continue
    for p in P:
        for sk, q, pr in p['items']:
            a = OC[sk]
            if p['st'] == 'delivered': a[1 if p['n'] in client_ret_pn else 0] += q
            elif p['st'] == 'cancelled': a[2 if p['n'] in canc_ret_pn else 3] += q
            else: a[4] += q
cab_bo = sum(b[0] for b in BR.values()); cab_bv = sum(b[1] for b in BR.values())
CAB_BR = round(cab_bv / cab_bo * 100, 1) if cab_bo else 30.0
retc = collections.defaultdict(lambda: collections.defaultdict(int))
for d in days:
    for r in RET[d]: retc[r['sku']][d] += r['q']
RS = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0.0, 0.0, 0.0, 0.0]))   # sku -> день -> [шт, наша цена ₽, клиент ₽, комиссия ₽, к выплате ₽]
for d, rr in REAL.items():
    for r in rr or []:
        if r['q']:
            a = RS[r['sku']][d]; a[0] += r['q']; a[1] += r['sp'] * r['q']; a[2] += r['cli']; a[3] += r['fee']; a[4] += r['tot']
cab_cli = sum(a[2] for v in RS.values() for day, a in v.items() if day in last30)
cab_sel = sum(a[1] for v in RS.values() for day, a in v.items() if day in last30)
CAB_CK = cab_cli / cab_sel if cab_sel else 1.0

# логистика по ФАКТУ начислений Ozon (/v1/finance/accrual/by-day): всё, что списано по отправлению (туда, последняя миля,
# обратно, приёмка возврата), делим на штуки. Выкупленная штука — dl, невыкуп (отменён, в т.ч. до отгрузки = 0 ₽) — nb.
# Берём закрытые заказы старше 12 дн за 21 день; мало штук у SKU (выкуп < 3, невыкуп < 5) — среднее кабинета.
acc_from = dt.date.fromisoformat(br_from)
CHG = collections.defaultdict(float)
for i in range((now_msk.date() - acc_from).days + 1):
    d = (acc_from + dt.timedelta(days=i)).isoformat()
    for pn, sk, q, sv in accruals_day(CACHE / 'accruals', d, refresh=(now_msk.date() - dt.date.fromisoformat(d)).days <= 7)['post']:
        CHG[(pn, sk)] += -sum(sv.values())
LG = collections.defaultdict(lambda: [0, 0.0, 0, 0.0])   # sku -> [выкуплено шт, ₽, невыкуп шт, ₽]
for d, P in POST.items():
    if not (br_from < d <= br_to): continue
    for p in P:
        for sk, q, pr in p['items']:
            c = CHG.get((p['n'], sk), 0.0); a = LG[sk]
            if p['st'] == 'delivered': a[0] += q; a[1] += c
            elif p['st'] == 'cancelled': a[2] += q; a[3] += c
cdl = sum(a[1] for a in LG.values()) / max(1, sum(a[0] for a in LG.values()))
cnb = sum(a[3] for a in LG.values()) / max(1, sum(a[2] for a in LG.values()))
log(f'логистика по факту: выкуп {cdl:.0f} ₽/шт, невыкуп {cnb:.0f} ₽/шт | выкуп кабинета {CAB_BR}% | доля оплаты клиентом {CAB_CK:.3f}')

nal = NALOG / 100
skus = []
for x in info:
    offer = x['offer_id']; sku = x.get('sku') or (x.get('sources') or [{}])[0].get('sku')
    label, size = label_size(offer)
    pr = prices.get(x['id'], {}); com = pr.get('commissions') or {}
    price = num((pr.get('price') or {}).get('price') or x.get('price'))
    mprice = num((pr.get('price') or {}).get('marketing_seller_price')) or price
    old = num((pr.get('price') or {}).get('old_price') or x.get('old_price'))
    st = stocks.get(x['id'], {}).get('fbo', {}); fbs_st = stocks.get(x['id'], {}).get('fbs', {})
    fbo = max(0, st.get('present', 0) - st.get('reserved', 0)); rsv = st.get('reserved', 0)
    fbs = max(0, fbs_st.get('present', 0) - fbs_st.get('reserved', 0))
    bo, bv = BR.get(sku, [0, 0])
    if bo >= 10 and bv >= 3: br, br_src = round(bv / bo * 100, 1), 'факт SKU'
    else: br, br_src = CAB_BR, 'факт кабинета'
    sv = RS.get(sku, {})
    recent = [a for day, a in sv.items() if day in last30]
    q30 = sum(a[0] for a in recent); sel30 = sum(a[1] for a in recent); cli30 = sum(a[2] for a in recent)
    ck = round(cli30 / sel30, 4) if sel30 and q30 >= 5 else round(CAB_CK, 4)
    if PRICE_TAX: ck = 1.0
    seb = SEB.get(offer) or SEB.get(label)
    seb_src = ('таблица себеса' if seb else None)
    comm_pct = com.get('sales_percent_fbo') or 0
    acq = num(pr.get('acquiring')) or round(price * 0.01)
    lg = LG.get(sku, [0, 0, 0, 0]); own_dl, own_nb = lg[0] >= 3, lg[2] >= 5
    dl = round(lg[1] / lg[0] if own_dl else cdl, 2); nb = round(lg[3] / lg[2] if own_nb else cnb, 2)
    logi_src = ('факт SKU' if own_dl and own_nb else 'факт кабинета' if not own_dl and not own_nb
                else f"выкуп: факт {'SKU' if own_dl else 'кабинета'}, невыкуп: факт {'SKU' if own_nb else 'кабинета'}")
    logi = round(dl + nb * (100 / max(br, 1) - 1), 2)
    nalog_u = round(nal * price * ck, 2) if TAXB == 'paid' else None
    u = {'price': price, 'price_list': price, 'discounted': mprice < price, 'price_src': '', 'comm_pct': comm_pct,
         'comm': round(price * comm_pct / 100, 2), 'delivery': com.get('fbo_deliv_to_customer_amount'), 'return_amt': com.get('fbo_return_flow_amount'),
         'acq': acq, 'payout': round(price - price * comm_pct / 100 - (com.get('fbo_deliv_to_customer_amount') or 0) - acq, 2),
         'seb': seb, 'seb_src': seb_src, 'dl_eff': dl, 'nb_eff': nb, 'logi_src': logi_src, 'client_k': ck,
         'logi_eff': logi, 'nalog_pct': NALOG, 'buyrate': br, 'br_o': bo, 'br_v': bv, 'oc': OC.get(sku, [0, 0, 0, 0, 0])}
    if mprice < price: u['price'] = mprice; u['price_list'] = price
    P = u['price']
    if TAXB != 'paid': nalog_u = round(max(0, P * (1 - comm_pct / 100) - acq - logi) * nal, 2)
    else: nalog_u = round(nal * P * ck, 2)
    u['nalog'] = nalog_u
    if seb:
        u['margin'] = round(P - P * comm_pct / 100 - acq - logi - nalog_u - seb, 2); u['margin_pct'] = round(u['margin'] / P * 100, 1) if P else None
    def mu_at(c):   # маржа на единицу при цене дня c (до рекламы)
        tax = nal * c * ck if TAXB == 'paid' else max(0, c * (1 - comm_pct / 100) - acq - logi) * nal
        return c * (1 - comm_pct / 100) - acq - logi - tax - seb
    g = {k: [0] * NDAYS for k in FK + ['vyk', 'vykrub', 'cancel', 'returns', 'cli_sum', 'sel_sum', 'cli_n', 'comm', 'logi', 'ad', 'chek', 'vykp']}
    g['vykf'] = [None] * NDAYS; g['vykfrub'] = [None] * NDAYS
    for d, m in AN.get(sku, {}).items():
        if d in DI:
            for k in FK: g[k][DI[d]] = m.get(k, 0) or 0
    if PQ:
        g['sqv'] = [0 if d in PQ_DAYS else None for d in days]; g['sqc'] = list(g['sqv'])   # None = Ozon ещё не отдал этот день
        for d, v in PQ.get(sku, {}).items():
            if d in DI: g['sqv'][DI[d]], g['sqc'][DI[d]] = v
    for d, i in DI.items():
        c = cnt[sku].get(d)
        if c: g['cancel'][i] = c[1]; g['vyk'][i] = c[2]; g['vykrub'][i] = round(c[3])
        g['returns'][i] = retc[sku].get(d, 0)
        if REAL[d] is not None:
            a = sv.get(d, [0, 0, 0, 0, 0]); g['vykf'][i] = a[0]; g['vykfrub'][i] = round(a[1])
            g['cli_sum'][i] = round(a[2], 2); g['sel_sum'][i] = round(a[1]); g['cli_n'][i] = a[0]
    adv = ADS.get(sku, {})
    has_own = any(v[1] or v[2] for v in adv.values())
    if has_own:
        for k in ('adviews', 'adclicks', 'adord', 'adrub'): g[k] = [0] * NDAYS
    for d, a in adv.items():
        if d in DI:
            i = DI[d]; g['ad'][i] = round(a[0], 2)
            if has_own: g['adviews'][i] = round(a[1]); g['adclicks'][i] = round(a[2]); g['adord'][i] = round(a[3]); g['adrub'][i] = round(a[4])
    if seb: g['marged'] = [0] * NDAYS; g['margp'] = [0] * NDAYS; g['marg'] = [0] * NDAYS; g['nalog'] = [0] * NDAYS
    for i in range(NDAYS):
        o = g['orders'][i]; chek = round(g['rub'][i] / o) if o else P
        g['chek'][i] = chek; vp = o * br / 100; g['vykp'][i] = round(vp, 2)
        g['comm'][i] = round(vp * u['comm']); g['logi'][i] = round(vp * logi)
        if seb:
            md = mu_at(chek); g['marged'][i] = round(md); g['margp'][i] = round(vp * md - g['ad'][i]); g['nalog'][i] = round(vp * nalog_u)
            a = sv.get(days[i])
            g['marg'][i] = round(sum([mu_at(a[1] / a[0]) * a[0]]) if a and a[0] else 0)
    fin = None
    if q30:
        fee30 = sum(a[3] for a in recent); tot30 = sum(a[4] for a in recent)
        fin = {'qty': q30, 'commPct': round(fee30 / sel30 * 100, 1) if sel30 else None, 'comm': round(fee30 / q30),
               'payout': round(tot30 / q30), 'soinvest': round((1 - cli30 / sel30) * 100, 1) if sel30 else None}
    o14 = sum(g['orders'][-14:])
    skus.append({'pid': x['id'], 'sku': sku, 'offer': offer, 'name': x.get('name'), 'img': (x.get('primary_image') or [None])[0],
                 'price': P, 'old': old, 'cur': 'RUB', 'fbo': fbo, 'rsv': rsv, 'fbs': fbs, 'buyrate': br, 'buyrate_src': br_src,
                 'finFact': fin, 'orders14': o14, 'ordrub14': sum(g['rub'][-14:]), 'archived': bool(x.get('is_archived') or x.get('is_autoarchived')),
                 'grid': g, 'rating': RATING.get(sku), 'unit': u, 'returns14': sum(g['returns'][-14:]),
                 'model': (x.get('model_info') or {}).get('model_id'), 'model_label': label, 'category': ((x.get('name') or '').split() or [''])[0], 'size': size,
                 'dims': DIMS.get(x['id'])})   # [длина, ширина, высота мм, вес г]
# в РНП показываем то, что живёт: есть остаток, заказы за доступный период или не архив
skus = [s for s in skus if not s['archived'] or s['fbo'] or sum(s['grid']['orders'])]

other_rate, other_total = margin_extra.apply(skus, days, BAL)
log(f'прочие расходы Ozon за {margin_extra.DAYS} дн: {other_total} ₽ = {other_rate} ₽ на выкуп (учтены в марже)')

# её просьба 30.11: показываем только артикулы из settings.json «only» (после прочих расходов, они делятся по всему кабинету)
ONLY = {a.strip().lower() for a in SET.get('only') or []}
if ONLY:
    skus = [s for s in skus if s['offer'].strip().lower() in ONLY]
    log('по списку из настроек оставлено артикулов', len(skus), 'из', len(ONLY))

# ---------- кабинет ----------
def col(k): return [sum((s['grid'][k][i] or 0) for s in skus) for i in range(NDAYS)]
def colnull(k): return [None if REAL[days[i]] is None else sum((s['grid'][k][i] or 0) for s in skus) for i in range(NDAYS)]
vykprub = [round(sum(s['grid']['vykp'][i] * s['grid']['chek'][i] for s in skus)) for i in range(NDAYS)]
cab_ad = [round(ADD[d]['spent'], 2) for d in days]
cab = {'orders': col('orders'), 'ordrub': col('rub'), 'vyk': col('vyk'), 'vykrub': col('vykrub'), 'cancel': col('cancel'), 'ad': cab_ad,
       'vykf': colnull('vykf'), 'vykfrub': colnull('vykfrub'), 'vykprub': vykprub,
       'logistics': [round(-sum(BAL[d].get(k, 0) for k in ('logistics', 'reverse_logistics',
                     'partner_returns_cancellations_processing', 'decompensation_and_return_to_warehouse')), 2) for d in days],
       'drr': [round(a / v * 100, 1) if v else None for a, v in zip(cab_ad, vykprub)]}
totals = {'orders': sum(cab['orders']), 'ordrub': round(sum(cab['ordrub'])), 'vyk': sum(cab['vyk']), 'vykrub': round(sum(cab['vykrub'])),
          'vykf': sum(v or 0 for v in cab['vykf']), 'vykfrub': round(sum(v or 0 for v in cab['vykfrub'])), 'cancel': sum(cab['cancel']),
          'ad': round(sum(cab_ad)), 'vykprub': round(sum(vykprub)), 'drr': round(sum(cab_ad) / sum(vykprub) * 100, 1) if sum(vykprub) else 0,
          'buyrate': CAB_BR, 'buyrate_src': 'факт кабинета', 'fbo': sum(s['fbo'] for s in skus), 'sku_n': len(skus),
          'svc': sum(svc), 'store': sum(store), 'pen': sum(pen)}
rats = [s['rating'] for s in skus if s['rating'] is not None and not s['archived']]
D = {'funnel': True, 'br_lag': BR_LAG, 'br_from': (dt.date.fromisoformat(br_from) + dt.timedelta(days=1)).isoformat(), 'br_to': br_to, 'asof': now_msk.strftime('%d.%m.%Y %H:%M'), 'days': days, 'cab': cab, 'sku': skus,
     'rating_avg': round(sum(rats) / len(rats)) if rats else None, 'svc': svc, 'store': store, 'pen': pen,
     'nalog_pct': NALOG, 'tax_base': TAXB, 'ad_daily': {d: {k: (round(v, 2) if isinstance(v, float) else v) for k, v in ADD[d].items()} for d in days},
     'totals': totals, 'currency': 'RUB', 'fx': {'rate': 1.0, 'fixed_rub': True}, 'no_hunter': True, 'seb_wb': True}

# ---------- журнал изменений карточек ----------
try:
    D['journal'] = journal.run(A, info, prices, skus, days, now_msk, log)
except Exception as e:   # журнал не должен ронять сборку РНП
    log('журнал изменений не обновился:', e)
    D['journal'] = journal._load(journal.DIR / 'changes.json', [])

# ---------- юнит-экономика из листа «ЮНИТ Ozon» ----------
def unit_ozon():
    url = 'https://docs.google.com/spreadsheets/d/12C9J9wrNg-nHQf_X64L0zaXzUgAN3GiOKWa8XysGyn8/export?format=csv&gid=1750368054'
    with urlopen(url, timeout=20) as response:
        content = response.read(1_048_577)
    if len(content) > 1_048_576:
        raise ValueError('Слишком большой CSV листа «ЮНИТ Ozon»')
    rows = csv.reader(StringIO(content.decode('utf-8-sig')))
    columns = [value.strip() for value in next(rows, [])]
    if len(columns) < 2 or columns[0].casefold() != 'артикул':
        raise ValueError('Не распознаны столбцы листа «ЮНИТ Ozon»')
    items = [(row + [''] * len(columns))[:len(columns)] for row in rows if row and row[0].strip()]
    return {'columns': columns, 'rows': items}

for attempt in range(2):
    try:
        D['unit_ozon'] = unit_ozon()
        break
    except Exception as e:
        if attempt == 0:
            time.sleep(3)
        else:
            log('Лист «ЮНИТ Ozon» не загрузился:', type(e).__name__)

# ---------- костюмы в действующих акциях ----------
def promo_money(value):
    if not isinstance(value, dict):
        return None
    amount = num(value.get('amount'))
    if not math.isfinite(amount) or amount <= 0:
        return None
    return {'amount': amount, 'currency': value.get('currency') or 'RUB'}


def promo_timestamp(value):
    if not value:
        return None
    stamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def collect_ozon_promos(catalog, as_of):
    suits = {str(s['pid']): s for s in catalog if not s['archived'] and re.search(
        r'\bкост(?:юм|[.\s_-]|$)', (s.get('name') or '') + ' ' + s['offer'], re.IGNORECASE)}
    result = {'rows': [], 'asof': as_of.astimezone(dt.timezone(MSK)).strftime('%d.%m.%Y %H:%M'),
              'status': 'ok'}
    if not suits:
        return result
    try:
        actions = A.seller('/v1/actions', None)['result']
    except Exception:
        result['status'] = 'unavailable'
        return result
    rows = result['rows']
    for action in actions:
        if action.get('participating_products_count') == 0 and not action.get('is_participating'):
            continue
        try:
            start = promo_timestamp(action.get('date_start'))
            end = promo_timestamp(action.get('date_end'))
            if not start or not end or not start <= as_of < end:
                continue
            cursor, seen_cursors, seen_products = '', set(), set()
            while True:
                page = A.seller('/v2/actions/products', {'action_id': action['id'], 'limit': 100, 'last_id': cursor})
                products = page['products']
                for item in products:
                    pid = str(item['id'])
                    suit = suits.get(pid)
                    if not suit or pid in seen_products or item.get('is_quarantined'):
                        continue
                    seen_products.add(pid)
                    website = item.get('website_prices') or {}
                    rows.append({'offer': suit['offer'], 'name': suit['name'], 'sku': suit['sku'],
                                 'action': action.get('title') or 'Акция Ozon',
                                 'action_id': action['id'], 'pid': item['id'],
                                 'voucher': bool(action.get('is_voucher_action')), 'ends_ms': int(end.timestamp()*1000),
                                 'ends': end.astimezone(dt.timezone(MSK)).strftime('%d.%m.%Y %H:%M'),
                                 'action_price': promo_money(item.get('action_price')),
                                 'buyer_price': promo_money(website.get('price'))})
                cursor = page.get('last_id') or ''
                if not cursor or not products:
                    break
                if cursor in seen_cursors:
                    raise ValueError('Ozon повторил указатель страницы акции')
                seen_cursors.add(cursor)
        except Exception:
            result['status'] = 'partial'
    return result


D['ozon_promos'] = collect_ozon_promos(skus, dt.datetime.now(dt.timezone.utc))

# ---------- страница ----------
tpl = (H / 'template' / 'ozon_rnp.html').read_text(encoding='utf-8')
dd = d1.strftime('%d.%m')
html = (tpl.replace('__D__', json.dumps(D, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/'), 1)
        .replace('__LIVE_TITLE__', f'Данные за {d1.strftime("%d.%m.%Y")} · страница собрана {D["asof"]} (МСК) · API Ozon')
        .replace('__LIVE__', dd))
out = H / 'site' / 'ozon'; out.mkdir(parents=True, exist_ok=True)
(out / 'rnp.html').write_text(html, encoding='utf-8')
(H / 'cache' / 'last_D.json').write_text(json.dumps(D, ensure_ascii=False), encoding='utf-8')
nos = sorted({s['model_label'] for s in skus if not s['unit']['seb'] and s['orders14'] >= 10})
log('готово:', out / 'rnp.html', '| SKU', len(skus), '| моделей', len({s['model_label'] for s in skus}))
if nos: log('нет себестоимости (маржа не считается):', ', '.join(nos))
