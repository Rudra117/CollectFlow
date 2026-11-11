"""Tests for Decimal money math, GST/TDS, rounding, INR formatting, and UPI links."""

from decimal import Decimal

import pytest

from app.domain.money import (
    build_upi_uri,
    compute_invoice_amounts,
    format_inr,
    round_money,
    to_decimal,
)


def test_gst_and_tds_math_exact_decimal() -> None:
    amounts = compute_invoice_amounts(
        base_amount=Decimal("100000"),
        gst_rate=Decimal("18"),
        tds_rate=Decimal("10"),
    )
    assert amounts.base_amount == Decimal("100000.00")
    assert amounts.gst_amount == Decimal("18000.00")
    assert amounts.total_amount == Decimal("118000.00")
    # TDS applies on base amount (10% of 1,00,000 = 10,000)
    assert amounts.tds_amount == Decimal("10000.00")
    assert amounts.expected_receivable == Decimal("108000.00")
    assert amounts.balance_due == Decimal("108000.00")


def test_partial_payment_and_rounding_half_up() -> None:
    # Base = 1234.56, GST 18% = 222.2208 -> 222.22, Total = 1456.78
    # TDS 2% = 24.6912 -> 24.69, Expected = 1432.09
    amounts = compute_invoice_amounts(
        base_amount="1234.56",
        gst_rate="18",
        tds_rate="2",
        amount_paid="500.00",
    )
    assert amounts.gst_amount == Decimal("222.22")
    assert amounts.total_amount == Decimal("1456.78")
    assert amounts.tds_amount == Decimal("24.69")
    assert amounts.expected_receivable == Decimal("1432.09")
    assert amounts.balance_due == Decimal("932.09")

    # Explicit HALF_UP rounding on .005 boundary
    assert round_money(Decimal("10.005")) == Decimal("10.01")
    assert round_money(Decimal("10.004")) == Decimal("10.00")


def test_rejects_float_everywhere() -> None:
    with pytest.raises(TypeError, match="float is forbidden"):
        to_decimal(100.5)
    with pytest.raises(TypeError, match="float is forbidden"):
        compute_invoice_amounts(base_amount=1000.0)
    with pytest.raises(TypeError, match="float is forbidden"):
        compute_invoice_amounts(base_amount="1000", gst_rate=18.0)
    with pytest.raises(TypeError, match="float is forbidden"):
        round_money(12.34)  # type: ignore[arg-type]


def test_validation_bounds_on_amounts_and_rates() -> None:
    with pytest.raises(ValueError, match="greater than 0"):
        compute_invoice_amounts(base_amount="0")
    with pytest.raises(ValueError, match="greater than 0"):
        compute_invoice_amounts(base_amount="-500")
    with pytest.raises(ValueError, match="gst_rate"):
        compute_invoice_amounts(base_amount="1000", gst_rate="105")
    with pytest.raises(ValueError, match="tds_rate"):
        compute_invoice_amounts(base_amount="1000", tds_rate="-1")


def test_indian_digit_grouping_formatting() -> None:
    assert format_inr(Decimal("950")) == "₹950"
    assert format_inr(Decimal("120000")) == "₹1,20,000"
    assert format_inr(Decimal("1234567.50")) == "₹12,34,567.50"
    assert format_inr(Decimal("10000000"), show_zero_paise=True) == "₹1,00,00,000.00"
    assert format_inr(Decimal("-250000")) == "-₹2,50,000"


def test_build_upi_uri_uses_percent_encoding() -> None:
    uri = build_upi_uri(
        upi_id="studio@okaxis",
        business_name="Studio Craft India",
        amount=Decimal("59000.00"),
        invoice_number="CF-0001",
    )
    assert uri.startswith("upi://pay?")
    assert "pa=studio%40okaxis" in uri
    assert "pn=Studio%20Craft%20India" in uri
    assert "am=59000.00" in uri
    assert "tn=Invoice%20CF-0001" in uri
    assert "cu=INR" in uri
