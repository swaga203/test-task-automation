# DuckDuckGo Playwright Automation, Camtasia Zoom, Impressum, Magento AI Cart Agent & QWFV Video Recorder

Решение задач стажировки (Task 1 + Task 2 + Task 3 + Task 4 + Task 5):
- **Task 1–2**: запись сценариев браузера в Playwright, захват событий зума (`F5`, `window.__zoomAt(x, y)`), постобработка через `ffmpeg` (`zoompan`) и контейнеризованный веб-сервис на Flask + Apache + PostgreSQL.
- **Task 3**: веб-интерфейс и API для импорта компаний из CSV в PostgreSQL (`companies`), поиск страниц Impressum/Imprint, оптимизация текста под бюджет токенов и извлечение юридических реквизитов через DeepSeek API (`enrich_companies.py`).
- **Task 4**: AI-агент на базе Playwright CDP + `browser-use==1.0.6` + DeepSeek (`magento_cart_agent.py`) для обхода списка магазинов из `urls.txt`, обхода cookie-баннеров, добавления товара в корзину, независимой проверки `localStorage['mage-cache-storage']` через CDP, детекции Cloudflare и не-Magento платформ, а также сохранения скриншотов формы оформления заказа.
- **Task 5**: запись видео ввода почтового адреса в checkout Magento с работающим Chrome-расширением **QWFV integration** (`capture_address_video.py` + `address_entry.py`): выбор компаний из PostgreSQL без видео, дозаполнение недостающего адреса через Impressum (Task 3), запуск bundled Playwright Chromium с persistent Chrome-профилем и расширением, запись через `page.screencast` с курсором и подсветкой кликов, загрузка видео на сервер (`POST /upload`), обновление БД и JSON-отчёт.

## Структура проекта
- `qscript.py` — автоматизация поиска DuckDuckGo, визуальные эффекты курсора и захват событий зума (`F5`, `window.__zoomAt(x, y)`, цветное кольцо-индикатор, sidecar `<video>.zoom.json`).
- `apply_zoom.py` — CLI-утилита постобработки видео с помощью `ffmpeg` (`zoompan`, smoothstep ease-in/hold/ease-out, `clip`-центрирование, `--dry-run`, `--ffmpeg`).
- `capture_video.py` — CSV-раннер записи и загрузки видео (включая `.zoom.json`) на сервер.
- `video_client.py` — HTTP-клиент для загрузки видео/sidecar и ожидания обработки.
- `web_service.py` — Flask-сервис (Apache + mod_wsgi + PostgreSQL) с эндпоинтами видео (`/upload`, `/jobs/<id>/process`, `/jobs/<id>`, `/get_video_url`, `/videos`) и компаний (`GET/POST /upload_companies`, `GET /companies`, `GET /companies/<company_name>`).
- `schema.sql` — идемпотентная DDL-схема PostgreSQL для таблиц `videos` и `companies`.
- `impressum.py` — нормализация и проверка URL, поиск ссылок Impressum/Imprint, очистка HTML, оптимизация текста (`MAX_TEXT_CHARS = 8000`, удаление boilerplate, head+tail «сэндвич» и fallback), клиент DeepSeek API и оценка статусов (`CompanyStatus`).
- `enrich_companies.py` — автономный скрипт обогащения компаний из PostgreSQL (`--company`, `--limit`, `--status`).
- `companies.csv` — пример CSV с колонкой `Web`.
- `magento_cart_agent.py` — AI-агент (Playwright persistent context over CDP + `browser-use==1.0.6` + `verify_magento_cart` + скриншоты checkout).
- `urls.txt` — список целевых доменов для Task 4.
- `address_entry.py` — детерминированный сценарий ввода немецкого адреса (страна, индекс, проверка автозаполнения города, посимвольный ввод 500–700 мс с выбором подсказки кликом мыши, номер дома) и детектор выпадающих списков.
- `capture_address_video.py` — основной скрипт Task 5 (БД -> Impressum fallback -> persistent Chrome profile с расширением QWFV -> checkout -> `page.screencast` -> `UploadVideo` -> обновление `companies` + JSON).
- `tests/test_zoom.py`, `tests/test_impressum.py`, `tests/test_magento_agent.py`, `tests/test_address_entry.py` — unit- и интеграционные тесты (`pytest`).
- `Dockerfile`, `docker-compose.yml`, `apache-config.conf`, `app.wsgi` — Docker-стек с `ffmpeg` и PostgreSQL 16.

## Настройка окружения (Task 3, Task 4 & Task 5)
Создайте локальный `.env` (не коммитится в Git) на основе `.env.example` и укажите настройки БД и ключ DeepSeek:
```env
DB_HOST=localhost
DB_PORT=5432
DB_NAME=videos
DB_USER=video_user
DB_PASSWORD=...
DEEPSEEK_API_KEY=sk-...
DEEPSEEK_MODEL=deepseek-chat
MAGENTO_MODEL=deepseek-flash
```

## Запуск Task 5 (`capture_address_video.py`)
1. Установите зависимости (Playwright `>= 1.59.0` обязателен для `page.screencast`) и скачайте встроенный Chromium:
```bash
pip install -r requirements.txt
playwright install chromium
```
> Важно: для загрузки распакованного Chrome-расширения QWFV нужен именно **Chromium из Playwright** в обычном (headed) режиме без `--channel chrome`/`msedge`.
2. Расширение `qwfv-integration-chrome-extension-1.0.0.zip` автоматически скачивается и распаковывается в `./extensions/qwfv-integration-chrome-extension-1.0.0/` при первом запуске (либо распакуйте архив туда вручную).
3. Поднимите Docker-стек (PostgreSQL + веб-сервис `http://localhost:8000`) и запустите запись:
```bash
docker compose up -d
python capture_address_video.py --profile-dir ./.chrome-profile --server http://localhost:8000 --stop-on-first
```
Полезные флаги:
- `--company "ACME GmbH"`, `--limit 5`, `--stop-on-first`
- `--extension-dir ./extensions/qwfv-integration-chrome-extension-1.0.0`, `--profile-dir ./.chrome-profile`
- `--server http://localhost:8000`, `--video-dir ./video`, `--width 1280`, `--height 720`, `--output qwfv_results.json`
- `--suggestion-selector "..."` (опциональный CSS-селектор подсказок QWFV), `--use-agent` (использовать AI-агент Task 4 для перехода к checkout)

## Запуск Task 4 (`magento_cart_agent.py`)
Установите зависимости (и при необходимости Chromium для Playwright):
```bash
pip install -r requirements.txt
playwright install chromium
```
Если не скачивать Chromium через Playwright, можно использовать установленный Chrome или Edge (`--channel chrome` / `--channel msedge`):
```bash
python magento_cart_agent.py --urls urls.txt --channel msedge
```
Дополнительные опции:
- `--llm auto|deepseek|openai|anthropic|google`, `--model deepseek-flash`, `--api-key ...`, `--env-file .env`
- `--cdp-port 9222`, `--profile-dir <dir>`, `--channel chrome|msedge`, `--executable-path <path>`, `--headless`
- `--proxy http://user:pass@host:port`, `--user-agent "..."`, `--cookies cookies.json`, `--stealth-js`
- `--max-steps 30`, `--timeout 180`, `--stop-on-success`, `--screenshot-dir checkout_screenshots`, `--output magento_cart_results.json`

## Запуск Docker-сервиса (Task 1–3)
```bash
docker compose up --build
```
После запуска:
- Форма загрузки CSV: `http://localhost:8000/upload_companies`
- Список компаний (JSON, опционально `?status=0`): `http://localhost:8000/companies`
- Карточка компании: `http://localhost:8000/companies/ACME%20GmbH`

## Запуск обогащения (Task 3)
Внутри контейнера `web` или локально (при `DB_HOST=localhost` в `.env`):
```bash
docker compose exec web python enrich_companies.py
docker compose exec web python enrich_companies.py --company "SAP SE"
docker compose exec web python enrich_companies.py --limit 10 --status 3
```

### Коды статусов (`companies.status`)
- `NULL` — импортирована, ещё не обрабатывалась
- `0` (`OK`) — Impressum распарсен и адрес полный (`postcode`, `city`, `street`, `house_no`)
- `1` (`NO_IMPRESSUM_LINK_FOUND`) — на главной странице нет ссылки Impressum/Imprint
- `2` (`PARSING_FAILED`) — DeepSeek вернул пустой/невалидный JSON или все поля `null`
- `3` (`ADDRESS_INCOMPLETE`) — поля извлечены, но заполнены не все 4 части адреса
- `4` (`ERROR`) — сетевая ошибка, HTTP 4xx/5xx или ошибка DeepSeek API
- `5` (`NO_WEBSITE`) — пустая колонка `web`

## Быстрый старт (Task 2 + тесты)
```bash
python capture_video.py --csv input.csv
python apply_zoom.py --video video/TestCompany.webm
pytest -v
```

