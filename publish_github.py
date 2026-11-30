# Шифрует готовую страницу РНП и кладёт её в папку publish/ для GitHub Pages.
# Данные внутри страницы — AES-256-GCM. Ключ страницы (случайный, хранится только здесь: keys/site_key.bin)
# для каждого пользователя из login.txt завёрнут ключом из его логина+пароля (PBKDF2-SHA256, 600 000 повторов).
# Без логина и пароля страница — набор символов. API-ключи Ozon сюда не попадают.
# Запуск: python -I publish_github.py [--push]
import sys, os, json, base64, hashlib, pathlib, subprocess, re
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / 'lib'))   # библиотека шифрования лежит рядом, ставить ничего не нужно
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
sys.stdout.reconfigure(encoding='utf-8')
H = pathlib.Path(__file__).resolve().parent
ITER = 600_000
b64 = lambda b: base64.b64encode(b).decode()


def users():
    U = {}
    for ln in (H / 'login.txt').read_text(encoding='utf-8-sig').splitlines():
        ln = ln.strip()
        if ln and not ln.startswith('#') and '=' in ln:
            k, v = ln.split('=', 1)
            if k.strip() and v.strip(): U[k.strip().lower()] = v.strip()
    if not U: sys.exit('login.txt пуст')
    return U


def site_key():
    f = H / 'keys' / 'site_key.bin'
    if not f.exists():
        f.parent.mkdir(exist_ok=True); f.write_bytes(os.urandom(32))
    return f.read_bytes()


def kek(login, pwd, salt):
    return PBKDF2HMAC(hashes.SHA256(), 32, salt, ITER).derive((login + '\n' + pwd).encode('utf-8'))


print('1/4 читаю страницу', flush=True)
page = (H / 'site' / 'ozon' / 'rnp.html').read_text(encoding='utf-8').replace('src="../echarts.min.js"', 'src="echarts.min.js"')
dek = site_key()
iv = os.urandom(12)
ct = AESGCM(dek).encrypt(iv, page.encode('utf-8'), None)
salt = os.urandom(16)
slots = {}
print('2/4 шифрую', flush=True)
for login, pwd in users().items():
    lid = hashlib.sha256(salt + login.encode('utf-8')).hexdigest()[:24]   # логин в открытом виде не храним
    wiv = os.urandom(12)
    slots[lid] = b64(wiv) + '.' + b64(AESGCM(kek(login, pwd, salt)).encrypt(wiv, dek, None))
live = re.search(r'<span class="live" title="([^"]*)"', page)
meta = {'salt': b64(salt), 'iter': ITER, 'slots': slots, 'iv': b64(iv), 'kid': hashlib.sha256(dek).hexdigest()[:12]}
tpl = (H / 'template' / 'login.html').read_text(encoding='utf-8')
html = tpl.replace('__META__', json.dumps(meta)).replace('__DATA__', b64(ct))
out = H / 'publish'; out.mkdir(exist_ok=True)
(out / 'index.html').write_text(html, encoding='utf-8')
(out / '.nojekyll').write_text('', encoding='utf-8')
(out / 'robots.txt').write_text('User-agent: *\nDisallow: /\n', encoding='utf-8')
ec = out / 'echarts.min.js'
if not ec.exists(): ec.write_bytes((H / 'site' / 'echarts.min.js').read_bytes())
for leak in ['const D=']:   # в опубликованном файле не должно быть ни одного открытого слова из данных
    if leak in html or leak.encode('utf-8') in ct: sys.exit('в странице найден открытый текст: ' + leak)
print('страница зашифрована:', out / 'index.html', f'{len(html) / 1e6:.1f} МБ', '| пользователей', len(slots))

if '--push' in sys.argv:
    print('3/4 отправляю на GitHub', flush=True)
    def git(*a): return subprocess.run(['git', '-C', str(out), *a], check=True, capture_output=True, text=True, encoding='utf-8').stdout
    # без истории: каждый раз один свежий коммит, старые версии с GitHub уходят
    git('checkout', '--orphan', 'tmp'); git('add', '-A'); git('commit', '-q', '-m', 'РНП Ozon')
    subprocess.run(['git', '-C', str(out), 'branch', '-D', 'main'], capture_output=True)
    git('branch', '-m', 'main'); git('push', '-q', '-f', 'origin', 'main')
    print('4/4 опубликовано', flush=True)
