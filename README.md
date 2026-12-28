# monobank-mcp

MCP-сервер для читання особистих рахунків, банок і виписок monobank через Personal API.

Сервер лише читає: жодних платежів, webhook чи інших write-операцій. Токен лишається у вас локально, запити йдуть прямо з вашої машини в `https://api.monobank.ua`. Це незалежний проєкт — не офіційний продукт monobank.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![MCP SDK 2.x](https://img.shields.io/badge/MCP%20SDK-2.x-blue)](https://github.com/modelcontextprotocol/python-sdk)
[![Tests: pytest](https://img.shields.io/badge/tests-pytest-brightgreen.svg)](.github/workflows/ci.yml)
[![API: read-only](https://img.shields.io/badge/API-read--only-green.svg)](#безпека)

Стек: офіційний Python SDK MCP 2.x (`MCPServer`, не FastMCP) + httpx + стандартна бібліотека, src-layout на hatchling, транспорт stdio, Python 3.11+.

### Працює з локальними моделями

monobank-mcp не прив'язаний до конкретної нейромережі. Працює з будь-яким MCP-сумісним клієнтом:

- **Локальні моделі** (Ollama, LM Studio, llama.cpp, vLLM) — фінансові дані аналізує ваша модель
- **Хмарні сервіси** (Claude, GPT та інші) — через відповідні MCP-клієнти; пам'ятайте, що запитані результати потрапляють у хмару
- **IDE з AI** (Cursor, VS Code + Continue/Cline)
- **AI Агенти** (Hermes, Claude Code)

Сервер — локальний процес, який спілкується тільки з банком. Токен у конфігурації клієнта видимий вам і клієнту, тому тримайте його поза чатами та репозиторієм.

## Чому monobank-mcp

Існуючі сторонні MCP-сервери monobank (`akutishevsky/monobank-mcp-server`, `aler1x/monobank-mcp` — порт `nklymok/Monobank-MCP`, `iktnb/monobank-readonly`) — це три інструменти «отримав і забув»: balances, одна виписка ≤31 доби, курси. Тут — те саме плюс те, чого в них немає:

- **Справжній віконний краулер** (`crawl_transactions`). Сервер сам іде історією 31-денними вікнами, дочитує повні сторінки, оновлює записи за `id`, пише чекпоінт після кожного вікна, наступного разу дочитує лише нове і зупиняється після 12 поспіль порожніх вікон. Історію за роки отримують одним викликом інструмента, а не десятками ручних.
- **Керування лімітами банку.** Спільний token bucket ~1 запит/с плюс експоненційна пауза на 429 з урахуванням `Retry-After`; після липких 429 темп падає сам (подвоєння кроку, потім глобальна пауза 5 хв). У сторонніх серверів перший 429 зазвичай просто помилка в руки агенту.
- **Дисковий кеш + експорт.** Краулер пише виписки в кеш (`MONOBANK_CACHE_DIR`); далі `read_cache` і `analyze_spending` працюють без жодного запиту до банку, `export_cache` віддає csv/json у дозволений каталог.
- **Аналітика витрат у коробці** (`analyze_spending`). Вбудована таблиця MCC → українські категорії, групування `category|mcc|merchant|day|month`, суми в одиницях валюти (kopiyky доступні у `*_minor`).
- **Тести.** pytest-сьют на httpx MockTransport і fixture-режимі (офлайн, без токена), CI на Python 3.11–3.14.

## Швидкий старт

### 1. Встановити

```sh
git clone https://github.com/andriy4k07/monobank-mcp
cd monobank-mcp
python -m venv .venv
.venv\Scripts\pip install -e .      # Windows
# .venv/bin/pip install -e .        # Linux / macOS
```

### 2. Отримати токен

У кабінеті [api.monobank.ua](https://api.monobank.ua/) авторизуйтесь і випустіть персональний токен (44 символи). Не вставляйте його в чат, код чи історію команд, якщо це небажано:

```sh
# Linux / macOS
export MONOBANK_API_KEY='ваш_т…44_символи'
```

```powershell
# Windows PowerShell
$env:MONOBANK_API_KEY = 'ваш_т…44_символи'
```

Для демонстрацій і тестів без банку задайте `MONOBANK_FIXTURES_DIR` — сервер відтворюватиме заготовлені відповіді замість звернень до банку.

### 3. Налаштувати AI-клієнт

**Hermes** (та будь-який клієнт із блоком `mcpServers`):

```json
{
  "mcpServers": {
    "monobank-mcp": {
      "command": "/абсолютний/шлях/до/.venv/bin/monobank-mcp",
      "env": {
        "MONOBANK_API_KEY": "ваш_т…44_символи"
      }
    }
  }
}
```

> На Windows: `"command": "C:\\шлях\\до\\.venv\\Scripts\\monobank-mcp.exe"`. Шлях має бути абсолютним.

Для **Claude Code** — однією командою:

```sh
claude mcp add monobank --env MONOBANK_API_KEY=ваш_т…ня \
  -- /шлях/до/monobank-mcp/.venv/bin/monobank-mcp
```

### 4. Перевірити

Перезапустіть клієнт і спитайте: **«Покажи баланси по всіх рахунках monobank»**. Далі, наприклад: «Зроби аудит витрат за минулий місяць» — під капотом спрацює `crawl_transactions` і `analyze_spending`. Покрокова версія з налагодженням — у [docs/getting-started.md](docs/getting-started.md).

## Доступні інструменти

| Інструмент | Призначення | Read-only |
|------------|-------------|-----------|
| `get_client_info` | Рахунки, банки (jars), баланси; ПІБ та IBAN за замовчуванням замасковані ( `webHookUrl`/`permissions` не віддаються ніколи) | так |
| `get_statement` | Виписка одного рахунку за одне вікно ≤31 доби; офіційна специфікація каже «не більше 500» записів на сторінку, тож `possiblyTruncated` позначається при `len >= MONOBANK_PAGE_LIMIT` (типово 500) | так |
| `crawl_transactions` | Серверний віконний краулер історії: 31-денні вікна, дочитування повних сторінок, оновлення за `id`, чекпоінт після кожного вікна, зупинка після 12 порожніх вікон; повторний виклик дочитує лише нове; пише у дисковий кеш | так |
| `get_currency_rates` | Курси валют monobank (публічний ендпоінт, без токена) | так |
| `read_cache` | Фільтроване читання дискового кешу: рахунки, період, напрям, MCC, текст опису, ліміт, сортування — без запитів до банку | так |
| `export_cache` | Вивантаження кешу у csv/json; запис лише в `MONOBANK_EXPORT_DIR`, без перезапису наявних файлів | банк — так; створює локальний файл |
| `analyze_spending` | Аналіз витрат: `group_by=category\|mcc\|merchant\|day\|month`, вбудована таблиця MCC → категорії, суми в одиницях валюти | так |
| `analyze_counterparties` | Кому скільки переказано й від кого отримано | так |
| `find_recurring` | Підписки та регулярні платежі: ціна, подорожчання, наступна дата, сума на місяць | так |
| `compare_months` | Місяць проти середнього за попередні: зміни за групами й нетипові витрати | так |
| `set_category_rule` | Власна категорія за текстом опису («сільпо» → «Продукти»), діє на всю історію | банк — так; змінює локальне правило |
| `list_category_rules` | Перелік власних правил категорій | так |
| `cache_status` | Покриття кешу: рахунки, межі дат, кількість записів, чекпоінти | так |

Плюс 2 промпти: `audit_vitrat` (щомісячний аудит витрат) і `ohliad_balanu` (знімок балансів).

Повні таблиці параметрів — у [docs/tools-reference.md](docs/tools-reference.md).

## Конфігурація

Нижче — основні змінні; повний перелік із семантикою — у [docs/configuration.md](docs/configuration.md). Префікс усіх змінних — `MONOBANK_*`.

| Змінна | За замовчуванням | Опис |
|--------|------------------|------|
| `MONOBANK_API_KEY` | — | Персональний токен (44 символи) з кабінету api.monobank.ua; передається у заголовку `X-Token` |
| `MONOBANK_PERSONAL_API` | — | Старіша назва того ж токена (сумісність); задавайте щось одне |
| `MONOBANK_API_KEY_FILE` | — | Токен із файлу (Docker secrets); замість `MONOBANK_API_KEY` |
| `MONOBANK_BASE_URL` | `https://api.monobank.ua` | Базова адреса API |
| `MONOBANK_CACHE_DIR` | `~/.cache/monobank-mcp` | Дисковий кеш виписок, чекпоінти, `server.log` |
| `MONOBANK_EXPORT_DIR` | `<MONOBANK_CACHE_DIR>/exports` | Каталог для `export_cache`; запис лише всередину нього, створюється автоматично |
| `MONOBANK_FIXTURES_DIR` | — | Заготовлені відповіді банку: офлайн-демо й тести без токена |
| `MONOBANK_REQUEST_INTERVAL` | `1.0` | Крок спільного token bucket, с. Для тривалого добору історії ставте `3.0`: після ~півсотні запитів 429 стають липкими. Після двох поспіль 429 клієнт сам подвоює крок (стеля 10 с), після вичерпання спроб — глобальна пауза 5 хв |
| `MONOBANK_EMPTY_STOP` | `12` | Зупинка краулера після стількох поспіль порожніх вікон |
| `MONOBANK_FULL_EMPTY_STOP` | `24` | Стеля поспіль порожніх вікон для full-краулу без since (щоб не крутити ~107 вікон до 2017-го) |
| `MONOBANK_MASK_PII` | `true` | Маскування ПІБ та IBAN у `get_client_info`; вимикається лише тут, не моделлю |
| `MONOBANK_PAGE_LIMIT` | `500` | Скільки записів вважати повною сторінкою, яку треба дочитувати. Більше 500 (стеля банку) не застосовується |
| `MONOBANK_TIMEOUT` | `20` | Таймаут запиту до банку, с |

## Безпека

- **Лише читання, за побудовою.** Сервер робить виключно GET: `GET /personal/client-info`, `GET /personal/statement/{account}/{from}/{to}` і `GET /bank/currency`. Платежні ендпоінти та `POST /personal/webhook` не існують у коді. Обмеження «лише читання» реалізоване цим сервером і не змінює можливостей самого токена на боці банку — відкликається токен у кабінеті monobank.
- **Маскування ПДн за замовчуванням** (`MONOBANK_MASK_PII=true`). У `get_client_info` ПІБ та IBAN віддаються замаскованими; `webHookUrl` і `permissions` не повертаються ніколи. Описи транзакцій (там бувають імена контрагентів) не маскуються.
- **SafeError без дзеркала.** Помилки банку агенту показуються фіксованим текстом без тіла відповіді банку й без токена.
- **Експорт за allowlist.** `export_cache` пише лише в `MONOBANK_EXPORT_DIR`; спроби вийти за каталог (path traversal) і перезаписати наявний файл відхиляються.
- **Fixture-режим.** `MONOBANK_FIXTURES_DIR` дає демо й тести без токена й без мережі до банку.
- Фінансові результати передаються MCP-клієнту та його моделі. З хмарним клієнтом — це аналіз не повністю локальний.

## Логування

- У stderr — лише ERROR. MCP-клієнти трактують будь-який рядок stderr як помилку, тому решта рівнів туди не потрапляє.
- Операційний журнал — `<MONOBANK_CACHE_DIR>/server.log` на рівні INFO з ротацією за розміром; переживає рестарти.
- Кожен рядок про 4xx/429/мережевий збій містить **masked account, вікно (dateFrom/dateTo), номер спроби та HTTP-статус** — втрачені вікна краулу відновлюються з лога; токен і тіло відповіді банку не пишуться нікуди.
- Кеш (`<MONOBANK_CACHE_DIR>/cache.sqlite3`) зберігає записи виписки відкритим текстом і повністю, зокрема коментарі й реквізити контрагентів, а також IBAN ваших рахунків. Файли доступні лише власнику (0600); не синхронізуйте цей каталог у хмару. Для кожного токена задавайте окремий `MONOBANK_CACHE_DIR`.

## Розробка

```sh
.venv\Scripts\pip install -e ".[dev]"        # Windows
# .venv/bin/pip install -e ".[dev]"          # Linux / macOS

.venv\Scripts\python -m pytest tests          # Windows
# .venv/bin/python -m pytest tests            # Linux / macOS
```

Тести не ходять у банк: httpx MockTransport і fixture-режим (`MONOBANK_FIXTURES_DIR`) з синтетичними відповідями. CI — GitHub Actions, матриця Python 3.11–3.14 ([.github/workflows/ci.yml](.github/workflows/ci.yml)).

Архітектура шарів (клієнт / кеш / інструменти), схема token bucket і fixture-режим — у [docs/architecture.md](docs/architecture.md). Межі й ліміти Personal API, перевірені за офіційною документацією, — у [docs/monobank-api-notes.md](docs/monobank-api-notes.md).

## Сумісність

| AI-клієнти | |
|------------|---|
| **Агенти** | Hermes, Claude Code |
| **Хмарні сервіси** | Claude Desktop, GPT (через MCP-клієнт) та інші |
| **IDE** | Cursor, VS Code (Continue, Cline) |

| ОС | Статус |
|----|--------|
| Linux | так (Python 3.11+) |
| macOS | так (Python 3.11+) |
| Windows | так (Python 3.11+) |

monobank-mcp не знає і не визначає, яка модель працює на боці клієнта. Конфігурація одна й та сама.

## Ліцензія

MIT, див. [LICENSE](LICENSE).
