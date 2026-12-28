"""Інструмент get_client_info: рахунки, картки, банки-сховища (ПДн — опціонально)."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.client import MonobankClient, SafeError
from monobank_mcp.config import Config
from monobank_mcp.tools.common import CURRENCY_SYMBOLS, to_json, to_units


def _mask_name(name: str) -> str:
    """Ініціали замість ПІБ: 'Олександр Петренко' -> 'О. П.'."""
    words = [w for w in (name or "").split() if w]
    if not words:
        return "***"
    initials = [w[0].upper() for w in words[:2]]
    return ". ".join(initials) + "."


def _mask_iban(iban: str) -> str:
    """IBAN залишає префікс країни, решта — маски."""
    if not iban:
        return ""
    return iban[:2] + "*" * max(0, len(iban) - 2)


def _currency_symbol(code) -> str | None:
    return CURRENCY_SYMBOLS.get(code) if isinstance(code, int) else None


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="get_client_info",
        title="Інформація про клієнта та рахунки",
        description=(
            "Отримати з monobank список рахунків клієнта: id рахунку,Masked PAN, "
            "валюта (980 гривня, 840 долар, 978 євро) з символом, баланс і "
            "кредитний ліміт (копійки в полі *_minor, гривні/долари/євро — у полі "
            "без суфікса), тип картки (black/white/diia), IBAN, а також "
            "банки-сховища (jars) з метою накопичення. Поле name містить ПІБ, а "
            "iban — повний номер, доки mask_pii=false; по замовчуванню mask_pii "
            "бере значення MONOBANK_MASK_PII (true). Технічні поля "
            "(webHookUrl, permissions, clientId) навмисно не повертаються. "
            "id рахунків звідси передавай у get_statement та crawl_transactions. "
            "Помилка 'TOKEN_REJECTED' означає недійсний токен MONOBANK_API_KEY."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    async def get_client_info(
        mask_pii: Annotated[bool | None, Field(description=(
            "Маскувати ПДн (ПІБ до ініціалів, IBAN до префіксу країни). "
            "Без значення — конфігурація MONOBANK_MASK_PII (по замовчуванню true)"
        ))] = None,
    ) -> str:
        mask = config.mask_pii if mask_pii is None else bool(mask_pii)
        try:
            data = await client.get_client_info()
        except SafeError as exc:
            raise ToolError(str(exc)) from None

        name = data.get("name") or ""
        accounts = []
        for account in data.get("accounts") or []:
            if not isinstance(account, dict):
                continue
            code = account.get("currencyCode")
            entry = {
                "id": account.get("id"),
                "maskedPan": account.get("maskedPan") or [],
                "currencyCode": code,
                "currencySymbol": _currency_symbol(code),
                "balanceMinor": account.get("balance"),
                "balance": to_units(account.get("balance")),
                "creditLimitMinor": account.get("creditLimit"),
                "creditLimit": to_units(account.get("creditLimit")),
                "type": account.get("type"),
            }
            iban = account.get("iban") or ""
            entry["iban"] = _mask_iban(iban) if mask else iban
            accounts.append(entry)

        jars = []
        for jar in data.get("jars") or []:
            if not isinstance(jar, dict):
                continue
            code = jar.get("currencyCode")
            jars.append({
                "id": jar.get("id"),
                "title": jar.get("title"),
                "currencyCode": code,
                "currencySymbol": _currency_symbol(code),
                "balanceMinor": jar.get("balance"),
                "balance": to_units(jar.get("balance")),
                "goalMinor": jar.get("goal"),
                "goal": to_units(jar.get("goal")),
            })

        return to_json({
            "name": _mask_name(name) if mask else name,
            "accounts": accounts,
            "jars": jars,
            "amountNote": (
                "Суми в полі *_minor — мінімальні одиниці валюти (копійки/центи); "
                "суми без суфікса — одиниці валюти (ділення на 100)."
            ),
            "privacyNote": (
                "webHookUrl, permissions, clientId не повертаються завжди; "
                "ПІБ та IBAN маскиються, якщо mask_pii=true."
            ),
        })
