# Сбор РНП ALLAMODA на сервере GitHub. Ключи и пароль берутся из секретов репозитория.
# Репозиторий и журналы запусков открытые, поэтому цифры из сборки в журнал не выводятся.
import os, sys, json, base64, hashlib, pathlib, subprocess, re
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
H = pathlib.Path(__file__).resolve().parent
NEED = ['OZON_CLIENT_ID', 'OZON_API_KEY', 'OZON_PERF_CLIENT_ID', 'OZON_PERF_CLIENT_SECRET', 'SITE_PASSWORD']
miss = [k for k in NEED if not os.environ.get(k, '').strip()]
if miss: sys.exit('Не заполнены секреты репозитория: ' + ', '.join(miss))
env = {k: os.environ[k].strip() for k in NEED}
# защита: собираем только кабинет ALLAMODA (сверяем номер кабинета), с ключами другого кабинета сборка не пойдёт
if hashlib.sha256(env['OZON_CLIENT_ID'].encode()).hexdigest() != 'd8b5a46cde3efb73fdc367b5dceff98a97360e27c61e09d90c315956907e7fab':
    sys.exit('Это ключи не от кабинета ALLAMODA. Проверьте секрет OZON_CLIENT_ID.')
for d in ('keys', 'cache', 'journal', 'state', 'site/ozon', 'publish', 'template'): (H / d).mkdir(parents=True, exist_ok=True)
# в репозитории файлы лежат в одной папке, раскладываем по местам
for name, d in (('ozon_rnp.html', 'template'), ('login.html', 'template'), ('echarts.min.js', 'site')):
    if (H / name).exists(): (H / d / name).write_bytes((H / name).read_bytes())
(H / 'keys' / 'ozon.txt').write_text(''.join(f'{k}={env[k]}\n' for k in NEED[:4]), encoding='utf-8')
access_password = os.environ.get('RNP_ACCESS_PASSWORD', '').strip()
(H / 'login.txt').write_text('allamoda=' + (access_password or env['SITE_PASSWORD']) + '\n', encoding='utf-8')
journal_key = hashlib.pbkdf2_hmac('sha256', env['SITE_PASSWORD'].encode(), b'allamoda-rnp-site-key', 600_000)
site_key = hashlib.pbkdf2_hmac('sha256', access_password.encode(), b'allamoda-rnp-access-key', 600_000) if access_password else journal_key
(H / 'keys' / 'site_key.bin').write_bytes(site_key)
seb = os.environ.get('SEB_CSV', '').strip() or 'артикул;себес'
(H / 'seb.csv').write_text(seb + '\n', encoding='utf-8-sig')

# журнал изменений карточек хранится в репозитории только зашифрованным
STATE = H / 'state' / 'journal.enc'
if STATE.exists():
    b = STATE.read_bytes()
    try:
        for name, text in json.loads(AESGCM(journal_key).decrypt(b[:12], b[12:], None)).items():
            (H / 'journal' / pathlib.Path(name).name).write_text(text, encoding='utf-8')
    except Exception:
        print('Прошлый журнал изменений не открылся (меняли пароль?), начинаю заново.')


def run(script):
    r = subprocess.run([sys.executable, str(H / script)], capture_output=True, text=True, encoding='utf-8', errors='replace',
                       env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    if r.returncode not in (0, 3):
        err = r.stderr or ''
        api = re.findall(r'RuntimeError: (\d{3}) (https://\S+?):', err)
        kind = re.findall(r'^(\w+(?:Error|Exception))\b', err, re.M)
        where = re.findall(r'File ".*?([\w.]+\.py)", line (\d+)', err)
        sys.exit(f'{script}: ошибка {kind[-1] if kind else r.returncode} {api[-1] if api else ""} {where[-1] if where else ""}')
    return r.returncode


def output(k, v):
    f = os.environ.get('GITHUB_OUTPUT')
    if f:
        with open(f, 'a') as o: o.write(f'{k}={v}\n')


if run('build_ozon.py') == 3:
    print('У Ozon ещё нет данных за вчера. Страницу не меняю, попробую в следующий запуск.')
    output('ready', 'no'); sys.exit(0)
run('publish_github.py')
files = {p.name: p.read_text(encoding='utf-8') for p in (H / 'journal').glob('*.json')}
iv = os.urandom(12)
STATE.write_bytes(iv + AESGCM(journal_key).encrypt(iv, json.dumps(files).encode(), None))
output('ready', 'yes')
print('Страница собрана и зашифрована.')
