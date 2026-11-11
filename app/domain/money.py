"""Paise-safe Decimal money math, INR Indian grouping formatter, and UPI URI builder."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import quote, urlencode

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")
TWO_PLACES = Decimal("0.01")
SETTLEMENT_TOLERANCE = Decimal("1.00")


def to_decimal(value: Decimal | int | str, field_name: str = "amount") -> Decimal:
    """Convert int/str/Decimal to Decimal while strictly forbidding float."""
    if isinstance(value, float):
        raise TypeError(f"float is forbidden for {field_name}; pass Decimal or str.")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, str)):
        raw = str(value).strip()
        if not raw:
            raise ValueError(f"{field_name} cannot be empty.")
        try:
            d = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal for {field_name}: {value!r}") from exc
    else:
        raise TypeError(f"Unsupported type for {field_name}: {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"Non-finite value for {field_name}: {value!r}")
    return d


def round_money(value: Decimal) -> Decimal:
    """Round a Decimal to 2 decimal places (paise) using ROUND_HALF_UP."""
    if isinstance(value, float):
        raise TypeError("float is forbidden in round_money; use Decimal.")
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class InvoiceAmounts:
    """Server-computed invoice monetary breakdown."""

    base_amount: Decimal
    gst_rate: Decimal
    gst_amount: Decimal
    total_amount: Decimal
    tds_rate: Decimal
    tds_amount: Decimal
    expected_receivable: Decimal
    amount_paid: Decimal
    balance_due: Decimal


def compute_invoice_amounts(
    base_amount: Decimal | int | str,
    gst_rate: Decimal | int | str = Decimal("18"),
    tds_rate: Decimal | int | str = Decimal("0"),
    amount_paid: Decimal | int | str = ZERO,
) -> InvoiceAmounts:
    """Compute GST, total, TDS (on base_amount), expected receivable, and balance due."""
    base = round_money(to_decimal(base_amount, "base_amount"))
    gst_r = round_money(to_decimal(gst_rate, "gst_rate"))
    tds_r = round_money(to_decimal(tds_rate, "tds_rate"))
    paid = round_money(to_decimal(amount_paid, "amount_paid"))

    if base <= ZERO:
        raise ValueError("base_amount must be greater than 0.")
    if gst_r < ZERO or gst_r > HUNDRED:
        raise ValueError("gst_rate must be between 0 and 100.")
    if tds_r < ZERO or tds_r > HUNDRED:
        raise ValueError("tds_rate must be between 0 and 100.")
    if paid < ZERO:
        raise ValueError("amount_paid cannot be negative.")

    gst_amount = round_money(base * gst_r / HUNDRED)
    total_amount = round_money(base + gst_amount)
    # Per Indian CBDT rules, TDS applies to taxable base_amount excluding GST.
    tds_amount = round_money(base * tds_r / HUNDRED)
    expected_receivable = max(ZERO, round_money(total_amount - tds_amount))
    balance_due = max(ZERO, round_money(expected_receivable - paid))

    return InvoiceAmounts(
        base_amount=base,
        gst_rate=gst_r,
        gst_amount=gst_amount,
        total_amount=total_amount,
        tds_rate=tds_r,
        tds_amount=tds_amount,
        expected_receivable=expected_receivable,
        amount_paid=paid,
        balance_due=balance_due,
    )


def _group_indian_digits(digits: str) -> str:
    """Apply Indian 2,2,3 digit grouping to an integer digit string."""
    if len(digits) <= 3:
        return digits
    last_three = digits[-3:]
    rest = digits[:-3]
    groups: list[str] = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    groups.reverse()
    return f"{','.join(groups)},{last_three}"


def format_inr(amount: Decimal | int | str, show_zero_paise: bool = False) -> str:
    """Format a Decimal monetary amount in Indian digit grouping with ₹ prefix."""
    d = round_money(to_decimal(amount, "amount"))
    sign = "-" if d < ZERO else ""
    abs_val = abs(d)
    int_part, dec_part = f"{abs_val:.2f}".split(".")
    grouped = _group_indian_digits(int_part)
    if dec_part == "00" and not show_zero_paise:
        return f"{sign}₹{grouped}"
    return f"{sign}₹{grouped}.{dec_part}"


def build_upi_uri(
    upi_id: str,
    business_name: str,
    amount: Decimal | int | str,
    invoice_number: str,
) -> str:
    """Build a standard upi://pay deep link URI with percent-encoded spaces."""
    pa = upi_id.strip()
    if not pa:
        raise ValueError("upi_id is required to generate a UPI payment link.")
    amt = round_money(to_decimal(amount, "amount"))
    params: dict[str, str] = {
        "pa": pa,
        "pn": business_name.strip() or "CollectFlow",
        "am": f"{amt:.2f}",
        "tn": f"Invoice {invoice_number}",
        "cu": "INR",
    }
    return "upi://pay?" + urlencode(params, quote_via=quote)
