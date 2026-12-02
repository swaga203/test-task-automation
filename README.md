# DuckDuckGo Playwright Automation, Camtasia Zoom, Impressum & Magento AI Cart Agent

Решение задач стажировки (Task 1 + Task 2 + Task 3 + Task 4):
- **Task 1–2**: запись сценариев браузера в Playwright, захват событий зума (`F5`, `window.__zoomAt(x, y)`), постобработка через `ffmpeg` (`zoompan`) и контейнеризованный веб-сервис на Flask + Apache + PostgreSQL.
- **Task 3**: веб-интерфейс и API для импорта компаний из CSV в PostgreSQL (`companies`), поиск страниц Impressum/Imprint, оптимизация текста под бюджет токенов и извлечение юридических реквизитов через DeepSeek API (`enrich_companies.py`).
- **Task 4**: AI-агент на базе Playwright CDP + `browser-use==1.0.6` + DeepSeek (`magento_cart_agent.py`) для обхода списка магазинов из `urls.txt`, обхода cookie-баннеров, добавления товара в корзину, независимой проверки `localStorage['mage-cache-storage']` через CDP, детекции Cloudflare и не-Magento платформ, а также сохранения скриншотов формы оформления заказа.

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
- `tests/test_zoom.py`, `tests/test_impressum.py`, `tests/test_magento_agent.py` — unit- и интеграционные тесты (`pytest`).
- `Dockerfile`, `docker-compose.yml`, `apache-config.conf`, `app.wsgi` — Docker-стек с `ffmpeg` и PostgreSQL 16.

## Настройка окружения (Task 3 & Task 4)
Создайте локальный `.env` (не коммитится в Git) на основе `.env.example` и укажите ваш ключ DeepSeek:
```env
DEEPSEEK_API_KEY=sk-...
DEEPSEEK_MODEL=deepseek-chat
MAGENTO_MODEL=deepseek-flash
```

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

