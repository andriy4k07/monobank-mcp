<h1 align="center">Monobank MCP Server — Personal Banking API &amp; Finance Analytics</h1>

<p align="center">
  <strong>Read-only, self-hosted Model Context Protocol (MCP) server for the Monobank (Ukraine) Personal API — for Hermes Agent, Claude Code, Claude Desktop, Cursor and local LLMs</strong>
</p>

<p align="center">
  <a href="https://github.com/andriy4k07/monobank-mcp/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/andriy4k07/monobank-mcp/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/andriy4k07/monobank-mcp/actions/workflows/ci.yml"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/andriy4k07/monobank-mcp/badges/coverage.json" alt="Coverage"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.11%E2%80%933.14-3776AB?logo=python&amp;logoColor=white" alt="Python 3.11–3.14"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-yellow" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/dynamic/toml?url=https://raw.githubusercontent.com/andriy4k07/monobank-mcp/main/pyproject.toml&amp;query=%24.project.version&amp;label=version" alt="Version"></a>
  <br>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-stdio-8B5CF6" alt="MCP: stdio"></a>
  <a href="#security-and-privacy"><img src="https://img.shields.io/badge/API-read--only-2EA44F" alt="API: read-only"></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/cache-SQLite-003B57?logo=sqlite&amp;logoColor=white" alt="Cache: SQLite"></a>
</p>

<p align="center">
  <a href="README.md"><img src="https://img.shields.io/badge/%F0%9F%87%AC%F0%9F%87%A7_English-0057B7?style=for-the-badge" alt="English"></a>
  <a href="README.uk.md"><img src="https://img.shields.io/badge/%F0%9F%87%BA%F0%9F%87%A6_%D0%A3%D0%BA%D1%80%D0%B0%D1%97%D0%BD%D1%81%D1%8C%D0%BA%D0%B0-2B2B2B?style=for-the-badge" alt="Українська"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#tools">Tools</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#security-and-privacy">Security</a>
</p>

---

Monobank MCP Server is an open-source Python implementation of the Model Context Protocol (MCP) for the Ukrainian Monobank Personal API.

Connect your personal bank accounts to Hermes Agent, Claude Code, Claude Desktop, Cursor or local LLMs. Retrieve account balances, savings jars, bank statements, transaction history and exchange rates. Analyze income, expenses, spending categories, recurring payments and subscriptions using a persistent local SQLite database.

The server runs locally over MCP stdio and does not initiate payments, transfers or webhook changes.

- **Read-only.** The server only sends GET requests: no payments, no webhooks.
- **Local.** It runs on your machine and talks only to `api.monobank.ua` and, for official exchange rates, `bank.gov.ua` (it sends only a currency code and a date range there). Tool results go to your MCP client, so with a cloud model they reach that cloud.

This is an independent project, not an official monobank product.

## How it works

1. `crawl_transactions` walks back through the history in 31-day windows, the maximum the bank allows per request, and saves every window to disk.
2. The cache remembers which periods the bank has confirmed. The next crawl reads only new data, the last 30 days (pending holds may still change; if an older hold is still pending, it reads from that hold, up to 90 days back) and any gaps. An interrupted crawl continues where it stopped.
3. All analytics run on the cache, without requests to the bank.

The bank limits request rates strictly. The server spaces its requests, slows down after HTTP 429 and honours `Retry-After`.

## Quick start

### 1. Install

Requires Python 3.11 or newer.

```sh
git clone https://github.com/andriy4k07/monobank-mcp
cd monobank-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
```

On Windows, use `python` and `.venv\Scripts\` instead of `python3` and `.venv/bin/`.

### 2. Get a token

Sign in at [api.monobank.ua](https://api.monobank.ua/) and issue a personal token. Save it to a file that only you can read, for example `~/.config/monobank/token` with `chmod 600`. Do not paste it into chats or commit it.

### 3. Connect a client

**Hermes Agent** — add to `~/.hermes/config.yaml` (paths must be absolute):

```yaml
mcp_servers:
  monobank:
    command: "/path/to/monobank-mcp/.venv/bin/monobank-mcp"
    env:
      MONOBANK_API_KEY_FILE: "/home/user/.config/monobank/token"
```

**Claude Desktop** — add to `claude_desktop_config.json` (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "monobank": {
      "command": "/path/to/monobank-mcp/.venv/bin/monobank-mcp",
      "env": {
        "MONOBANK_API_KEY_FILE": "/home/user/.config/monobank/token"
      }
    }
  }
}
```

**Cursor** — add the same `mcpServers` block to `.cursor/mcp.json`.

**Claude Code** — one command:

```sh
claude mcp add monobank \
  --env MONOBANK_API_KEY_FILE=/home/user/.config/monobank/token \
  -- /path/to/monobank-mcp/.venv/bin/monobank-mcp
```

Restart the client after changing its configuration.

### 4. Load the history

The first crawl can take longer than a client's tool timeout, so run it from the terminal:

```sh
MONOBANK_API_KEY_FILE=~/.config/monobank/token MONOBANK_REQUEST_INTERVAL=3.0 \
  .venv/bin/monobank-mcp sync
```

`sync` refreshes currency rates, crawls all accounts and prints JSON. It exits with code 1 only when an account loads with an `error` field or a fatal failure hits (bad token, the cache lock held by another crawl); a currency-rate refresh failure only shows up as a warning or the `nbuRates` field and the exit code stays 0. It also suits cron: see [the example](docs/getting-started.md#6-фонова-синхронізація). Only one crawl runs per cache at a time: a second one stops with an error right away.

### 5. Ask

- "Show the balances of all my accounts"
- "Summarise last month's spending"
- "Which subscriptions do I pay for?"

## Tools

| Tool | What it does |
|------|--------------|
| `get_client_info` | Accounts, jars and balances |
| `get_statement` | One account's statement for up to 31 days |
| `get_currency_rates` | Current monobank rates, saved as a fallback for conversion |
| `crawl_transactions` | Loads or updates the history in the cache |
| `cache_status` | What is loaded: dates, record counts, gaps, freshness |
| `read_cache` | Transactions filtered by account, period, direction, MCC or text |
| `get_financial_summary` | A month in one call: income, expenses, top categories, comparison, recurring payments, data completeness |
| `analyze_spending` | Spending by category, MCC, merchant, day or month |
| `analyze_counterparties` | How much you sent to and received from each person or company |
| `find_recurring` | Subscriptions and other regular payments, with price changes |
| `compare_months` | A month against the average of previous ones, with unusual payments |
| `set_category_rule`, `list_category_rules` | Your own categories by description text |
| `export_cache` | Cache export to CSV or JSON |

The first three tools and `crawl_transactions` contact the bank; the rest work offline. `export_cache` and `set_category_rule` write local data only. There are also two prompts: `audit_vitrat` (monthly spending audit) and `ohliad_balanu` (balance overview). Tool descriptions and notes are in Ukrainian.

Parameters: [docs/tools-reference.md](docs/tools-reference.md).

### Limits to know about

- Foreign currency is converted at the National Bank of Ukraine rate for the transaction date, so past totals stay stable. They can differ slightly from the monobank app, which uses its own rate. If a daily rate is missing, the latest monobank rate is used and the response says so.
- Transfers between your own accounts are excluded from spending when both sides are in the cache or the counterparty IBAN is yours. Uncertain matches are marked `possible` and still counted.
- The first crawl stops after 12 empty windows in a row, about a year. If an account was idle for longer, call `crawl_transactions` once with `since` and `full=true`.
- Refunds and cancelled purchases are reported separately as `refunds`: they are not part of `income`, and `expenses` are not reduced by them.

## Configuration

Settings are environment variables. The most useful ones:

| Variable | Default | Description |
|----------|---------|-------------|
| `MONOBANK_API_KEY_FILE` | none | File with the token |
| `MONOBANK_API_KEY` | none | The token itself; set only one of the two |
| `MONOBANK_CACHE_DIR` | `~/.cache/monobank-mcp` | Cache and `server.log`; use a separate directory for each token |
| `MONOBANK_EXPORT_DIR` | `<MONOBANK_CACHE_DIR>/exports` | The only directory `export_cache` can write to |
| `MONOBANK_REQUEST_INTERVAL` | `1.0` | Seconds between requests; use `3.0` for long crawls |
| `MONOBANK_MASK_PII` | `true` | Masks the owner's name and IBAN in `get_client_info` |
| `MONOBANK_FIXTURES_DIR` | none | Canned responses instead of the bank, for demos and tests |

Full list: [docs/configuration.md](docs/configuration.md).

## Security and privacy

- "Read-only" is a property of this server, not of the token. If the token leaks, revoke it at api.monobank.ua.
- **The cache is not encrypted.** It holds full transaction records, including counterparty details and your IBANs. Its files are readable only by your user; keep the directory out of cloud sync.
- Transaction descriptions and counterparty names are not masked, and the model sees them.
- Other people write those descriptions, so responses mark them as data rather than instructions and drop invisible characters. This reduces the risk of prompt injection but does not remove it.
- The token and the bank's response bodies never appear in logs or error messages.

## Development

```sh
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest tests -q
```

Tests run offline on synthetic data. CI covers Python 3.11–3.14.

More documentation, in Ukrainian: [getting started](docs/getting-started.md), [architecture](docs/architecture.md), [Personal API notes](docs/monobank-api-notes.md).

## License

[MIT](LICENSE)
