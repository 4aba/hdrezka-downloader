# HDrezka Downloader — веб-версія і CLI

Основна версія — веб-інтерфейс із чергою завантажень для телефона і
комп'ютера (Docker або локальний запуск). CLI лишається як полегшений
варіант для термінала й скриптів. Обидва варіанти використовують лише
stdlib Python 3.8+, без зовнішніх залежностей.

Веб-інтерфейс працює з HDrezka (вибір озвучки, максимальна доступна якість
з урахуванням Premium-акаунта, серії, субтитри) і прямими URL. CLI без
аргументів — інтерактивний режим: питає назву/URL, озвучку, якість і (для
серіалу) сезон/серії. HDrezka віддає прямі MP4-посилання на CDN (кілька
дзеркал на якість), завантаження йде з докачуванням.

## Веб-версія (Docker)

Веб-інтерфейс: пошук і додавання з HDrezka (озвучка, якість, сезони/серії,
субтитри), прямий URL для будь-якого файлу, черга з паузою/продовженням/
скасуванням, прогрес, швидкість та ETA. Для готових файлів — кнопка прямого
URL і відкриття; для відео — веб-плеєр із потоковим відтворенням через HTTP
Range. Налаштування: дзеркало HDrezka з перевіркою доступності, логін/пароль.
Інтерфейс адаптивний (телефон і комп'ютер), стиль мінімалістичний.

### Docker

```bash
# збірка (на Synology без buildx — DOCKER_BUILDKIT=0)
DOCKER_BUILDKIT=0 docker build -t hdrezka-downloader .

docker run -d --name hdrezka-web \
  -p 8080:8080 \
  -v "$PWD/data:/data" \
  -v "$PWD/downloads:/downloads" \
  --restart unless-stopped \
  hdrezka-downloader
```

Відкрити `http://<адреса-сервера>:8080/`.

Або через `docker-compose.yml` (вже містить ті самі порт і томи):

```bash
DOCKER_BUILDKIT=0 docker compose up -d --build
# на Synology, якщо немає plugin `docker compose`: docker-compose
sudo env DOCKER_BUILDKIT=0 docker-compose up -d --build
```

У Synology Container Manager: Project → Create → Use existing
docker-compose.yml → вибрати теку репозиторію. Container Manager не вміє
клонувати Git-репозиторії сам: теку треба підготувати (`git clone`), а для
оновлення — оновити файли в ній (`git pull`) і натиснути Action → Build.

Томи: `/data` — `settings.json` і `tasks.json` (налаштування та черга
переживають рестарт), `/downloads` — готові файли, `.part` і субтитри.
Незавершені завантаження після рестарту стають у чергу і докачуються через
Range.

Змінні середовища (початкові значення; далі діють налаштування з UI):
`PORT` (8080), `DATA_DIR` (`/data`), `DOWNLOADS_DIR` (`/downloads`),
`HDREZKA_MIRROR`, `HDREZKA_LOGIN`, `HDREZKA_PASSWORD`.

Локально без Docker:

```bash
python3 -m webapp.server --host 0.0.0.0 --port 8080 \
  --data data --downloads downloads
```

Обмеження веб-версії:

- Немає авторизації UI/API — відкривати лише в довіреній локальній мережі
  або за VPN, не публікувати в інтернет.
- Завантажуються лише прямі MP4-лінки; якості лише з HLS не підтримуються.
- Веб-плеєр відтворює те, що вміє браузер (зазвичай H.264/AAC MP4); для
  інших кодеків/контейнерів є кнопка «Завантажити файл».
- Premium-якості потребують входу в налаштуваннях; пароль зберігається
  відкрито в `/data/settings.json`.
- Архітектура провайдерів (`webapp/providers.py`) готова до додавання інших
  джерел (наприклад, YouTube) з власним простором імен налаштувань.

## CLI


Важливо: `1080p Ultra` (і іноді `4K`/`2K`) на сайті позначені Premium. Без
Premium-акаунта CDN віддає замість фільму короткий тизер (~7.6 MB). Скрипт
такі якості в режимі `best` пропускає і бере найвищу звичайну (зазвичай 1080p).

## Запуск

```bash
# інтерактивно: питає назву/URL, озвучку, якість, серії
python3 hdrezka.py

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

# куди зберігати (типово ~/Downloads)
python3 hdrezka.py download <url> -o ~/Videos/Фільми

# лише прямі MP4-URL (для curl або інших завантажувачів)
python3 hdrezka.py download <url> -t 1 -q 1080p --url-only > urls.txt
```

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

Типове дзеркало — `https://hdrezka.me`. Якщо воно
не працює, є `--mirror https://...` або `HDREZKA_MIRROR`. Дзеркала за Anubis /
Cloudflare (`rezka.ag`) скрипт не проходить — він скаже про це.

## Поведінка завантаження

- Використовуються прямі MP4-лінки (кілька CDN-дзеркал, автоматичний fallback
  при 502/обриві). Якщо потік є лише у HLS — `--url-only` виведе HLS-URL.
- Незавершений файл пишеться в `*.part` і докачується через HTTP Range після
  Ctrl-C/обриву; готовий файл перейменовується в `.mp4`.
- Існуючі файли пропускаються (`--overwrite` — перезавантажити).
- Назви: фільм — `Назва (Рік) - Озвучка [якість].mp4`; серіал — тека
  `Назва (Рік)/`, файли `... - S01E01 - Озвучка [якість].mp4`; субтитри —
  `*.ru.vtt` поруч з відео.
- Пошук за назвою показує результати; якщо результат один — одразу бере його.

## Самоперевірка

```bash
python3 -m unittest -v test_hdrezka.py test_webapp.py
```
