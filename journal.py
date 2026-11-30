# Журнал изменений карточек для РНП. При каждой сборке снимает карточки (фото по порядку, название, описание,
# рич-контент, видео, цена), сравнивает с прошлым снимком и дописывает изменения по дням.
# Хранится в journal/ (не в cache — это не восстановить из API): state.json — последний снимок, changes.json — все изменения.
# История с 10.11 до запуска журнала перенесена из ежедневной сводки (rnp-svodka/gallery).
import json, re, hashlib, pathlib, datetime as dt, urllib.request
from concurrent.futures import ThreadPoolExecutor

H = pathlib.Path(__file__).resolve().parent
DIR = H / 'journal'
SVODKA = H / 'no_svodka'   # у ALLAMODA своей сводки нет, чужую историю не берём


def _load(p, default):
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default


def _save(p, v):
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(v, ensure_ascii=False), encoding='utf-8')
    tmp.replace(p)


def _photo_id(url):
    m = re.search(r'/(\d+)\.\w+$', url)
    return m.group(1) if m else url


def _digest(url):
    """Отпечаток самой картинки: Ozon может дать той же фотографии новый адрес."""
    small = re.sub(r'/([^/]+\.\w+)$', r'/wc100/\1', url)
    for u in (small, url):
        try:
            req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'})
            return hashlib.sha1(urllib.request.urlopen(req, timeout=25).read()).hexdigest()[:15]
        except Exception:
            pass
    return None


def history_from_svodka(skus):
    """Однократный перенос: что заметила сводка (только фото, только Ozon)."""
    try:
        changes = json.loads((SVODKA / 'gallery' / 'changes.json').read_text(encoding='utf-8'))
        urls = {h: u for u, h in json.loads((SVODKA / 'photos' / 'gal_urls.json').read_text(encoding='utf-8')).items()}
    except OSError:
        return []
    snaps, out = {}, []
    for c in changes:
        if not c['key'].startswith('oz:'):
            continue
        model = c['key'][3:]
        sizes = c.get('sizes') or ['']
        lists = []
        for day in (c['prev_snapshot'], c['date']):
            if day not in snaps:
                snaps[day] = _load(SVODKA / 'gallery' / f'{day}.json', {})
            g = snaps[day]
            lists.append(g.get(f"{c['key']}:{sizes[0]}") or g.get(c['key']) or [])
        before, after = ([urls[h] for h in lst if h in urls] for lst in lists)
        if not before or not after or before == after:
            continue
        for s in skus:
            if s['model_label'] == model and (sizes == [''] or str(s['size']) in sizes):
                out.append({'d': c['date'], 'offer': s['offer'], 'model': model, 'size': s['size'],
                            'from': c.get('seen_prev'), 'to': c.get('seen_now'), 'pb': before, 'pa': after, 'f': []})
    return out


def keep_ctr(changes, skus, days):
    """CTR рекламы до и после замены главного фото записываем в сам журнал: в таблице РНП только 30 дней,
    а журнал хранится всегда. cb — 3 дня до, ca — до 3 дней после: [дней, показы, клики]."""
    grid = {s['offer']: s['grid'] for s in skus}
    for e in changes:
        g = grid.get(e['offer'])
        if not g or not e.get('pa') or e['pb'][0] == e['pa'][0] or e['d'] not in days:
            continue
        i = days.index(e['d'])
        for k, rng in (('cb', range(i - 3, i)), ('ca', range(i + 1, i + 4))):
            ok = [n for n in rng if 0 <= n < len(days)]
            if ok and len(ok) >= e.get(k, [0])[0]:   # неполное окно не затирает уже записанное полное
                e[k] = [len(ok), sum((g.get('adviews') or {}) and g['adviews'][n] or 0 for n in ok),
                        sum((g.get('adclicks') or {}) and g['adclicks'][n] or 0 for n in ok)]


def keep_photos(changes, snap):
    """Копии всех фото, которые когда-либо стояли в карточках: если Ozon удалит старую картинку, она останется у нас."""
    folder = DIR / 'photos'
    folder.mkdir(exist_ok=True)
    urls = [u for rec in snap.values() for u in rec['photos']] + [u for e in changes for u in e.get('pb', []) + e.get('pa', [])]
    todo = {_photo_id(u): u for u in urls if not (folder / f'{_photo_id(u)}.jpg').exists()}

    def get(item):
        pid, url = item
        try:
            req = urllib.request.Request(re.sub(r'/([^/]+\.\w+)$', r'/wc250/\1', url), headers={'User-Agent': 'Mozilla/5.0'})
            (folder / f'{pid}.jpg').write_bytes(urllib.request.urlopen(req, timeout=25).read())
        except Exception:
            pass
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(get, todo.items()))


def snapshot(A, info, prices, skus):
    by_pid = {s['pid']: s for s in skus}
    attrs = {}
    ids = [str(p) for p in by_pid]
    for i in range(0, len(ids), 1000):
        j = A.seller('/v4/product/info/attributes', {'filter': {'product_id': ids[i:i + 1000], 'visibility': 'ALL'}, 'limit': 1000})
        for x in j.get('result', []):
            attrs[x['id']] = x
    out = {}
    for x in info:
        s = by_pid.get(x['id'])
        if not s:
            continue
        main = x.get('primary_image') or []
        prim = [u for u in ([main] if isinstance(main, str) else main) if u][:1]
        photos = prim + [u for u in (x.get('images') or []) if not prim or _photo_id(u) != _photo_id(prim[0])]
        rec = {'model': s['model_label'], 'size': s['size'], 'photos': photos, 'name': x.get('name') or ''}
        a = attrs.get(x['id'])
        if a is not None:   # если Ozon не отдал характеристики, эти поля не сравниваются
            val = lambda n: '\n'.join(sorted(v.get('value') or '' for t in a.get('attributes') or [] if t.get('id') == n for v in t.get('values') or []))
            rec['descr'] = val(4191)
            rec['rich'] = val(11254)
            rec['video'] = sorted(v.get('value') or '' for t in a.get('complex_attributes') or [] for v in t.get('values') or []
                                  if str(v.get('value', '')).startswith('http'))
        p = (prices.get(x['id']) or {}).get('price') or {}
        price = p.get('marketing_seller_price') or p.get('price')
        if price:
            rec['price'] = round(float(price))
        out[s['offer']] = rec
    return out


def compare(old, new, digests):
    """Что изменилось в одной карточке: фото (списки «было/стало») и прочие поля."""
    ev = {'f': []}
    key = lambda u: digests.get(_photo_id(u)) or _photo_id(u)
    if old['photos'] and new['photos'] and [key(u) for u in old['photos']] != [key(u) for u in new['photos']]:
        # одинаковым картинкам даём один адрес, чтобы страница не приняла новый адрес за новое фото
        same = {key(u): u for u in old['photos']}
        ev['pb'] = old['photos']
        ev['pa'] = [same.get(key(u), u) for u in new['photos']]
    for k, label in (('name', 'Название'), ('descr', 'Описание'), ('rich', 'Рич-контент'), ('video', 'Видео'), ('price', 'Цена')):
        if k not in old or k not in new or old[k] == new[k]:
            continue
        if k in ('name', 'descr'):
            ev['f'].append([label, old[k][:3000], new[k][:3000]])
        elif k == 'price':
            ev['f'].append([label, f'{old[k]} ₽', f'{new[k]} ₽'])
        else:
            ev['f'].append([label, 'было' if old[k] else 'не было', ('изменили' if old[k] else 'добавили') if new[k] else 'убрали'])
    return ev if ev.get('pa') or ev['f'] else None


def run(A, info, prices, skus, days, now, log):
    DIR.mkdir(exist_ok=True)
    state = _load(DIR / 'state.json', None)
    changes = _load(DIR / 'changes.json', None)
    if changes is None:
        changes = history_from_svodka(skus)
        log('журнал: перенесено из сводки записей', len(changes))
    snap = snapshot(A, info, prices, skus)
    digests = _load(DIR / 'digests.json', {})
    todo = {}
    for rec in snap.values():
        for u in rec['photos']:
            if _photo_id(u) not in digests:
                todo[_photo_id(u)] = u
    with ThreadPoolExecutor(8) as ex:
        for pid, d in zip(todo, ex.map(_digest, todo.values())):
            if d:
                digests[pid] = d
    new_events = 0
    if state:
        prev_at = dt.datetime.fromisoformat(state['at'])
        # заметили на следующий день — значит меняли, скорее всего, вчера
        day = now.date() if prev_at.date() == now.date() else now.date() - dt.timedelta(days=1)
        for offer, rec in snap.items():
            old = state['cards'].get(offer)
            if not old:
                continue
            ev = compare(old, rec, digests)
            if ev:
                changes.append({'d': day.isoformat(), 'offer': offer, 'model': rec['model'], 'size': rec['size'],
                                'from': prev_at.strftime('%d.%m %H:%M'), 'to': now.strftime('%d.%m %H:%M'), **ev})
                new_events += 1
        for offer, rec in state['cards'].items():   # карточку или поле временно не отдали — помним прошлое
            snap[offer] = {**rec, **snap.get(offer, {})}
    keep_ctr(changes, skus, days)
    keep_photos(changes, snap)
    _save(DIR / 'changes.json', changes)
    _save(DIR / 'digests.json', digests)
    _save(DIR / 'state.json', {'at': now.isoformat(timespec='seconds'), 'cards': snap})
    log(f'журнал: карточек {len(snap)}, новых изменений {new_events}, всего записей {len(changes)}')
    return changes
