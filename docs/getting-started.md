# Початок роботи

Покрокова інструкція: від клонування до першої відповіді агента. Огляд можливостей — у [README](../README.uk.md), усі змінні — у [configuration.md](configuration.md), параметри інструментів — у [tools-reference.md](tools-reference.md).

## Що потрібно

- Python 3.11+ (Linux, macOS або Windows)
- Git
- Персональний API-токен monobank (44 символи)
- Будь-який MCP-сумісний клієнт: Hermes, Claude Code/Desktop, Cursor, VS Code + Continue/Cline

## 1. Встановлення

```sh
git clone https://github.com/andriy4k07/monobank-mcp
cd monobank-mcp
python -m venv .venv
.venv\Scripts\pip install -e .              # Windows
# .venv/bin/pip install -e .                # Linux / macOS
```

Після оновлення вихідників перевстановіть пакет:

```sh
.venv\Scripts\python -m pip install --upgrade -e .    # Windows
# .venv/bin/python -m pip install --upgrade -e .      # Linux / macOS
```

**Оновлення з попередньої версії.** База кешу мігрується на місці: транзакції, правила категорій і курси зберігаються. Перший краул після оновлення перечитає всю історію один раз (стара позначка `syncedTo` могла приховувати діри); на цей прогін задайте `MONOBANK_REQUEST_INTERVAL=3.0`.

## 2. Токен

1. Авторизуйтесь у [кабінеті monobank API](https://api.monobank.ua/) і випустіть персональний токен — це рядок із 44 символів.
2. Задайте його в оточенні сервера:

```sh
export MONOBANK_API_KEY='ваш_т…44_символи'       # Linux / macOS
```

```powershell
$env:MONOBANK_API_KEY = 'ваш_т…44_символи'          # Windows PowerShell
```

Або передайте в блоці `env` конфігурації MCP-клієнта (див. крок 4), або покладіть у файл і задайте `MONOBANK_API_KEY_FILE` (зручно для Docker secrets).

Правила обігу токена:

- Не вставляйте токен у чат із моделлю, код, репозиторій чи історію команд. `.env` не потрапляє в git (див. `.gitignore`).
- Сервер передає токен лише в заголовку `X-Token` на `MONOBANK_BASE_URL` і не пише в журнали.
- Якщо токен потрапив у чужі руки — відкличте його в кабінеті monobank. Обмеження «лише читання» на боці сервера можливості токена не змінюють.

## 3. Офлайн-режим без токена

Для демонстрацій і тестів задайте каталог із заготовленими відповідями банку:

```sh
export MONOBANK_FIXTURES_DIR=./tests/fixtures
.venv/bin/monobank-mcp
```

Сервер відповідає з fixture-файлів і не робить мережевих звернень до банку. Токен у цьому режимі не потрібен.

## 4. Підключення AI-клієнта

**Hermes Agent** — `~/.hermes/config.yaml` (шляхи абсолютні):

```yaml
mcp_servers:
  monobank:
    command: "/абсолютний/шлях/до/.venv/bin/monobank-mcp"
    env:
      MONOBANK_API_KEY_FILE: "/home/user/.config/monobank/token"
```

**Claude Desktop / Cursor** — блок `mcpServers` у `claude_desktop_config.json` відповідно в `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "monobank": {
      "command": "/абсолютний/шлях/до/.venv/bin/monobank-mcp",
      "env": {
        "MONOBANK_API_KEY_FILE": "/home/user/.config/monobank/token"
      }
    }
  }
}
```

> Windows: командою слугує `"C:\\шлях\\до\\.venv\\Scripts\\monobank-mcp.exe"`.

**Claude Code** — однією командою:

```sh
claude mcp add monobank --env MONOBANK_API_KEY=ваш_т…ня \
  -- /шлях/до/monobank-mcp/.venv/bin/monobank-mcp
```

Перезапустіть клієнт після зміни конфігурації.

## 5. Перевірка

Запитайте в агента:

- «Покажи баланси по всіх рахунках monobank» → `get_client_info`
- «Який зараз курс долара?» → `get_currency_rates`
- «Зроби аудит витрат за минулий місяць» → `audit_vitrat` + `crawl_transactions` + `analyze_spending`
- «Як цей місяць порівняно з попередніми?» → `get_financial_summary`
- «Що в кеші?» → `cache_status`

Перший «аудит витрат» прокраулерить історію у кеш; наступні запити за той самий період обслуговуються з диску без звернень до банку.

## 6. Фонова синхронізація

Команда `monobank-mcp sync` не потребує MCP-клієнта: оновлює курси, краулить усі рахунки й друкує JSON. Код 1 буває лише коли акаунт завантажився з `error` у полі або сталася фатальна помилка (недійсний токен, кеш зайнятий іншим завантаженням); збій курсів — у попередженні чи полі `nbuRates`, код тоді 0. Вона потрібна для першого великого добору історії, який інакше не вкладається в таймаут інструмента, і для регулярного оновлення.

Перший добір (з більшим кроком бакета):

```sh
MONOBANK_API_KEY_FILE=~/.config/monobank/token MONOBANK_REQUEST_INTERVAL=3.0 .venv/bin/monobank-mcp sync
```

Приклад crontab — щодня о 03:00. Токен береться з файла; сам токен у рядок crontab не пишіть:

```cron
0 3 * * * MONOBANK_API_KEY_FILE=/home/user/.config/monobank/token /home/user/monobank-mcp/.venv/bin/monobank-mcp sync >> /home/user/.cache/monobank-mcp/sync.log 2>&1
```

Файл токена — лише для власника (`chmod 600`). Якщо в цей момент уже працює `crawl_transactions`, `sync` одразу завершиться з кодом 1 і повідомленням «Завантаження вже триває»: це захист ліміту банку, дані дочитає наступний запуск.

## Типові проблеми

| Симптом | Причина і дія |
|---------|---------------|
| 401/403 на персональних інструментах | Токен недійсний або відкликаний. Перевірте `MONOBANK_API_KEY`, за потреби випустіть новий у кабінеті |
| Паузи між запитами, поодинокі 429 | Штатна поведінка: персональні ендпоінти банку лімітовані (деталі — [monobank-api-notes.md](monobank-api-notes.md)); сервер сам тримає частоту й ретраї з backoff |
| Помилка про занадто великий період | `get_statement` має одне вікно ≤31 доби. Для довшої історії — `crawl_transactions` |
| `possiblyTruncated` у виписці | Вікно влучило в ліміт записів на виклик. Для повноти — `crawl_transactions`, він дочитує такі вікна сам |
| `export_cache` відмовляє | `path` містить каталог або `..`, розширення файла не відповідає `format`, чи шлях намагається вийти за межі каталогу вигрузок (типово `<MONOBANK_CACHE_DIR>/exports`) |
| Порожня історія за давні періоди | Персональний токен не бачить дату раніше відкриття рахунку — це межа банку, не сервера |
| `gaps` у `cache_status` не зникають | Банк стабільно відхиляє або обрізає ці вікна. Сервер перепробовує їх при кожному `crawl_transactions`; причину видно в `server.log` |
| Сервер «висить» без виводу | Так і має бути: stdio-сервер чекає на клієнта. Запускайте його лише з MCP-клієнта |
