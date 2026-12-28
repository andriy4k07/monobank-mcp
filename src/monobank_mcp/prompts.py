"""MCP-prompts для типових задач по monobank.

Кожен prompt повертає одне пользовательське сообщение з покроковою
инструкцией, что опирается на инструменты сервера.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

Month = Annotated[str, Field(description=(
    "Місяць у форматі YYYY-MM (наприклад 2026-05)"
))]


def register(mcp: MCPServer) -> None:
    @mcp.prompt(
        name="audit_vitrat",
        title="Місячний аудит витрат",
        description="Покроковий розбір витрат за місяць з категоріями й висновками",
    )
    def audit_vitrat(month: Month) -> str:
        return f"""Проведи аудит витрат за {month} за даними monobank.

Крокі:
1. Почни з get_financial_summary (month={month}): у ньому підсумки, топ-категорії,
   порівняння, нетипові та регулярні платежі й повнота даних (data.warnings).
2. Якщо даних бракує або вони застарілі, виклич crawl_transactions
   без параметрів: завантажиться лише нове. Стан кешу — cache_status.
3. Виклич get_currency_rates, щоб конвертація сум у гривні спиралася на свіжий курс.
4. За потреби деталізуй структуру витрат через analyze_spending (since={month}-01,
   до кінця місяця, group_by=category, top=15) і перевір динаміку
   group_by=day — чи є аномальні дні. Повні зміни проти попередніх місяців і
   нетипові платежі дає compare_months (month={month}), підписки — find_recurring.
5. Підозрілі або найбільші транзакції переглянь через read_cache
   (direction=expense, sort=amount) та get_statement для точного вікна.
6. У звіті називай: загальні надходження та витрати, топ-категорії з сумами
   і частками, нетипові великі платежі, підсумкові рекомендації.
Суми подавай у гривнях із копійками; не вигадувай транзакцій — лише те,
що повернули інструменти."""

    @mcp.prompt(
        name="ohliad_balanu",
        title="Звіт по балансах",
        description="Знімок балансів рахунків і накопичень з рухом за тиждень",
    )
    def ohliad_balanu() -> str:
        return """Зроби звіт по балансах monobank.

Крокі:
1. Виклич get_client_info (з маскуванням ПДн) — перелік рахунків, карток,
   валют, балансів і кредитних лімітів.
2. Для рахунків з іноземною валютою виклич get_currency_rates і перерахуй
   еквівалент у гривнях.
3. Оціни рух за останні 7 днів: cache_status, за потреби crawl_transactions
   (за замовчуванням — останні вікна), потім read_cache direction=income та
   direction=expense.
4. У відповіді зведи таблицю: рахунок, валюта, баланс, зміна за тиждень,
   кредитний ліміт; відзнач рахунки з від'ємним балансом або простроченими
   даними кешу.
Ніяких реальних ПІБ та IBAN у звіті — лише замасковані значення з
інструментів."""
