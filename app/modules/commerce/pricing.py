"""Pure pricing math (plan §11.2-11.3): the rupee/paise boundary, GST breakdown and the upgrade
credit path. No I/O, no database session — every rule here is unit-tested in isolation.

Money is always `Decimal`, quantized to 2 places with `ROUND_HALF_UP`; float never touches a
rupee amount, and `to_paise` fails loudly on anything finer than a paisa instead of truncating.
"""

import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

TWO_PLACES = Decimal("0.01")


def round_money(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def to_paise(amount: Decimal) -> int:
    """The Razorpay boundary: rupees → integer paise. Raises rather than silently truncating a
    sub-paisa amount (plan §7.1: "never via float")."""
    scaled = amount * 100
    whole = scaled.to_integral_value()
    if scaled != whole:
        raise ValueError(f"amount has more than 2 decimal places: {amount}")
    return int(whole)


def from_paise(paise: int) -> Decimal:
    return round_money(Decimal(paise) / 100)


def tax_amount_of(gross: Decimal, gst_rate: Decimal) -> Decimal:
    """The GST portion already inside a GST-inclusive `gross` amount (a display/reporting
    breakdown; `gross` itself is what the student pays, tax is never added on top)."""
    if gross <= 0:
        return Decimal("0.00")
    net = gross / (Decimal("1") + gst_rate / Decimal("100"))
    return round_money(gross - net)


@dataclass(frozen=True, slots=True)
class ComponentSpec:
    """One thing a product grants (a COMBO has two)."""

    entitlement_type: str
    course_id: uuid.UUID | None = None
    test_series_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class OwnedCredit:
    """An active entitlement the student already holds for this exam, and what they actually
    paid for it (never list price — plan §11.3, to close a coupon-laundering path)."""

    entitlement_id: uuid.UUID
    entitlement_type: str
    paid_amount: Decimal
    course_id: uuid.UUID | None = None
    test_series_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class UpgradeCredit:
    amount: Decimal
    credited_entitlement_ids: tuple[uuid.UUID, ...]
    explanation: tuple[str, ...]


def compute_upgrade_credit(
    components: list[ComponentSpec], owned: list[OwnedCredit]
) -> UpgradeCredit:
    """Sum what was actually paid for each owned entitlement whose (type, scope) exactly
    matches one of the product's components. A component with no owned match credits nothing —
    there is no partial credit across mismatched scopes."""
    matched_ids: list[uuid.UUID] = []
    total = Decimal("0.00")
    explanation: list[str] = []
    for component in components:
        match = next(
            (
                item
                for item in owned
                if item.entitlement_type == component.entitlement_type
                and item.course_id == component.course_id
                and item.test_series_id == component.test_series_id
            ),
            None,
        )
        if match is not None:
            total += match.paid_amount
            matched_ids.append(match.entitlement_id)
            explanation.append(
                f"₹{match.paid_amount} already paid for {component.entitlement_type} credited"
            )
    return UpgradeCredit(round_money(total), tuple(matched_ids), tuple(explanation))


@dataclass(frozen=True, slots=True)
class Quote:
    unit_price: Decimal
    discount: Decimal
    upgrade_credit: Decimal
    line_total: Decimal  # what the student pays now
    tax_amount: Decimal  # GST portion inside line_total (informational)
    gst_rate: Decimal
    credited_entitlement_ids: tuple[uuid.UUID, ...]
    explanation: tuple[str, ...]


def compute_quote(
    *,
    price_amount: Decimal,
    gst_rate: Decimal,
    components: list[ComponentSpec],
    owned: list[OwnedCredit],
    discount: Decimal = Decimal("0.00"),
) -> Quote:
    if price_amount < 0 or discount < 0:
        raise ValueError("price_amount and discount must not be negative")
    credit = compute_upgrade_credit(components, owned)
    room = max(price_amount - discount, Decimal("0.00"))
    capped_credit = min(credit.amount, room)
    line_total = round_money(price_amount - discount - capped_credit)
    explanation = list(credit.explanation)
    if capped_credit < credit.amount:
        explanation.append("Upgrade credit capped at the order total")
    return Quote(
        unit_price=price_amount,
        discount=discount,
        upgrade_credit=capped_credit,
        line_total=line_total,
        tax_amount=tax_amount_of(line_total, gst_rate),
        gst_rate=gst_rate,
        # A matched component is fully superseded even if the cap left some of its value
        # uncredited in rupees: superseding is about scope overlap, not exact reconciliation.
        credited_entitlement_ids=credit.credited_entitlement_ids,
        explanation=tuple(explanation),
    )
