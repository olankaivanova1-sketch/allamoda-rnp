# Общие куски для сайта РНП Ozon: разбор артикула на модель и размер, отправления с кэшем по дням.
# Всё берётся из API Ozon (tools/ozon_api.py, ключи keys/ozon.txt).
import re, json, pathlib, datetime as dt
import ozon_api as A

MSK = dt.timedelta(hours=3)
SZ = r'(?:\d{2}(?:-\d{2})?|(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|5XL)(?:[-/](?:XXS|XS|S|M|L|XL|XXL|2XL|3XL))?)'
DUB = r'(?:ДУБЛЬ|[Дд]убль)'
LBL = re.compile(r'^(?P<m>.*?\S)\s*(?:-\s*|\s+)(?P<s>' + SZ + r')(?P<d>\s+' + DUB + r')?\s*$')


def label_size(offer):
    """'Куртка-Беж-44 ДУБЛЬ' -> ('Куртка-Беж ДУБЛЬ', '44'); без размера -> (offer, '—')"""
    o = offer.strip()
    m = LBL.match(o)
    if not m: return o, '—'
    lab = m.group('m').rstrip(' -')
    if m.group('d'): lab += ' ' + m.group('d').strip()
    return lab, m.group('s')


def msk_day(ts):
    return (dt.datetime.fromisoformat(ts.replace('Z', '+00:00')) + MSK).date().isoformat()


def postings_day(cache_dir, day, refresh):
    """Все FBO и FBS отправления, созданные в этот день по Москве. Кэш — cache_dir/<день>.json."""
    f = pathlib.Path(cache_dir) / f'{day}.json'
    if f.exists() and not refresh:
        return json.loads(f.read_text(encoding='utf-8'))
    d0 = dt.datetime.fromisoformat(day) - MSK
    since = d0.strftime('%Y-%m-%dT%H:%M:%SZ'); to = (d0 + dt.timedelta(days=1, seconds=-1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    out = []
    for path, sch in (('/v3/posting/fbo/list', 'fbo'), ('/v4/posting/fbs/list', 'fbs')):
        cur = ''
        while True:
            b = {'dir': 'ASC', 'filter': {'since': since, 'to': to}, 'limit': 100}
            if cur: b['cursor'] = cur
            try: j = A.seller(path, b)
            except RuntimeError as e:
                if sch == 'fbs': break   # у кабинета нет FBS
                raise
            for p in j.get('postings') or []:
                out.append({'n': p['posting_number'], 'st': p['status'], 'sch': sch,
                            'items': [[it['sku'], it['quantity'], float(it['price']['amount'] if isinstance(it['price'], dict) else it['price'])] for it in p['products']]})
            cur = j.get('cursor')
            if not j.get('has_next') or not cur: break
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(out, ensure_ascii=False), encoding='utf-8')
    return out


def accruals_day(cache_dir, day, refresh):
    """Начисления Ozon за день (/v1/finance/accrual/by-day): логистика по отправлениям и SKU.
    В кэш кладём только нужное: [номер отправления, sku, шт, {type_id: ₽}] + прочие начисления дня по типам."""
    f = pathlib.Path(cache_dir) / f'{day}.json'
    if f.exists() and not refresh:
        return json.loads(f.read_text(encoding='utf-8'))
    post, other, lid = [], {}, ''
    while True:
        b = {'date': day}
        if lid: b['last_id'] = lid
        j = A.seller('/v1/finance/accrual/by-day', b)
        acc = j.get('accruals') or []
        for a in acc:
            p = a.get('posting')
            if p:
                for it in p.get('products') or []:
                    sv = {}
                    for s in ((it.get('delivery') or {}).get('services') or []):
                        sv[s['type_id']] = sv.get(s['type_id'], 0) + float(s['accrued']['amount'])
                    if sv: post.append([a.get('unit_number'), it.get('sku'), it.get('quantity') or 1, sv])
            for blk in ((a.get('item_fees') or {}).get('fees') or []):
                for s in blk.get('fees') or []:
                    k = str(s['type_id']); other[k] = other.get(k, 0) + float(s['accrued']['amount'])
            nf = a.get('non_item_fee')
            if nf:
                for s in (nf.get('fees') or nf.get('services') or []):
                    if isinstance(s, dict) and 'type_id' in s:
                        k = str(s['type_id']); other[k] = other.get(k, 0) + float((s.get('accrued') or {}).get('amount', 0))
        lid = j.get('last_id') or ''
        if not acc or not lid or len(acc) < 1000: break
    out = {'post': post, 'other': other}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(out, ensure_ascii=False), encoding='utf-8')
    return out
