"""Indian GST reference data and arithmetic. No database access here."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from django.core.validators import RegexValidator

STATES = [
    ("01", "Jammu and Kashmir"), ("02", "Himachal Pradesh"), ("03", "Punjab"),
    ("04", "Chandigarh"), ("05", "Uttarakhand"), ("06", "Haryana"), ("07", "Delhi"),
    ("08", "Rajasthan"), ("09", "Uttar Pradesh"), ("10", "Bihar"), ("11", "Sikkim"),
    ("12", "Arunachal Pradesh"), ("13", "Nagaland"), ("14", "Manipur"), ("15", "Mizoram"),
    ("16", "Tripura"), ("17", "Meghalaya"), ("18", "Assam"), ("19", "West Bengal"),
    ("20", "Jharkhand"), ("21", "Odisha"), ("22", "Chhattisgarh"), ("23", "Madhya Pradesh"),
    ("24", "Gujarat"), ("26", "Dadra and Nagar Haveli and Daman and Diu"),
    ("27", "Maharashtra"), ("29", "Karnataka"), ("30", "Goa"), ("31", "Lakshadweep"),
    ("32", "Kerala"), ("33", "Tamil Nadu"), ("34", "Puducherry"),
    ("35", "Andaman and Nicobar Islands"), ("36", "Telangana"), ("37", "Andhra Pradesh"),
    ("38", "Ladakh"), ("97", "Other Territory"),
]  # fmt: skip
OUTSIDE_INDIA = "96"
STATE_NAMES = {**dict(STATES), OUTSIDE_INDIA: "Outside India"}

gstin_format = RegexValidator(
    r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$", "Enter a valid 15-character GSTIN."
)

PAISA = Decimal("0.01")


def money(value) -> Decimal:
    return Decimal(value).quantize(PAISA, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Gst:
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal

    @property
    def tax(self) -> Decimal:
        return self.cgst + self.sgst + self.igst

    @property
    def total(self) -> Decimal:
        return self.taxable + self.tax


def calculate(price: Decimal, rate: Decimal, *, inclusive: bool, same_state: bool) -> Gst:
    """Split a price into taxable value and GST.

    Exclusive: GST is added on top. Inclusive: GST is taken out, so the total equals `price`.
    Same state: equal CGST and SGST. Different state: IGST.
    """
    price, zero = money(price), Decimal("0.00")
    exact = price * rate / ((100 + rate) if inclusive else 100)
    if same_state:
        half = money(exact / 2)
        taxable = price - 2 * half if inclusive else price
        return Gst(taxable, half, half, zero)
    tax = money(exact)
    return Gst(price - tax if inclusive else price, zero, zero, tax)
