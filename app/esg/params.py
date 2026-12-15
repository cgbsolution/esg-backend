"""Company parameters: cited, versioned numbers that are chosen, not measured."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models_platform import EsgParameter


@dataclass(frozen=True)
class Spec:
    label: str
    unit: str
    default: float | None  # used when the company has set nothing; None = the figure is not shown
    help: str


SPECS = {
    "PPP_FACTOR": Spec("Rupee to US dollar conversion for purchasing power parity", "INR per intl $", None,
                       "BRSR Core asks for intensity per rupee of turnover adjusted for PPP. Enter the factor SEBI or the IMF publishes for the year, with its source."),
    "DISCOUNT_RATE": Spec("Discount rate for abatement projects", "%", 10.0, "Used for net present value in the abatement cost curve."),
    "OCR_PAGE_CAP": Spec("Bill pages read by AI each month", "pages", 2000.0, "Reading stops for the month at this number."),
    "INTERNAL_CARBON_PRICE": Spec("Internal carbon price", "₹/tCO2e", None, "Shown as a line on the abatement cost curve."),
    "GRID_FACTOR_TREND": Spec("Yearly change of the grid emission factor", "%", 0.0, "Starting value for new scenarios."),
}


async def current(db: AsyncSession, partition: str) -> dict[str, EsgParameter]:
    return {p.code: p for p in (await db.execute(select(EsgParameter).where(EsgParameter.partition == partition, EsgParameter.isCurrent))).scalars()}


async def value(db: AsyncSession, partition: str, code: str) -> float | None:
    p = (await current(db, partition)).get(code)
    return p.value if p and p.value is not None else SPECS[code].default


async def set_value(db: AsyncSession, partition: str, code: str, v: float | None, *, source: str | None, year: str | None,
                    note: str | None, user_id: str | None) -> EsgParameter:
    """A new version. ``verified`` only with a source: an uncited number is never called a fact."""
    old = (await current(db, partition)).get(code)
    if old:
        old.isCurrent = False
        await db.flush()
    p = EsgParameter(partition=partition, code=code, version=(old.version + 1) if old else 1, value=v, unit=SPECS[code].unit, source=source,
                     sourceYear=year, note=note, status="verified" if source and source.strip() else "needs_source_check", createdById=user_id)
    db.add(p)
    await db.flush()
    return p
