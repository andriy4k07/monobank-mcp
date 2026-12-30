<h1 align="center">Monobank MCP Server — Personal Banking API &amp; Finance Analytics</h1>

<p align="center">
  <strong>Read-only self-hosted MCP-сервер для Personal API monobank (Україна): баланси, банківські виписки, історія транзакцій у SQLite й аналітика витрат — для Hermes Agent, Claude Code, Claude Desktop, Cursor та локальних LLM</strong>
</p>

<p align="center">
  <a href="https://github.com/andriy4k07/monobank-mcp/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/andriy4k07/monobank-mcp/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/andriy4k07/monobank-mcp/actions/workflows/ci.yml"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/andriy4k07/monobank-mcp/badges/coverage.json" alt="Coverage"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.11%E2%80%933.14-3776AB?logo=python&amp;logoColor=white" alt="Python 3.11–3.14"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-yellow" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/dynamic/toml?url=https://raw.githubusercontent.com/andriy4k07/monobank-mcp/main/pyproject.toml&amp;query=%24.project.version&amp;label=version" alt="Version"></a>
  <br>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-stdio-8B5CF6" alt="MCP: stdio"></a>
  <a href="#безпека-й-приватність"><img src="https://img.shields.io/badge/API-read--only-2EA44F" alt="API: read-only"></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/cache-SQLite-003B57?logo=sqlite&amp;logoColor=white" alt="Cache: SQLite"></a>
</p>

<p align="center">
  <a href="README.md"><img src="https://img.shields.io/badge/%F0%9F%87%AC%F0%9F%87%A7_English-2B2B2B?style=for-the-badge" alt="English"></a>
  <a href="README.uk.md"><img src="https://img.shields.io/badge/%F0%9F%87%BA%F0%9F%87%A6_%D0%A3%D0%BA%D1%80%D0%B0%D1%97%D0%BD%D1%81%D1%8C%D0%BA%D0%B0-0057B7?style=for-the-badge" alt="Українська"></a>
</p>

<p align="center">
  <a href="#швидкий-старт">Швидкий старт</a> ·
  <a href="#інструменти">Інструменти</a> ·
  <a href="#конфігурація">Конфігурація</a> ·
  <a href="#безпека-й-приватність">Безпека</a>
</p>

---

Monobank MCP Server — це реалізований на Python з відкритим кодом сервер Model Context Protocol (MCP) для українського Personal API monobank.

Під'єднайте особисті банківські рахунки до Hermes Agent, Claude Code, Claude Desktop, Cursor чи локальних LLM. Отримуйте баланси рахунків, банківські виписки, історію транзакцій, «банки» (jars) і курси валют. Аналізуйте доходи, витрати, категорії покупок, регулярні платежі та підписки поверх локальної кешованої бази SQLite.

Сервер працює локально через MCP stdio й не ініціює платежів, переказів чи змін webhook.

- **Лише читання.** Сервер надсилає тільки GET-запити: жодних платежів і webhook.
- **Локально.** Працює на вашій машині й звертається лише до `api.monobank.ua` і по офіційні курси до `bank.gov.ua` (туди йдуть тільки код валюти й діапазон дат). Результати отримує ваш MCP-клієнт, тож із хмарною моделлю вони потрапляють у її хмару.

Це незалежний проєкт, а не офіційний продукт monobank.

## Як це працює

1. `crawl_transactions` іде історією назад вікнами по 31 добі (більше за один запит банк не віддає) і зберігає кожне вікно на диск.
2. Кеш пам'ятає, які періоди банк підтвердив. Наступний прохід читає лише нове, останні 30 діб (холди ще можуть змінитися; якщо старіший холд досі не проведено — від нього, до 90 діб) та прогалини. Обірване завантаження продовжується з місця зупинки.
3. Уся аналітика працює з кешем, без запитів до банку.

Банк суворо обмежує частоту запитів. Сервер робить між ними паузи, сповільнюється після HTTP 429 і враховує `Retry-After`.

## Швидкий старт

### 1. Встановити

Потрібен Python 3.11 або новіший.

```sh
git clone https://github.com/andriy4k07/monobank-mcp
cd monobank-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
```

На Windows замість `python3` і `.venv/bin/` використовуйте `python` і `.venv\Scripts\`.

### 2. Отримати токен

Авторизуйтесь на [api.monobank.ua](https://api.monobank.ua/) і випустіть персональний токен. Збережіть його у файл, доступний лише вам, наприклад `~/.config/monobank/token` із `chmod 600`. Не вставляйте токен у чати й не комітьте.

### 3. Підключити клієнт

**Hermes Agent** — додайте в `~/.hermes/config.yaml` (шляхи мають бути абсолютними):

```yaml
mcp_servers:
  monobank:
    command: "/шлях/до/monobank-mcp/.venv/bin/monobank-mcp"
    env:
      MONOBANK_API_KEY_FILE: "/home/user/.config/monobank/token"
```

**Claude Desktop** — додайте в `claude_desktop_config.json` (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "monobank": {
      "command": "/шлях/до/monobank-mcp/.venv/bin/monobank-mcp",
      "env": {
        "MONOBANK_API_KEY_FILE": "/home/user/.config/monobank/token"
      }
    }
  }
}
```

**Cursor** — той самий блок `mcpServers` додайте в `.cursor/mcp.json`.

**Claude Code** — однією командою:

```sh
claude mcp add monobank \
  --env MONOBANK_API_KEY_FILE=/home/user/.config/monobank/token \
  -- /шлях/до/monobank-mcp/.venv/bin/monobank-mcp
```

Перезапустіть клієнт після зміни конфігурації.

### 4. Завантажити історію

Перше завантаження може тривати довше за таймаут інструмента в клієнті, тому запустіть його з термінала:

```sh
MONOBANK_API_KEY_FILE=~/.config/monobank/token MONOBANK_REQUEST_INTERVAL=3.0 \
  .venv/bin/monobank-mcp sync
```

`sync` оновлює курси валют, завантажує всі рахунки й друкує JSON. Код 1 повертається лише коли рахунок завантажився з помилкою в полі `error` або стався фатальний збій (недійсний токен, кеш зайнятий іншим завантаженням); збій курсів лишається у попередженні чи полі `nbuRates` — код тоді 0. Команда підходить і для cron: [приклад](docs/getting-started.md#6-фонова-синхронізація). На один кеш працює лише одне завантаження: друге одразу завершиться з помилкою.

### 5. Запитати

- «Покажи баланси по всіх рахунках»
- «Підсумуй витрати за минулий місяць»
- «За які підписки я плачу?»

## Інструменти

| Інструмент | Що робить |
|------------|-----------|
| `get_client_info` | Рахунки, банки та баланси |
| `get_statement` | Виписка одного рахунку за період до 31 доби |
| `get_currency_rates` | Поточні курси monobank, зберігаються як запасні для конвертації |
| `crawl_transactions` | Завантажує або оновлює історію в кеші |
| `cache_status` | Що завантажено: дати, кількість записів, прогалини, свіжість |
| `read_cache` | Транзакції за рахунком, періодом, напрямом, MCC або текстом |
| `get_financial_summary` | Місяць одним викликом: надходження, витрати, топ-категорії, порівняння, регулярні платежі, повнота даних |
| `analyze_spending` | Витрати за категорією, MCC, продавцем, днем або місяцем |
| `analyze_counterparties` | Скільки переказано кожній людині чи компанії та отримано від неї |
| `find_recurring` | Підписки та інші регулярні платежі, зі змінами ціни |
| `compare_months` | Місяць проти середнього за попередні, з нетиповими платежами |
| `set_category_rule`, `list_category_rules` | Власні категорії за текстом опису |
| `export_cache` | Експорт кешу в CSV або JSON |

До банку звертаються перші три інструменти та `crawl_transactions`, решта працює офлайн. `export_cache` і `set_category_rule` записують лише локальні дані. Є також два промпти: `audit_vitrat` (аудит витрат за місяць) і `ohliad_balanu` (огляд балансів).

Параметри: [docs/tools-reference.md](docs/tools-reference.md).

### Що варто знати

- Іноземна валюта перераховується за курсом НБУ на дату операції, тому суми за минулі місяці не змінюються. Вони можуть трохи відрізнятися від застосунку monobank, бо в нього власний курс. Якщо курсу на день немає, береться останній курс monobank, і відповідь про це попереджає.
- Перекази між власними рахунками не входять у витрати, якщо обидві сторони є в кеші або IBAN контрагента ваш. Сумнівні збіги позначаються `possible` і все одно враховуються.
- Перше завантаження зупиняється після 12 порожніх вікон поспіль, це приблизно рік. Якщо рахунок простоював довше, один раз викличте `crawl_transactions` із `since` та `full=true`.
- Повернення й скасування покупок показано окремо в `refunds`: у дохід (`income`) вони не входять, а витрати (`expenses`) на них не зменшено.

## Конфігурація

Налаштування задаються змінними оточення. Найкорисніші:

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_API_KEY_FILE` | немає | Файл із токеном |
| `MONOBANK_API_KEY` | немає | Сам токен; задавайте лише одну з двох змінних |
| `MONOBANK_CACHE_DIR` | `~/.cache/monobank-mcp` | Кеш і `server.log`; для кожного токена окремий каталог |
| `MONOBANK_EXPORT_DIR` | `<MONOBANK_CACHE_DIR>/exports` | Єдиний каталог, куди може писати `export_cache` |
| `MONOBANK_REQUEST_INTERVAL` | `1.0` | Пауза між запитами в секундах; для довгих завантажень `3.0` |
| `MONOBANK_MASK_PII` | `true` | Маскує ПІБ та IBAN власника в `get_client_info` |
| `MONOBANK_FIXTURES_DIR` | немає | Заготовлені відповіді замість банку, для демо й тестів |

Повний перелік: [docs/configuration.md](docs/configuration.md).

## Безпека й приватність

- «Лише читання» забезпечує цей сервер, а не сам токен. Якщо токен витік, відкличте його на api.monobank.ua.
- **Кеш не зашифрований.** У ньому повні записи транзакцій, зокрема реквізити контрагентів і ваші IBAN. Файли може читати лише ваш користувач; не синхронізуйте цей каталог у хмару.
- Описи транзакцій та імена контрагентів не маскуються, модель їх бачить.
- Ці описи пишуть інші люди, тому у відповідях вони позначені як дані, а не інструкції, і очищені від невидимих символів. Це зменшує ризик prompt injection, але не усуває його.
- Токен і тіла відповідей банку не потрапляють у логи та повідомлення про помилки.

## Розробка

```sh
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest tests -q
```

Тести працюють офлайн на синтетичних даних. CI перевіряє Python 3.11–3.14.

Докладніше: [перші кроки](docs/getting-started.md), [архітектура](docs/architecture.md), [нотатки про Personal API](docs/monobank-api-notes.md).

## Ліцензія

[MIT](LICENSE)
