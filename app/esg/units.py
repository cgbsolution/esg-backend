"""Explicit unit conversions. Every conversion returns a human-readable note
that is stored on the ledger row (``conversionNote``) so the audit trail shows
exactly how the entered value became the canonical one.

Only linear, dimension-preserving conversions are allowed. Anything else is a
hard error — a value entered in an incompatible unit is rejected, never guessed.
"""

from __future__ import annotations

from dataclasses import dataclass

from .formatting import num

# dimension -> {unit: factor to the dimension's base unit}
_DIMENSIONS: dict[str, tuple[str, dict[str, float]]] = {
    "energy_elec": ("kWh", {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0, "GWh": 1_000_000.0}),
    "energy_heat": ("GJ", {"MJ": 0.001, "GJ": 1.0, "TJ": 1000.0}),
    "volume_liquid": ("L", {"mL": 0.001, "L": 1.0, "kL": 1000.0}),
    "volume_water": ("kL", {"L": 0.001, "kL": 1.0, "m3": 1.0, "ML": 1000.0}),
    "volume_gas": ("scm", {"scm": 1.0, "m3": 1.0, "MMSCM": 1_000_000.0}),
    "mass": ("kg", {"g": 0.001, "kg": 1.0, "t": 1000.0, "MT": 1000.0}),
    "mass_t": ("t", {"kg": 0.001, "t": 1.0, "MT": 1.0}),
    "time": ("h", {"min": 1 / 60, "h": 1.0}),
    "count": ("count", {"count": 1.0, "pcs": 1.0, "nos": 1.0}),
    "currency": ("INR", {"INR": 1.0, "INR lakh": 100_000.0, "INR crore": 10_000_000.0}),
    "distance_pass": ("pkm", {"pkm": 1.0}),
    "distance_freight": ("tkm", {"tkm": 1.0}),
    "percent": ("%", {"%": 1.0}),
    "flag": ("flag", {"flag": 1.0}),  # a yes / no answer: 1 yes, 0 no
}

# canonical unit of a metric -> dimension key
_CANONICAL_DIMENSION = {
    "kWh": "energy_elec",
    "GJ": "energy_heat",
    "L": "volume_liquid",
    "kL": "volume_water",
    "scm": "volume_gas",
    "kg": "mass",
    "t": "mass_t",
    "h": "time",
    "count": "count",
    "pcs": "count",
    "INR": "currency",
    "pkm": "distance_pass",
    "tkm": "distance_freight",
    "%": "percent",
    "flag": "flag",
}


class UnitError(ValueError):
    pass


@dataclass(frozen=True)
class Converted:
    value: float
    unit: str
    note: str | None


def allowed_units(canonical: str) -> list[str]:
    dim = _CANONICAL_DIMENSION.get(canonical)
    if dim is None:
        return [canonical]
    return list(_DIMENSIONS[dim][1].keys())


def to_canonical(value: float, unit: str, canonical: str) -> Converted:
    """Convert ``value`` in ``unit`` to the metric's canonical unit."""
    if unit == canonical:
        return Converted(float(value), canonical, None)
    dim = _CANONICAL_DIMENSION.get(canonical)
    if dim is None:
        raise UnitError(f"No conversions are defined for '{canonical}'; enter the value in {canonical}.")
    base, table = _DIMENSIONS[dim]
    if unit not in table:
        raise UnitError(f"'{unit}' cannot be converted to {canonical}. Allowed: {', '.join(table)}.")
    factor = table[unit] / table[canonical]
    out = float(value) * factor
    # Indian grouping, never exponent notation: "1,500 kL × 1,000 = 15,00,000 L".
    return Converted(out, canonical, f"{num(value, 6)} {unit} × {num(factor, 9)} = {num(out, 6)} {canonical}")


def fmt_inr(value: float | None) -> str:
    """Indian digit grouping: 12,34,56,789."""
    if value is None:
        return "—"
    neg = value < 0
    whole, _, frac = f"{abs(value):.2f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    s = ",".join(groups + [tail]) if groups else tail
    return f"{'-' if neg else ''}₹{s}.{frac}"
