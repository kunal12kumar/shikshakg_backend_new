"""Pure math, no I/O: the rupee/paise boundary, GST breakdown and upgrade-credit rules."""

import uuid
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.modules.commerce.pricing import (
    ComponentSpec,
    OwnedCredit,
    compute_quote,
    compute_upgrade_credit,
    from_paise,
    round_money,
    tax_amount_of,
    to_paise,
)


def _paise_amount() -> st.SearchStrategy[Decimal]:
    return st.integers(min_value=0, max_value=10_000_000).map(from_paise)


@given(_paise_amount())
def test_to_paise_from_paise_round_trip(amount: Decimal) -> None:
    assert from_paise(to_paise(amount)) == amount


@pytest.mark.parametrize("amount", [Decimal("10.001"), Decimal("0.005"), Decimal("99.999")])
def test_to_paise_rejects_sub_paisa_amounts(amount: Decimal) -> None:
    with pytest.raises(ValueError, match="more than 2 decimal places"):
        to_paise(amount)


def test_to_paise_exact_values() -> None:
    assert to_paise(Decimal("199.00")) == 19900
    assert to_paise(Decimal("0.01")) == 1
    assert to_paise(Decimal("0.00")) == 0


def test_round_money_half_up() -> None:
    assert round_money(Decimal("10.005")) == Decimal("10.01")
    assert round_money(Decimal("10.004")) == Decimal("10.00")


def test_tax_amount_of_gst_inclusive_breakdown() -> None:
    # ₹118 gross at 18% GST ⇒ ₹100 net, ₹18 tax.
    assert tax_amount_of(Decimal("118.00"), Decimal("18.00")) == Decimal("18.00")


def test_tax_amount_of_zero_or_negative_gross_is_zero() -> None:
    assert tax_amount_of(Decimal("0.00"), Decimal("18.00")) == Decimal("0.00")
    assert tax_amount_of(Decimal("-5.00"), Decimal("18.00")) == Decimal("0.00")


def _spec(entitlement_type: str = "COURSE_ACCESS") -> ComponentSpec:
    return ComponentSpec(entitlement_type=entitlement_type)


def _owned(paid: str, entitlement_type: str = "COURSE_ACCESS") -> OwnedCredit:
    return OwnedCredit(
        entitlement_id=uuid.uuid4(), entitlement_type=entitlement_type, paid_amount=Decimal(paid)
    )


def test_compute_upgrade_credit_matches_exact_scope_only() -> None:
    owned = _owned("499.00", "COURSE_ACCESS")
    credit = compute_upgrade_credit([_spec("COURSE_ACCESS")], [owned])
    assert credit.amount == Decimal("499.00")
    assert credit.credited_entitlement_ids == (owned.entitlement_id,)


def test_compute_upgrade_credit_no_match_credits_nothing() -> None:
    owned = _owned("499.00", "TEST_SERIES_ACCESS")
    credit = compute_upgrade_credit([_spec("COURSE_ACCESS")], [owned])
    assert credit.amount == Decimal("0.00")
    assert credit.credited_entitlement_ids == ()


def test_compute_quote_caps_credit_at_order_total() -> None:
    owned = _owned("5000.00", "COURSE_ACCESS")
    quote = compute_quote(
        price_amount=Decimal("999.00"),
        gst_rate=Decimal("18.00"),
        components=[_spec("COURSE_ACCESS")],
        owned=[owned],
    )
    assert quote.upgrade_credit == Decimal("999.00")
    assert quote.line_total == Decimal("0.00")
    assert quote.credited_entitlement_ids == (owned.entitlement_id,)
    assert "capped" in quote.explanation[-1].lower()


def test_compute_quote_never_goes_negative_with_discount_and_credit() -> None:
    owned = _owned("1000.00", "COURSE_ACCESS")
    quote = compute_quote(
        price_amount=Decimal("500.00"),
        gst_rate=Decimal("18.00"),
        components=[_spec("COURSE_ACCESS")],
        owned=[owned],
        discount=Decimal("500.00"),
    )
    assert quote.line_total == Decimal("0.00")
    assert quote.upgrade_credit == Decimal("0.00")


def test_compute_quote_rejects_negative_inputs() -> None:
    with pytest.raises(ValueError, match="must not be negative"):
        compute_quote(
            price_amount=Decimal("-1.00"), gst_rate=Decimal("18.00"), components=[], owned=[]
        )
