# AGENTS.md

This file provides guidance to AI coding agents (Hermes, Claude Code, Codex, …) when working with code in this repository.

## What this is

Independent Python MCP server for read-only Monobank (Ukrainian neobank) Personal API access:
balances, transaction history (server-side windowed crawler into a local disk cache),
currency rates, CSV/JSON export and MCC spend analytics. No write endpoints are ever called.

Code comments and docstrings are in Russian, docs are in Ukrainian; `README.md` is in English with a Ukrainian copy in `README.uk.md` (update both together) — follow that convention in new code.

## Commands

```sh
.venv/bin/pip install -e ".[dev]"          # install with dev deps
.venv/bin/python -m pytest tests -q        # run all tests
.venv/bin/python -m pytest tests/test_windows.py  # single file
```

Tests are offline: httpx `MockTransport` plus `MONOBANK_FIXTURES_DIR` fixture mode; clock/sleep/rng are injected, so no network and no sleeps. Never add a test that hits the live API.

## Architecture

Entry point `__main__.py:main` builds `server.create_server(config)` (an `MCPServer` from the official MCP SDK 2.x — NOT FastMCP; the `mcp>=2.3` lower bound is mandatory because 2.0.0 removed `mcp.server.fastmcp` — we import `mcp.server.mcpserver` — and the `<3` upper bound guards against the next major's breaking changes) and runs it on stdio. stderr carries only ERROR-level logs because MCP clients render any stderr line as an error; operational logs go to a rotated `server.log` in the cache dir. `monobank-mcp sync` is the CLI path to the same rate refresh + crawl without MCP (JSON on stdout; exit 1 only when an account ended with `error` or a fatal SafeError/ToolError — soft rate failures surface in `nbuRates`/warnings and keep exit 0); it is a separate process sharing the request quota through `quota.sqlite3`; `crawl_accounts` takes a per-cache lock (`crawl.lock`, an SQLite exclusive lock) and a second crawl fails at once.

**Tool registration pattern.** Each module in `src/monobank_mcp/tools/` exposes `register(mcp, client, config)`; `server.create_server` calls them in a fixed order. Tools are async, return ready-made strings, declare `ToolAnnotations(read_only_hint=True, destructive_hint=False, ...)` (exceptions with `read_only_hint=False`: `crawl_transactions` writes the cache to disk; `export_cache` creates a local file and never overwrites; `set_category_rule` edits local rules) and use `Annotated[..., Field(...)]` parameters. Validation errors raise `ToolError` from `mcp.server.mcpserver.exceptions`. Responses carrying bank text start with the `untrustedText` marker, and invisible/bidi Unicode is stripped from responses; export files stay raw.

**HTTP client (`client.py`).** httpx-based with a shared token bucket (`MONOBANK_REQUEST_INTERVAL`, default 1.0 s; two consecutive 429s double the step up to a 10 s cap, and a systemic RATE_LIMITED triggers a cooldown; the next allowed request time and the cooldown live in `quota.sqlite3` in the cache dir, shared by the server and `sync` — see docs/configuration.md; for one-off history backfill run with 3.0 s), exponential backoff with jitter honouring `Retry-After`, and `SafeError` whose messages never echo the bank response body or the token. Decision history (log forensics, branch diffs, skeptic verdicts) lives outside the repo in `handoff/findings/`. Fixture mode (`MONOBANK_FIXTURES_DIR`) serves canned JSON instead of HTTP — the same path tests and demos use.

**Hard API limits (verified 2026-12, see docs/monobank-api-notes.md).** `GET /personal/client-info` (there is NO `/personal/customer-info`); `GET /personal/statement/{account}/{from}/{to}` rejects periods > 31 days with HTTP 400 and truncates the page (official spec caps it low — detect truncation by page size against `MONOBANK_PAGE_LIMIT` and re-request with `to` = oldest received `time`, never trust "few rows means full window"); there is no `/personal/transactions/cursor` (404 live, absent from the spec); `/bank/currency` is public. Amounts are kopiyky — expose both `*Minor` and converted units.

**Crawler (`crawler.py`).** Walks 31-day windows backward from now (or `until`), pages through full responses by moving `to` to the oldest received `time`, upserts by transaction `id` (settled replaces hold; holds the bank no longer returns are dropped), never goes below `HISTORY_FLOOR_TS`, skips intervals in the `coverage` table (bank-confirmed complete and older than 30 days at fetch time; the last 30 days are always re-read for holds, and coverage is ignored from the oldest pending hold on, up to `HOLD_RECHECK_SECONDS` = 90 days back; «Скасування» records stay holds forever and do not count), retries known holes (rejected or truncated windows, reported as `gaps` in `cache_status`) on every call, ignores coverage with `full=true`, stops per account after `MONOBANK_EMPTY_STOP` consecutive silent windows, and checkpoints to disk after every window so a killed run keeps earlier results.

**Cache (`cache.py`).** One SQLite file (`cache.sqlite3`, stdlib `sqlite3`) in WAL mode (local disk only; `-wal`/`-shm` sit beside it). Writes are one `BEGIN IMMEDIATE` transaction each; reads use a deferred transaction and never block on writes. Upsert by `id`. Schema v2 adds the `coverage` table (merged intervals, bank-confirmed complete and older than 30 days at fetch time); migration is in place and keeps transactions, rules and rates; the old JSON cache is imported once and left untouched. `synced_to` only says that the history was walked up to that moment (it advances only when contiguous with what was walked before); holes live in `coverage`/`gaps`, never infer completeness from `synced_to` alone. `ledger.py` adds the category (user rules, then MCC) and `transferMatch` (`iban|pair|possible|null`; `ownTransfer` only for iban/pair; `possible` stays in spending); all analytics go through `load_entries`. Money: sums are integer minor units; `Decimal` with ROUND_HALF_UP to a kopiyka per transaction, used only for conversion, at the NBU rate of the transaction's Kyiv date (`nbu_rates`, schema v3, refreshed after each crawl from `bank.gov.ua` without the token or the bank's rate bucket), falling back to the latest monobank snapshot (counted in `transactionsAtLatestRate`). User-facing dates and day/month grouping are Europe/Kyiv. All read/export/analytics tools work off this cache, so repeated questions cost zero API calls. `export_cache` may write only inside `MONOBANK_EXPORT_DIR` (path allowlist, `..` rejected).

**Config (`config.py`).** Env-only, prefix `MONOBANK_*`; `MONOBANK_API_KEY` also resolves via `MONOBANK_API_KEY_FILE` (Docker secret) and accepts the legacy name `MONOBANK_PERSONAL_API`. Helpers `_env_int/_env_float/_env_bool/_env_secret` follow the family pattern.

## Owner's hard rules

- Read-only by design: never add tools or code paths that call Monobank write endpoints (`/personal/webhook` and friends).
- The token and real customer data never enter the repo: fixtures are synthetic, logs never contain the token, PII masking (`MONOBANK_MASK_PII`) defaults to on and is controlled only by env, never by a tool parameter.
- Commit messages in English (Conventional Commits, `feat:`/`fix:`/`docs:`/`chore:` with scope); docs in Ukrainian, README in English plus `README.uk.md`.
