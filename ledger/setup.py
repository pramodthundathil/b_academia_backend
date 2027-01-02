"""What a new academy's books begin with. All of it can be renamed."""

from common.dates import financial_year
from ledger.models import AccountCode as A
from ledger.models import Books, Group, Kind, Ledger, TaxCode

GROUPS = [  # name, kind, parent
    ("Cash and bank", Kind.ASSET, None),
    ("Money to receive", Kind.ASSET, None),
    ("Other current assets", Kind.ASSET, None),
    ("Fixed assets", Kind.ASSET, None),
    ("Money to pay", Kind.LIABILITY, None),
    ("PF, ESI and taxes to pay", Kind.LIABILITY, None),
    ("Loans taken", Kind.LIABILITY, None),
    ("Capital and funds", Kind.EQUITY, None),
    ("Fee income", Kind.INCOME, None),
    ("Other income", Kind.INCOME, None),
    ("Staff costs", Kind.EXPENSE, None),
    ("Running costs", Kind.EXPENSE, None),
]
LEDGERS = [  # code, name, group, key, money
    ("1001", "Cash in hand", "Cash and bank", A.CASH, "cash"),
    ("1002", "Bank account", "Cash and bank", A.BANK, "bank"),
    ("1101", "Student fees to receive", "Money to receive", "", ""),
    ("1102", "Customers to pay us", "Money to receive", A.CUSTOMERS, ""),
    ("1103", "Advances and loans to staff", "Money to receive", A.STAFF_LOANS, ""),
    ("1201", "Security deposits", "Other current assets", "", ""),
    ("1202", "Prepaid expenses", "Other current assets", "", ""),
    ("1203", "CGST to claim", "Other current assets", A.IN_CGST, ""),
    ("1204", "SGST to claim", "Other current assets", A.IN_SGST, ""),
    ("1205", "IGST to claim", "Other current assets", A.IN_IGST, ""),
    ("1301", "Furniture", "Fixed assets", "", ""),
    ("1302", "Computers", "Fixed assets", "", ""),
    ("1303", "Equipment", "Fixed assets", "", ""),
    ("1309", "Depreciation so far", "Fixed assets", "", ""),
    ("2001", "Vendors to pay", "Money to pay", A.VENDORS, ""),
    ("2002", "Salaries to pay", "Money to pay", A.SALARIES_PAYABLE, ""),
    ("2003", "Expense claims to pay", "Money to pay", A.CLAIMS_PAYABLE, ""),
    ("2004", "Outstanding expenses", "Money to pay", "", ""),
    ("2005", "Student fees received early", "Money to pay", "", ""),
    ("2101", "Employee PF to pay", "PF, ESI and taxes to pay", A.PF_PAYABLE, ""),
    ("2102", "Employer PF to pay", "PF, ESI and taxes to pay", A.EMPLOYER_PF_PAYABLE, ""),
    ("2103", "Employee ESI to pay", "PF, ESI and taxes to pay", A.ESI_PAYABLE, ""),
    ("2104", "Employer ESI to pay", "PF, ESI and taxes to pay", A.EMPLOYER_ESI_PAYABLE, ""),
    ("2105", "Income tax (TDS) to pay", "PF, ESI and taxes to pay", A.TDS_PAYABLE, ""),
    ("2106", "Professional tax to pay", "PF, ESI and taxes to pay", A.PT_PAYABLE, ""),
    ("2107", "GST to pay", "PF, ESI and taxes to pay", A.GST_PAYABLE, ""),
    ("2108", "CGST collected", "PF, ESI and taxes to pay", A.OUT_CGST, ""),
    ("2109", "SGST collected", "PF, ESI and taxes to pay", A.OUT_SGST, ""),
    ("2110", "IGST collected", "PF, ESI and taxes to pay", A.OUT_IGST, ""),
    ("2111", "GST on reverse charge", "PF, ESI and taxes to pay", A.GST_REVERSE, ""),
    ("2201", "Loans payable", "Loans taken", "", ""),
    ("3001", "Capital", "Capital and funds", "", ""),
    ("3002", "Retained earnings", "Capital and funds", A.RETAINED, ""),
    ("3003", "General reserve", "Capital and funds", "", ""),
    ("3009", "Opening balance difference", "Capital and funds", A.OPENING, ""),
    ("4001", "Tuition fees", "Fee income", A.TUITION, ""),
    ("4002", "Admission fees", "Fee income", "", ""),
    ("4003", "Registration fees", "Fee income", "", ""),
    ("4004", "Examination fees", "Fee income", "", ""),
    ("4005", "Certificate fees", "Fee income", "", ""),
    ("4006", "Study materials", "Fee income", "", ""),
    ("4101", "Other income", "Other income", "", ""),
    ("4102", "Donations", "Other income", "", ""),
    ("4103", "Recovered from staff", "Other income", A.STAFF_RECOVERIES, ""),
    ("5001", "Salaries", "Staff costs", A.SALARIES, ""),
    ("5002", "Employer PF", "Staff costs", A.EMPLOYER_PF, ""),
    ("5003", "Employer ESI", "Staff costs", A.EMPLOYER_ESI, ""),
    ("5004", "Gratuity", "Staff costs", A.GRATUITY, ""),
    ("5005", "Staff expense claims", "Staff costs", A.STAFF_EXPENSES, ""),
    ("5006", "Training", "Staff costs", "", ""),
    ("5101", "Rent", "Running costs", "", ""),
    ("5102", "Electricity", "Running costs", "", ""),
    ("5103", "Water", "Running costs", "", ""),
    ("5104", "Internet and telephone", "Running costs", "", ""),
    ("5105", "Transport", "Running costs", "", ""),
    ("5106", "Marketing", "Running costs", "", ""),
    ("5107", "Stationery and printing", "Running costs", "", ""),
    ("5108", "Teaching materials", "Running costs", "", ""),
    ("5109", "Repairs and maintenance", "Running costs", "", ""),
    ("5110", "Software and hosting", "Running costs", "", ""),
    ("5111", "Professional fees", "Running costs", "", ""),
    ("5112", "Bank charges", "Running costs", "", ""),
    ("5113", "Depreciation", "Running costs", "", ""),
    ("5114", "Other expenses", "Running costs", "", ""),
    ("5115", "Rounding", "Running costs", A.ROUNDING, ""),
]
# What the list begins with. The academy changes it when the government changes a rate.
TAX_CODES = [  # name, kind, rate
    ("GST 5%", "taxable", 5),
    ("GST 18%", "taxable", 18),
    ("GST 40%", "taxable", 40),
    ("Nil rated", "nil", 0),
    ("Exempt", "exempt", 0),
    ("Outside GST", "outside", 0),
]


def set_up(academy, day) -> None:
    """`day` is today where the academy is. The books begin with the financial year it is in."""
    Books.objects.create(academy=academy, starts_on=financial_year(day)[0])
    groups = {}
    for n, (name, kind, parent) in enumerate(GROUPS, start=1):
        groups[name] = Group.objects.create(
            academy=academy, name=name, kind=kind, parent=groups.get(parent), order=n
        )
    Ledger.objects.bulk_create(
        Ledger(academy=academy, code=c, name=n, group=groups[g], key=k, money=m)
        for c, n, g, k, m in LEDGERS
    )
    TaxCode.objects.bulk_create(
        TaxCode(academy=academy, name=n, kind=k, rate=r) for n, k, r in TAX_CODES
    )
