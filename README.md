# HDrezka CLI для Synology

Консольний завантажувач фільмів/серіалів з HDrezka: вибір озвучки, максимальна
доступна якість (з урахуванням Premium-акаунта), серії, субтитри, докачування
після обриву. Лише stdlib Python 3.8+, працює прямо на DSM.

## Чому CLI, а не плагін

- **Download Master (WestByte)** — Windows-програма; на Synology її немає, її
  плагіни до DSM не переносяться.
- **Synology Download Station** не вміє розбирати сторінки HDrezka, обирати
  озвучку/серію і не тягне HLS з вибором дорожки. Її «плагіни» — це лише
  пошукові модулі (`.dlm`), а не екстрактори стрімінгу.
- HDrezka віддає **прямі MP4-посилання** на CDN (кілька дзеркал на якість).
  Тому CLI сам вибирає озвучку/якість і качає MP4 з докачуванням. За потреби
  посилання можна віддати Download Station: `--url-only`.

Важливо: `1080p Ultra` (і іноді `4K`/`2K`) на сайті позначені Premium. Без
Premium-акаунта CDN віддає замість фільму короткий тизер (~7.6 MB). Скрипт
такі якості в режимі `best` пропускає і бере найвищу звичайну (зазвичай 1080p).

## Запуск на NAS

Файли лежать у `/volume1/docker/opencode/home/opencode/hdrezka/`.

```bash
cd /volume1/docker/opencode/home/opencode/hdrezka

# пошук
python3 hdrezka.py search "матрица"

# що є: озвучки, серії, якості та розміри, субтитри
python3 hdrezka.py info "https://hdrezka.me/films/fiction/981-matrica-1999-latest.html"
python3 hdrezka.py info "матрица" -t "Дубляж"

# фільм: інтерактивно запитає озвучку і якість
python3 hdrezka.py download "матрица"

# фільм без інтерактиву: озвучка №1 зі списку, найкраща доступна якість
python3 hdrezka.py download <url> -t 1 -q best --subs ru,ua

# серіал: сезон 1, серії 1-5, усі доступні субтитри
python3 hdrezka.py download <url> -t "Дубляж" -q 1080p -s 1 -e 1-5 --subs all

# увесь серіал
python3 hdrezka.py download <url> --all --subs all

# куди зберігати (типово /volume1/Download)
python3 hdrezka.py download <url> -o /volume1/Download/Фільми

# лише прямі MP4-URL (для Download Station / Download Master / curl)
python3 hdrezka.py download <url> -t 1 -q 1080p --url-only > urls.txt
```

Зручний аліас (за бажанням):

```bash
alias hz='python3 /volume1/docker/opencode/home/opencode/hdrezka/hdrezka.py'
```

Якщо зручніше запускати з контейнера opencode, шлях той самий:
`/root/opencode/hdrezka/hdrezka.py` (але тека `/volume1/Download` доступна
лише з хоста NAS, тому для запису туди запускайте на NAS).

## Premium / вхід

Без входу доступні 360p–1080p. Для `1080p Ultra`/`4K`/`2K` потрібен Premium:

```bash
python3 hdrezka.py download <url> --login user@example.com --password '...'
# або без пароля в історії:
HDREZKA_LOGIN=user@example.com HDREZKA_PASSWORD='...' python3 hdrezka.py download <url>
# або cookies з браузера:
python3 hdrezka.py download <url> --cookies 'dle_user_id=...; dle_password=...'
```

Якщо акаунт Premium, сайт не маркує `1080p Ultra` як premium-якість, і вона
стає доступною для `-q best` чи `-q "1080p Ultra"`.

## Дзеркала

Типове дзеркало — `https://hdrezka.me` (перевірено: доступне з NAS). Якщо воно
не працює, є `--mirror https://...` або `HDREZKA_MIRROR`. Дзеркала за Anubis /
Cloudflare (`rezka.ag`) скрипт не проходить — він скаже про це.

## Поведінка завантаження

- Використовуються прямі MP4-лінки (кілька CDN-дзеркал, автоматичний fallback
  при 502/обриві). Якщо потік є лише у HLS — `--url-only` виведе HLS-URL;
  на DSM ffmpeg зібраний без h264-парсера, тому HLS-remux неможливий.
- Незавершений файл пишеться в `*.part` і докачується через HTTP Range після
  Ctrl-C/обриву; готовий файл перейменовується в `.mp4`.
- Існуючі файли пропускаються (`--overwrite` — перезавантажити).
- Назви: фільм — `Назва (Рік) - Озвучка [якість].mp4`; серіал — тека
  `Назва (Рік)/`, файли `... - S01E01 - Озвучка [якість].mp4`; субтитри —
  `*.ru.vtt` поруч з відео.
- Пошук за назвою показує результати; якщо результат один — одразу бере його.

## Самоперевірка

```bash
python3 -m unittest -v test_hdrezka.py
```
