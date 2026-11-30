# Общий доступ к API Ozon: ключи из keys/ozon.txt, Seller API и Performance API (реклама). Ключи никуда не печатаются.
import json, time, pathlib, urllib.request, urllib.error, urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent   # ключи: <папка сайта>/keys/ozon.txt
SELLER = 'https://api-seller.ozon.ru'
PERF = 'https://api-performance.ozon.ru'


def keys():
    K = {}
    for ln in (ROOT / 'keys' / 'ozon.txt').read_text(encoding='utf-8-sig').splitlines():
        ln = ln.strip()
        if ln and not ln.startswith('#') and '=' in ln:
            k, v = ln.split('=', 1); K[k.strip()] = v.strip()
    return K


K = keys()


def _req(url, body=None, headers=None, method=None, raw=False, tries=4):
    data = None if body is None else json.dumps(body).encode()
    method = method or ('POST' if body is not None else 'GET')
    n429 = 0
    for i in range(tries + 8):   # запас попыток только для 429
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={'Content-Type': 'application/json', **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                b = r.read()
                return b if raw else json.loads(b.decode() or '{}')
        except urllib.error.HTTPError as e:
            t = e.read().decode('utf-8', 'replace')
            # 429 «лимит запросов»: лимит аналитики Ozon общий на кабинет (его тратят и другие сервисы) — ждём до ~8 минут
            # (23.11 сборка РНП дважды упала: 3 повтора за 42 с не хватило)
            if e.code == 429 and n429 < 9:
                n429 += 1; time.sleep(min(15 * n429, 90)); continue
            if e.code in (500, 502, 503, 504) and i - n429 < tries + 1:   # сбой на стороне Ozon: до 5 повторов, ~3 мин
                time.sleep(min(10 * (i - n429 + 1), 60)); continue
            raise RuntimeError(f'{e.code} {url.split("?")[0]}: {t[:300]}')
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:   # сеть моргнула: до 5 повторов, ~3 мин
            if i - n429 < tries + 1: time.sleep(min(10 * (i - n429 + 1), 60)); continue
            raise


def seller(path, body):
    return _req(SELLER + path, body, {'Client-Id': K['OZON_CLIENT_ID'], 'Api-Key': K['OZON_API_KEY']})


_tok = [None, 0]


def perf(path, body=None, params=None, method=None, raw=False):
    if not _tok[0] or time.time() > _tok[1]:
        j = _req(PERF + '/api/client/token', {'client_id': K['OZON_PERF_CLIENT_ID'],
                                               'client_secret': K['OZON_PERF_CLIENT_SECRET'],
                                               'grant_type': 'client_credentials'})
        _tok[0] = j['access_token']; _tok[1] = time.time() + int(j.get('expires_in', 1800)) - 120
    url = PERF + path + ('?' + urllib.parse.urlencode(params, doseq=True) if params else '')
    return _req(url, body, {'Authorization': 'Bearer ' + _tok[0]}, method, raw)
