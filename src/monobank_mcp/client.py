"""HTTP-клієнт особистого API monobank (api.monobank.ua).

Особливості:
- спільний token bucket: не більше одного запиту на MONOBANK_REQUEST_INTERVAL
  секунд (API відповідає 429 при сплесках частіше ~2-3 запитів/с);
- липкі 429: після STICKY_429_TRIP_COUNT поспіль 429 крок bucket подвоюється
  (кап 10 с), а фінальний RATE_LIMITED вмикає глобальний cooldown 300 с;
- bucket і cooldown спільні для всіх процесів з одним MONOBANK_CACHE_DIR;
- експоненційний backoff із джиттером на 429/5xx з урахуванням Retry-After,
  максимум MAX_ATTEMPTS спроб;
- SafeError ніколи не відлунює тіло відповіді сервера і не містить токена;
- режим фікстур: якщо MONOBANK_FIXTURES_DIR заданий, замість HTTP читаються
  файли <dir>/<endpoint>.json (див. _fixture_name);
- відповіді повертаються як словники/списки без жорсткої валідації
  (optional + passthrough): невідомі полі зберігаються як є.

Час і sleep ін'єктуються в конструкторі — тести детерміновані й без снів.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import random
import re
import sqlite3
import time

import certifi
import httpx

from monobank_mcp.config import Config

logger = logging.getLogger(__name__)

NBU_URL = "https://bank.gov.ua/NBU_Exchange/exchange_site"

# Ідентифікатори акаунтів monobank — URL-safe; фільтр від ін'єкцій у шлях/файл.
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_=-]{1,128}$")
_STATEMENT_RE = re.compile(
    r"^/personal/statement/([A-Za-z0-9_=\-]{1,128})/(\d+)/(\d+)$"
)

# Дозволені шляхи: фіксований origin, фіксований GET, явний allowlist.
# _NOTE_: ендпоінт /personal/transactions/cursor СВІДМО виключений: у
# публічній OpenAPI його немає, живий виклик (2026-12) дає 404. Коду з ним
# більше не існує — якщо хось «поверне cursor» і почне ковтати 404 як INFO
# «cursor unavailable», це регресія: поза allowlist шлях блокується READ_ONLY,
# а справжній 404 логується з контекстом вікна (див. _request_context).
_ALLOWED_EXACT = frozenset({"/personal/client-info", "/bank/currency"})

# Публічні GET за офіційною специфікацією: X-Token на них НЕ надсилається
# (і токен не обов'язковий) — банківські курси доступні без авторизації.
_PUBLIC_PATHS = frozenset({"/bank/currency"})

# Липкі 429 (емпірика live-краулів: після ~півсотні запитів 429 стають
# серійними). Після стількох поспіль 429 клієнт подвоює між-запитовий
# інтервал; стеля подвоєнь — ADAPTIVE_INTERVAL_CAP секунд.
STICKY_429_TRIP_COUNT = 2
ADAPTIVE_INTERVAL_CAP = 10.0
# Після системної 429 (фінальний RATE_LIMITED) усі процеси з цим кешем мовчать
# ще RATE_LIMIT_COOLDOWN_SECONDS — «добити» квоту повторним стартом через
# 10 хвилин live-прогон підтвердив липкість ліміту.
RATE_LIMIT_COOLDOWN_SECONDS = 300.0


class SafeError(Exception):
    """Безпечна помилка клієнта.

    Повідомення формулюється вручну: тіло відповіді API, заголовки та токен
    у нього не потрапляють — вони можуть містити ПДн або креденціали.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


def mask_account(account: str) -> str:
    """Маскований ідентифікатор рахунку для логів: префікс + зірочки.

    Повний id у логи не пишеться; префіксу достатньо, щоб відрізнити
    рахунки одне від одного, і це не ПДн.
    """
    return (account or "?")[:4] + "***"


def _request_context(path: str) -> str:
    """Контекст для рядків збоїв: masked account + вікно (або ендпоінт).

    Знахідка wave1 (§9.4): без dateFrom/dateTo/attempt/status уряд втрачених
    вікнов не відновлюється зовсім — кожен рядок про 4xx/429/мережу несе все
    разом (і ніколи — токена чи тіла відповіді).
    """
    match = _STATEMENT_RE.match(path)
    if match:
        account, from_ts, to_ts = match.groups()
        return "account=%s dateFrom=%s dateTo=%s" % (
            mask_account(account), from_ts, to_ts,
        )
    return "endpoint=%s" % path


class _TokenBucket:
    """Роздільник запитів: між двома вихідними запитами >= interval секунд.

    Час наступного дозволеного запиту лежить у файлі SQLite, спільному для
    сервера й `monobank-mcp sync`: квота банку одна на токен.
    """

    def __init__(self, interval: float, now, sleep, path: str) -> None:
        self._interval = max(0.0, float(interval))
        self._now = now
        self._sleep = sleep
        self._path = path
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0

    @property
    def current_interval(self) -> float:
        return self._interval

    def increase_interval(self, cap: float, factor: float = 2.0) -> None:
        """Адаптивний темп після липких 429: подвоює крок, але не вище за cap.

        Істотно інтервал лише зростає (зменшувати безпечно неможливо: свіжі
        429 прийдуть швидше за успіх); нульовий крок рахується як 1 с, тобто
        перше подвоєння робить його 2 с.
        """
        base = self._interval if self._interval > 0 else 1.0
        self._interval = max(self._interval, min(cap, base * factor))

    def _reserve(self, step: float) -> float:
        """Займає найближчий вільний слот і відсуває наступний на step секунд."""
        now = self._now()
        db = None
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            db = sqlite3.connect(self._path, timeout=1, isolation_level=None)
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS quota (next_allowed REAL NOT NULL)")
            row = db.execute("SELECT MAX(next_allowed) FROM quota").fetchone()
            target = self._slot(now, row[0] or 0.0)
            db.execute("DELETE FROM quota")
            db.execute("INSERT INTO quota VALUES (?)", (target + step,))
            db.execute("COMMIT")
        except (sqlite3.Error, OSError) as exc:
            # Без спільного файла працюємо далі з лімітом у межах процесу.
            logger.warning("shared request quota unavailable: %s", type(exc).__name__)
            target = self._slot(now, 0.0)
        finally:
            if db is not None:
                db.close()
        self._next_allowed = target + step
        return target

    def _slot(self, now: float, shared: float) -> float:
        # Стеля — на випадок, якщо системний годинник перевели назад.
        latest = now + RATE_LIMIT_COOLDOWN_SECONDS
        return min(max(shared, self._next_allowed, now), latest)

    def cool_down(self) -> None:
        """Глобальне мовчання після системної 429, спільне для всіх процесів."""
        self._reserve(RATE_LIMIT_COOLDOWN_SECONDS)

    async def acquire(self) -> None:
        async with self._lock:
            wait = self._reserve(self._interval) - self._now()
            if wait > 0:
                if wait > ADAPTIVE_INTERVAL_CAP:
                    logger.warning("waiting %.1f s for the shared request quota", wait)
                await self._sleep(wait)


class MonobankClient:
    """Клієнт GET-ендпоінтів Personal API: token bucket + backoff + фікстури."""

    MAX_ATTEMPTS = 6
    BACKOFF_BASE = 0.5  # секунди: 0.5, 1, 2, 4 ...
    BACKOFF_CAP = 30.0  # стеля одиночної паузи, сек
    # 429 без Retry-After: 5, 10, 20, 40, 60. Разом навіть із мінімальним
    # джиттером > 60 с — документованого інтервалу персональних методів.
    RATE_LIMIT_BASE = 5.0
    RATE_LIMIT_CAP = 60.0

    def __init__(
        self,
        config: Config,
        *,
        sleep=None,
        now=None,
        rng=None,
        transport=None,
    ) -> None:
        self.config = config
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._now = now if now is not None else time.time
        self._rng = rng if rng is not None else random.Random()
        self._bucket = _TokenBucket(
            config.request_interval, self._now, self._sleep,
            os.path.join(config.cache_dir, "quota.sqlite3"),
        )
        # Лічильник поспіль 429 для адаптивного темпу (липові 429).
        self._rate_limit_run = 0
        # id рахунку/банки -> запис з останнього client-info цього процесу.
        self.known_accounts: dict[str, dict] = {}
        self._http: httpx.AsyncClient | None = None
        if not config.fixtures_dir:
            self._http = httpx.AsyncClient(
                base_url=config.base_url,
                timeout=config.timeout,
                verify=certifi.where(),
                follow_redirects=False,
                headers={"Accept": "application/json"},
                # None у продакшені; MockTransport у тестах.
                transport=transport,
            )

    # ------------------------------------------------------------------ час

    def now(self) -> float:
        """Поточний час у unix-секундах (ін'єктований у тестах)."""
        return self._now()

    @property
    def effective_request_interval(self) -> float:
        """Фактичний крок token bucket (може бути підвищений липкими 429)."""
        return self._bucket.current_interval

    # ------------------------------------------------------------- transport

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _check_path(self, path: str) -> None:
        if path in _ALLOWED_EXACT or _STATEMENT_RE.match(path):
            return
        raise SafeError(
            "READ_ONLY",
            "Дозволені лише GET-запити до client-info, statement "
            "та bank/currency.",
        )

    async def request(self, path: str):
        """GET path -> розпарсений JSON (dict|list).

        У режимі фікстур HTTP не виходить за межі файлової системи. Публічні
        шляхи (/bank/currency) не потребують токена і отримують порожні
        заголовки авторизації.
        """
        self._check_path(path)
        if self.config.fixtures_dir:
            return self._fixture(path)
        public = path in _PUBLIC_PATHS
        token = self.config.api_key
        if not public and not token:
            raise SafeError(
                "TOKEN_MISSING",
                "Токен API не задано: встановіть MONOBANK_API_KEY "
                "(або MONOBANK_API_KEY_FILE).",
            )
        assert self._http is not None
        headers = {} if public else {"X-" "Token": token}
        ctx = _request_context(path)
        for attempt in range(self.MAX_ATTEMPTS):
            await self._bucket.acquire()
            try:
                response = await self._http.get(path, headers=headers)
            except httpx.HTTPError as exc:
                # Деталі мережевої помилки (URL, підрядники) не повторюємо.
                logger.warning(
                    "network error %s: %s attempt=%d/%d",
                    type(exc).__name__, ctx, attempt + 1, self.MAX_ATTEMPTS,
                )
                if attempt == self.MAX_ATTEMPTS - 1:
                    raise SafeError(
                        "NETWORK_ERROR",
                        "Не вдалося зв'язатися з monobank. Тіло відповіді "
                        "не логується.",
                    ) from None
                await self._backoff(attempt, None)
                continue
            status = response.status_code
            if status != 429:
                self._rate_limit_run = 0  # серія 429 перервана
            if status == 200:
                try:
                    return response.json()
                except (ValueError, UnicodeDecodeError):
                    logger.warning(
                        "HTTP 200 invalid JSON: %s attempt=%d/%d",
                        ctx, attempt + 1, self.MAX_ATTEMPTS,
                    )
                    raise SafeError(
                        "BANK_RESPONSE",
                        "monobank повернув некоректний JSON.",
                    ) from None
            if status in (401, 403):
                logger.warning(
                    "HTTP %d token rejected: %s attempt=%d/%d",
                    status, ctx, attempt + 1, self.MAX_ATTEMPTS,
                )
                raise SafeError(
                    "TOKEN_REJECTED",
                    "monobank відхилив токен (HTTP %d). Перевірте його в "
                    "кабінеті банку." % status,
                )
            if status == 400:
                # Типові причини — період витягу >31 доба, 'to' у майбутньому
                # або невідомий рахунок: банк на чужий accountId теж відповідає
                # 400, а не 404, тому називаємо обидві, щоб не підказувати хибне.
                # Тіло відповіді навмисно не відлунюється.
                logger.warning(
                    "HTTP 400 rejected: %s attempt=%d/%d",
                    ctx, attempt + 1, self.MAX_ATTEMPTS,
                )
                raise SafeError(
                    "BANK_REJECTED_REQUEST",
                    "monobank відхилив запит (HTTP 400). Перевірте період: "
                    "витяг не довший за 31 доба (жорстка межа — 31 доба + "
                    "1 година), 'to' не в майбутньому; та рахунок: він має "
                    "бути вашим (id зі списку get_client_info).",
                )
            if status == 404:
                logger.warning(
                    "HTTP 404: %s attempt=%d/%d",
                    ctx, attempt + 1, self.MAX_ATTEMPTS,
                )
                raise SafeError(
                    "NOT_FOUND",
                    "monobank відповів 404: невідомий рахунок або ендпоінт.",
                )
            if status == 429 or status >= 500:
                logger.warning(
                    "HTTP %d: %s attempt=%d/%d",
                    status, ctx, attempt + 1, self.MAX_ATTEMPTS,
                )
                if status == 429:
                    self._rate_limit_run += 1
                    if self._rate_limit_run >= STICKY_429_TRIP_COUNT:
                        # Липкі 429: подвоюємо між-запитовий крок (кап 10 с),
                        # поки квота не охолоне.
                        self._rate_limit_run = 0
                        self._bucket.increase_interval(ADAPTIVE_INTERVAL_CAP)
                        logger.warning(
                            "sticky 429: request interval raised to %.1f s",
                            self._bucket.current_interval,
                        )
                if attempt == self.MAX_ATTEMPTS - 1:
                    if status == 429:
                        # Системна 429: решта запитів почекатиме глобальний cooldown.
                        self._bucket.cool_down()
                        logger.warning(
                            "systemic 429 after %d attempts: %s — global "
                            "cooldown armed for %.0f s",
                            self.MAX_ATTEMPTS, ctx, RATE_LIMIT_COOLDOWN_SECONDS,
                        )
                    raise SafeError(
                        "RATE_LIMITED" if status == 429 else "BANK_UNAVAILABLE",
                        "monobank повернув HTTP %d після %d спроб. Спробуйте "
                        "пізніше." % (status, self.MAX_ATTEMPTS),
                    )
                await self._backoff(
                    attempt, _retry_after(response), rate_limited=status == 429
                )
                continue
            logger.warning(
                "HTTP %d unexpected: %s attempt=%d/%d",
                status, ctx, attempt + 1, self.MAX_ATTEMPTS,
            )
            raise SafeError(
                "BANK_ERROR",
                "monobank повернув HTTP %d. Тіло відповіді не логується."
                % status,
            )
        raise SafeError(  # pragma: no cover — вихід з циклу завжди через raise
            "BANK_ERROR", "Не вдалося отримати відповідь від monobank."
        )

    async def _backoff(
        self, attempt: int, retry_after: float | None, *, rate_limited: bool = False
    ) -> None:
        """Експоненційна пауза з джиттером; Retry-After — мінімум (до 90 с)."""
        if rate_limited and retry_after is None:
            base, cap = self.RATE_LIMIT_BASE, self.RATE_LIMIT_CAP
        else:
            base, cap = self.BACKOFF_BASE, self.BACKOFF_CAP
        delay = min(cap, base * (2 ** attempt)) * self._rng.uniform(0.5, 1.5)
        if retry_after is not None:
            delay = min(max(delay, retry_after), 90.0)
        await self._sleep(delay)

    # -------------------------------------------------------------- fixtures

    def _fixture(self, path: str):
        """Читає <fixtures_dir>/<name>.json для дозволених шляхів.

        Виписка фільтрується за періодом запиту, як це робить банк.
        """
        name = _fixture_name(path)
        directory = self.config.fixtures_dir
        candidate = os.path.join(directory, name)
        match = _STATEMENT_RE.match(path)
        if not os.path.isfile(candidate):
            # Для statement допускається préфіксний fallback:
            # statement-<account>-<from>-<to>.json -> єдиний
            # statement-<account>-*.json (детерміновано, з сортуванням).
            if match:
                account = match.group(1)
                pattern = os.path.join(
                    directory, f"statement-{account}-*.json"
                )
                found = sorted(glob.glob(pattern))
                if len(found) == 1:
                    candidate = found[0]
            else:
                found = []
        if not os.path.isfile(candidate):
            raise SafeError(
                "FIXTURE_MISSING",
                "Фікстура не знайдена: %s (MONOBANK_FIXTURES_DIR=%s)"
                % (name, directory),
            )
        try:
            with open(candidate, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError, UnicodeDecodeError):
            raise SafeError(
                "FIXTURE_INVALID",
                "Фікстура %s нечитається або містить некоректний JSON." % name,
            ) from None
        if match and isinstance(data, list):
            from_ts, to_ts = int(match.group(2)), int(match.group(3))
            try:
                data = [i for i in data if from_ts <= i["time"] <= to_ts]
            except (KeyError, TypeError):
                raise SafeError(
                    "FIXTURE_INVALID", "Фікстура %s: запис без коректного time." % name
                ) from None
        return data

    # ------------------------------------------------------------- endpoints

    async def get_client_info(self) -> dict:
        """GET /personal/client-info (саме client-info, не customer-info)."""
        data = await self.request("/personal/client-info")
        if not isinstance(data, dict):
            raise SafeError(
                "BANK_RESPONSE", "Неочікувана форма відповіді client-info."
            )
        for entry in [*(data.get("accounts") or []), *(data.get("jars") or [])]:
            if isinstance(entry, dict) and entry.get("id"):
                self.known_accounts[entry["id"]] = entry
        return data

    async def get_statement(self, account: str, from_ts: int, to_ts: int) -> list:
        """GET /personal/statement/{account}/{from}/{to} — одне вікно."""
        if not ACCOUNT_ID_RE.match(account or ""):
            raise SafeError(
                "INVALID_ACCOUNT",
                "Використовуйте ідентифікатор рахунку з get_client_info.",
            )
        if not (isinstance(from_ts, int) and isinstance(to_ts, int)) or to_ts <= from_ts:
            raise SafeError(
                "INVALID_PERIOD", "Потрібно from < to у unix-секундах."
            )
        data = await self.request(
            f"/personal/statement/{account}/{from_ts}/{to_ts}"
        )
        if not isinstance(data, list):
            raise SafeError(
                "BANK_RESPONSE", "Неочікувана форма відповіді statement."
            )
        return data

    async def get_currency_rates(self) -> list:
        """GET /bank/currency — публічний: без токена і без заголовка X-Token."""
        data = await self.request("/bank/currency")
        if not isinstance(data, list):
            raise SafeError(
                "BANK_RESPONSE", "Неочікувана форма відповіді currency."
            )
        return data

    async def get_nbu_rates(self, alpha: str, start: str, end: str) -> list:
        """Офіційні курси НБУ за дні [start, end] (YYYY-MM-DD), без токена.

        Інший хост і без лімітів monobank, тож повз token bucket. Без повторів:
        курси дочитає наступний crawl.
        """
        if self._http is None:
            raise SafeError("FIXTURE_MISSING", "Курси НБУ у режимі фікстур недоступні.")
        try:
            response = await self._http.get(NBU_URL, params={
                "start": start.replace("-", ""), "end": end.replace("-", ""),
                "valcode": alpha.lower(), "sort": "exchangedate", "order": "asc", "json": "",
            })
            data = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            data = None
        if not isinstance(data, list):
            logger.warning("NBU rates unavailable: currency=%s", alpha)
            raise SafeError("NBU_UNAVAILABLE", "Не вдалося отримати курси НБУ.")
        return data


def _retry_after(response: httpx.Response) -> float | None:
    """Retry-After у секундах (лише числова форма), інакше None."""
    raw = response.headers.get("Retry-After", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _fixture_name(path: str) -> str:
    """Шлях API -> ім'я файла фікстури."""
    if path == "/personal/client-info":
        return "client-info.json"
    if path == "/bank/currency":
        return "currency.json"
    match = _STATEMENT_RE.match(path)
    if match:
        account, from_ts, to_ts = match.groups()
        return f"statement-{account}-{from_ts}-{to_ts}.json"
    raise SafeError("READ_ONLY", "Недозволений шлях: %s" % path)
