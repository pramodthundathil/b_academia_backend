from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import F, Q

from common.models import StoredFile, TenantOwnedModel

pan_format = RegexValidator(r"^[A-Z]{5}\d{4}[A-Z]$", "A PAN looks like ABCDE1234F.")
uan_format = RegexValidator(r"^\d{12}$", "A UAN has 12 digits.")
esi_format = RegexValidator(r"^\d{10}(\d{7})?$", "An ESI number has 10 or 17 digits.")
four_digits = RegexValidator(r"^\d{4}$", "Enter only the last 4 digits.")
ifsc_format = RegexValidator(r"^[A-Z]{4}0[A-Z0-9]{6}$", "An IFSC looks like SBIN0001234.")
bank_format = RegexValidator(r"^\d{6,18}$", "A bank account number has 6 to 18 digits.")

_PERCENT = [MinValueValidator(0), MaxValueValidator(100)]


def percent(default: str, name: str = "") -> models.DecimalField:
    return models.DecimalField(
        name or None, max_digits=5, decimal_places=2, default=Decimal(default), validators=_PERCENT
    )


def money(**kwargs) -> models.DecimalField:
    kwargs = {"max_digits": 12, "decimal_places": 2, "validators": [MinValueValidator(0)], **kwargs}
    return models.DecimalField(**kwargs)


def user_link() -> models.ForeignKey:
    return models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )


def default_week_off() -> list[int]:
    return [6]  # Sunday; Monday is 0


class HrSettings(TenantOwnedModel):
    """An academy's rules. The rates are those of India on 2 January 2027; each academy can change
    them when the law does. A payslip keeps the numbers it was made with."""

    week_off = models.JSONField(default=default_week_off)
    leave_year_month = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(12)]
    )
    next_code = models.PositiveIntegerField(default=1)

    # Under the Code on Social Security, allowances above half of the pay count as wages too.
    wage_floor = percent("50")

    pf_on = models.BooleanField(default=False)
    pf_code = models.CharField(max_length=30, blank=True)
    pf_rate = percent("12")
    eps_rate = percent("8.33")
    edli_rate = percent("0.5")
    pf_admin_rate = percent("0.5")
    pf_admin_minimum = money(default=Decimal("500"))
    pf_ceiling = money(default=Decimal("25000"))

    esi_on = models.BooleanField(default=False)
    esi_code = models.CharField(max_length=30, blank=True)
    esi_rate = percent("0.75")
    esi_employer_rate = percent("3.25")
    esi_ceiling = money(default=Decimal("21000"))
    esi_free_daily_wage = money(default=Decimal("176"))

    gratuity_years = models.PositiveSmallIntegerField(default=5)
    gratuity_most = money(default=Decimal("2000000"))

    notice_days = models.PositiveSmallIntegerField(default=30)
    hours_a_day = models.DecimalField(
        max_digits=4, decimal_places=2, default=Decimal("8"), validators=[MinValueValidator(1)]
    )
    overtime_times = models.DecimalField(  # times the usual pay of an hour
        max_digits=4, decimal_places=2, default=Decimal("2"), validators=[MinValueValidator(0)]
    )
    remind_days = models.PositiveSmallIntegerField(  # 0 is never
        default=2, validators=[MaxValueValidator(30)]
    )
    check_in_on = models.BooleanField(default=False)
    check_in_place = models.BooleanField(default=False)  # also save where they are
    show_birthdays = models.BooleanField(default=True)
    told_on = models.DateField(null=True, blank=True)  # the last day reminders went out

    class Meta:
        constraints = [models.UniqueConstraint(fields=["academy"], name="one_hr_settings")]

    def __str__(self):
        return f"HR settings of {self.academy}"


class Department(TenantOwnedModel):
    name = models.CharField(max_length=60)
    head = models.ForeignKey(
        "Employee", null=True, blank=True, on_delete=models.SET_NULL, related_name="heads"
    )

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="department_name_per_academy")
        ]

    def __str__(self):
        return self.name


class Shift(TenantOwnedModel):
    """Working hours. One that ends before it starts runs over midnight."""

    name = models.CharField(max_length=60)
    starts = models.TimeField()
    ends = models.TimeField()
    grace = models.PositiveSmallIntegerField(default=10)  # minutes
    is_flexible = models.BooleanField(default=False)  # nobody is late
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["starts", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="shift_name_per_academy")
        ]

    def __str__(self):
        return self.name


class Employee(TenantOwnedModel):
    """Someone who works at the academy. Most also sign in, through `membership`; a driver or a
    cleaner may not. Name, email and phone of those who sign in come from their account."""

    class Type(models.TextChoices):
        PERMANENT = "permanent", "Permanent"
        PROBATION = "probation", "On probation"
        FIXED_TERM = "fixed_term", "Fixed term"
        PART_TIME = "part_time", "Part time"
        VISITING = "visiting", "Visiting"
        INTERN = "intern", "Intern"

    class Gender(models.TextChoices):
        FEMALE = "female", "Female"
        MALE = "male", "Male"
        OTHER = "other", "Other"

    class ExitReason(models.TextChoices):
        RESIGNED = "resigned", "Resigned"
        CONTRACT_ENDED = "contract_ended", "Contract ended"
        RETIRED = "retired", "Retired"
        DISMISSED = "dismissed", "Dismissed"
        DEATH = "death", "Death"
        DISABLED = "disabled", "Disablement"
        OTHER = "other", "Other"

    membership = models.OneToOneField(
        "rbac.Membership",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="employee",
    )
    full_name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)

    code = models.CharField(max_length=20)
    department = models.ForeignKey(
        Department, null=True, blank=True, on_delete=models.SET_NULL, related_name="employees"
    )
    job_title = models.CharField(max_length=80, blank=True)
    type = models.CharField(max_length=10, choices=Type.choices, default=Type.PERMANENT)
    manager = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="reports"
    )
    shift = models.ForeignKey(
        Shift, null=True, blank=True, on_delete=models.SET_NULL, related_name="employees"
    )
    joined_on = models.DateField()
    probation_ends_on = models.DateField(null=True, blank=True)
    confirmed_on = models.DateField(null=True, blank=True)
    contract_ends_on = models.DateField(null=True, blank=True)
    left_on = models.DateField("last day", null=True, blank=True)
    exit_reason = models.CharField(max_length=14, choices=ExitReason.choices, blank=True)
    exit_note = models.CharField(max_length=300, blank=True)

    # Private: shown only with `employee.view_private`, and to the person.
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=6, choices=Gender.choices, blank=True)
    address = models.TextField(max_length=300, blank=True)
    emergency_name = models.CharField(max_length=100, blank=True)
    emergency_phone = models.CharField(max_length=20, blank=True)
    pan = models.CharField(max_length=10, blank=True, validators=[pan_format])
    aadhaar_last4 = models.CharField(max_length=4, blank=True, validators=[four_digits])
    bank_name = models.CharField(max_length=80, blank=True)
    bank_account = models.CharField(max_length=18, blank=True, validators=[bank_format])
    bank_ifsc = models.CharField(max_length=11, blank=True, validators=[ifsc_format])

    pf_member = models.BooleanField(default=False)
    pf_on_full_wage = models.BooleanField(default=False)
    eps_member = models.BooleanField(default=True)
    uan = models.CharField(max_length=12, blank=True, validators=[uan_format])
    esi_member = models.BooleanField(default=False)
    esi_number = models.CharField(max_length=17, blank=True, validators=[esi_format])

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["academy", "left_on"]),
            models.Index(fields=["academy", "joined_on"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["academy", "code"], name="employee_code_per_academy"),
            models.CheckConstraint(
                condition=Q(left_on=None) | Q(left_on__gte=F("joined_on")),
                name="employee_leaves_after_joining",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"

    @property
    def name(self) -> str:
        return self.membership.user.full_name if self.membership_id else self.full_name


class EmployeeDocument(StoredFile):
    FOLDER = "employees"

    class Kind(models.TextChoices):
        AADHAAR = "aadhaar", "Aadhaar"
        PAN = "pan", "PAN card"
        PHOTO = "photo", "Photo"
        RESUME = "resume", "Resume"
        EDUCATION = "education", "Education certificate"
        EXPERIENCE = "experience", "Experience letter"
        OFFER = "offer", "Offer letter"
        CONTRACT = "contract", "Contract"
        BANK = "bank", "Bank proof"
        PF = "pf", "PF or ESI form"
        POLICE = "police", "Police clearance"
        CERTIFICATION = "certification", "Professional certification"
        MEDICAL = "medical", "Medical"
        RESIGNATION = "resignation", "Resignation or relieving letter"
        OTHER = "other", "Other"

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="documents")
    kind = models.CharField(max_length=13, choices=Kind.choices)
    title = models.CharField(max_length=120, blank=True)
    expires_on = models.DateField(null=True, blank=True)
    added_by = user_link()

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["academy", "-created_at"]),
            models.Index(fields=["academy", "expires_on"]),
        ]


# --- salary --------------------------------------------------------------------------
class PayComponent(TenantOwnedModel):
    """A line of a salary, such as Basic or HRA. Each academy names its own."""

    class Kind(models.TextChoices):
        EARNING = "earning", "Earning"
        DEDUCTION = "deduction", "Deduction"

    class Goes(models.TextChoices):
        """Where a deduction is owed to, which the books need to know."""

        ACADEMY = "", "Kept by the academy"
        TDS = "tds", "Income tax (TDS)"
        PT = "pt", "Professional tax"

    name = models.CharField(max_length=60)
    kind = models.CharField(max_length=9, choices=Kind.choices)
    is_wage = models.BooleanField(
        default=False, help_text="Counts for PF, ESI and gratuity, as Basic and DA do."
    )
    goes_to = models.CharField(max_length=3, choices=Goes.choices, blank=True, default="")
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["-kind", "order", "id"]  # earnings first
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="component_name_per_academy")
        ]

    def __str__(self):
        return self.name


class Salary(TenantOwnedModel):
    """What someone is paid each month, from a month on. A raise is a new one."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="salaries")
    starts_on = models.DateField()  # the first day of a month
    note = models.CharField(max_length=200, blank=True)
    by_user = user_link()

    class Meta:
        verbose_name_plural = "salaries"
        ordering = ["-starts_on"]
        constraints = [
            models.UniqueConstraint(fields=["employee", "starts_on"], name="one_salary_per_month")
        ]

    def __str__(self):
        return f"{self.employee_id} from {self.starts_on}"


class SalaryLine(TenantOwnedModel):
    salary = models.ForeignKey(Salary, on_delete=models.CASCADE, related_name="lines")
    component = models.ForeignKey(PayComponent, on_delete=models.RESTRICT, related_name="lines")
    amount = money()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["salary", "component"], name="component_once_a_salary")
        ]

    def __str__(self):
        return f"{self.component_id}: {self.amount}"


# --- leave and attendance --------------------------------------------------------------
class LeaveType(TenantOwnedModel):
    name = models.CharField(max_length=40)
    is_paid = models.BooleanField(default=True)
    days_a_year = models.DecimalField(
        max_digits=5, decimal_places=1, default=0, validators=[MinValueValidator(0)]
    )
    carry_most = models.DecimalField(
        "most days carried to the next year",
        max_digits=5,
        decimal_places=1,
        default=0,
        validators=[MinValueValidator(0)],
    )
    # Days left are paid for in the final settlement.
    pays_out = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="leave_type_per_academy")
        ]

    def __str__(self):
        return self.name


class LeaveAllowance(TenantOwnedModel):
    """The days someone has in one leave year, once they are settled. Until then they are worked
    out from the type. `hr.leave` does both."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="allowances")
    type = models.ForeignKey(LeaveType, on_delete=models.CASCADE, related_name="allowances")
    year = models.PositiveSmallIntegerField()  # the year the leave year starts in
    granted = models.DecimalField(max_digits=5, decimal_places=1)
    carried = models.DecimalField(max_digits=5, decimal_places=1, default=0)
    adjusted = models.DecimalField(max_digits=5, decimal_places=1, default=0)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "type", "year"], name="one_allowance_per_year"
            )
        ]

    def __str__(self):
        return f"{self.employee_id} {self.type_id} {self.year}"


class LeaveRequest(TenantOwnedModel):
    class Status(models.TextChoices):
        REQUESTED = "requested", "Waiting"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"
        CANCELLED = "cancelled", "Cancelled"

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="leave_requests")
    type = models.ForeignKey(LeaveType, on_delete=models.RESTRICT, related_name="requests")
    first = models.DateField()
    last = models.DateField()
    half_day = models.BooleanField(default=False)
    days = models.DecimalField(max_digits=5, decimal_places=1)  # without weekly offs and holidays
    year = models.PositiveSmallIntegerField()  # the leave year it is taken from
    reason = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.REQUESTED)
    decided_by = user_link()
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-first", "-id"]
        indexes = [
            models.Index(fields=["academy", "status", "-first"]),
            models.Index(fields=["employee", "status", "first"]),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(last__gte=F("first")), name="leave_ends_after_start")
        ]

    def __str__(self):
        return f"{self.employee_id}: {self.first} to {self.last}"


class Holiday(TenantOwnedModel):
    day = models.DateField()
    name = models.CharField(max_length=80)

    class Meta:
        ordering = ["day"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "day"], name="one_holiday_per_day")
        ]

    def __str__(self):
        return f"{self.name} {self.day}"


class Attendance(TenantOwnedModel):
    """A day marked for someone. An absence or a half day without leave is not paid."""

    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        HALF_DAY = "half_day", "Half day"
        ABSENT = "absent", "Absent"

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="attendance")
    day = models.DateField()
    status = models.CharField(max_length=8, choices=Status.choices)
    in_at = models.DateTimeField(null=True, blank=True)
    out_at = models.DateTimeField(null=True, blank=True)
    late = models.PositiveSmallIntegerField(default=0)  # minutes, when more than the grace
    early = models.PositiveSmallIntegerField(default=0)
    in_place = models.CharField(max_length=40, blank=True)  # "latitude,longitude"
    out_place = models.CharField(max_length=40, blank=True)
    by_user = user_link()

    class Meta:
        verbose_name_plural = "attendance"
        ordering = ["-day", "-id"]
        indexes = [models.Index(fields=["academy", "day", "status"])]
        constraints = [
            models.UniqueConstraint(fields=["employee", "day"], name="one_attendance_per_day")
        ]

    def __str__(self):
        return f"{self.employee_id} {self.day} {self.status}"


# --- payroll ---------------------------------------------------------------------------
class PayMethod(models.TextChoices):
    BANK = "bank", "Bank transfer"
    UPI = "upi", "UPI"
    CHEQUE = "cheque", "Cheque"
    CASH = "cash", "Cash"


class Payroll(TenantOwnedModel):
    """Everyone's pay for one month."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        PAID = "paid", "Paid"

    month = models.DateField()  # its first day
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.DRAFT)
    # Employer's PF administration charge for the month, which has a minimum for the whole academy.
    pf_admin = money(default=0)
    approved_by = user_link()
    approved_at = models.DateTimeField(null=True, blank=True)
    paid_on = models.DateField(null=True, blank=True)
    method = models.CharField(max_length=6, choices=PayMethod.choices, blank=True)
    reference = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ["-month"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "month"], name="one_payroll_per_month")
        ]

    def __str__(self):
        return f"Payroll for {self.month:%B %Y}"


class Payslip(TenantOwnedModel):
    """One person's pay for the month. It keeps its own copy of everything it shows."""

    payroll = models.ForeignKey(Payroll, on_delete=models.CASCADE, related_name="payslips")
    employee = models.ForeignKey(Employee, on_delete=models.RESTRICT, related_name="payslips")
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=20)
    job_title = models.CharField(max_length=80, blank=True)
    department = models.CharField(max_length=60, blank=True)
    pan = models.CharField(max_length=10, blank=True)
    uan = models.CharField(max_length=12, blank=True)
    esi_number = models.CharField(max_length=17, blank=True)
    bank_name = models.CharField(max_length=80, blank=True)
    bank_account = models.CharField(max_length=18, blank=True)
    bank_ifsc = models.CharField(max_length=11, blank=True)

    month_days = models.PositiveSmallIntegerField()
    unpaid_days = models.DecimalField(max_digits=4, decimal_places=1)  # leave and absence
    paid_days = models.DecimalField(max_digits=4, decimal_places=1)

    wages = money()  # what PF and ESI are worked out from
    pf_wages = money(default=0)
    pf_employee = money(default=0)
    pf_employer = money(default=0)  # without the pension part
    eps_wages = money(default=0)
    eps = money(default=0)
    edli = money(default=0)
    esi_employee = money(default=0)
    esi_employer = money(default=0)

    gross = money()
    deductions = money()
    reimbursed = money(default=0)
    net = models.DecimalField(max_digits=12, decimal_places=2)  # below zero stops the approval
    warnings = models.JSONField(default=list)

    class Meta:
        ordering = ["name", "id"]
        indexes = [models.Index(fields=["payroll", "name"])]
        constraints = [
            models.UniqueConstraint(fields=["payroll", "employee"], name="one_payslip_per_month")
        ]

    def __str__(self):
        return f"{self.name}, {self.payroll_id}"


class PayslipLine(TenantOwnedModel):
    class Kind(models.TextChoices):
        EARNING = "earning", "Earning"
        DEDUCTION = "deduction", "Deduction"
        REIMBURSEMENT = "reimbursement", "Expense claim"

    payslip = models.ForeignKey(Payslip, on_delete=models.CASCADE, related_name="lines")
    kind = models.CharField(max_length=13, choices=Kind.choices)
    name = models.CharField(max_length=60)
    amount = money()
    # As in PayComponent; also pf, esi, and adv for a loan that is paid back.
    goes_to = models.CharField(max_length=3, blank=True)
    loan = models.ForeignKey(
        "Loan", null=True, blank=True, on_delete=models.SET_NULL, related_name="payslip_lines"
    )
    # Added by hand for this month only, such as a bonus. Kept when the pay is worked out again.
    by_hand = models.BooleanField(default=False)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.name}: {self.amount}"


# --- expense claims -----------------------------------------------------------------------
class ExpenseCategory(TenantOwnedModel):
    name = models.CharField(max_length=60)
    most = money(null=True, blank=True)  # for one claim
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "expense categories"
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="expense_category_per_academy")
        ]

    def __str__(self):
        return self.name


class ExpenseClaim(TenantOwnedModel):
    """Money an employee spent for the academy."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Waiting"
        APPROVED = "approved", "To be paid"
        PAID = "paid", "Paid"
        DECLINED = "declined", "Declined"
        CANCELLED = "cancelled", "Cancelled"

    employee = models.ForeignKey(Employee, on_delete=models.RESTRICT, related_name="claims")
    category = models.ForeignKey(ExpenseCategory, on_delete=models.RESTRICT, related_name="claims")
    spent_on = models.DateField()
    amount = money(validators=[MinValueValidator(Decimal("0.01"))])
    approved_amount = money(null=True, blank=True)
    about = models.CharField(max_length=300)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.REQUESTED)
    decided_by = user_link()
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    # Paid with the next salary, or by itself.
    with_salary = models.BooleanField(default=False)
    payslip = models.ForeignKey(
        Payslip, null=True, blank=True, on_delete=models.SET_NULL, related_name="claims"
    )
    paid_on = models.DateField(null=True, blank=True)
    method = models.CharField(max_length=6, choices=PayMethod.choices, blank=True)
    reference = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["academy", "status", "-created_at"]),
            models.Index(fields=["employee", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.about[:60]}: {self.amount}"


class ExpenseReceipt(StoredFile):
    FOLDER = "expenses"

    claim = models.ForeignKey(ExpenseClaim, on_delete=models.CASCADE, related_name="receipts")


class Gratuity(TenantOwnedModel):
    """Gratuity paid to someone who left, with how it was worked out."""

    employee = models.OneToOneField(Employee, on_delete=models.RESTRICT, related_name="gratuity")
    wages = money()
    years = models.DecimalField(max_digits=5, decimal_places=2)
    worked_out = money()
    amount = money(validators=[MinValueValidator(Decimal("0.01"))])
    note = models.CharField(max_length=300, blank=True)
    paid_on = models.DateField()
    method = models.CharField(max_length=6, choices=PayMethod.choices)
    reference = models.CharField(max_length=120, blank=True)
    by_user = user_link()

    class Meta:
        verbose_name_plural = "gratuity"
        ordering = ["-paid_on", "-id"]

    def __str__(self):
        return f"{self.employee_id}: {self.amount}"


# --- approvals ------------------------------------------------------------------------------
class RequestKind(models.TextChoices):
    LEAVE = "leave", "Leave"
    EXPENSE = "expense", "Expense claim"
    LOAN = "loan", "Advance or loan"
    ATTENDANCE = "attendance", "Attendance correction"
    OVERTIME = "overtime", "Overtime"
    PROFILE = "profile", "Change of details"
    RESIGNATION = "resignation", "Resignation"
    OTHER = "other", "Other request"
    # These belong to Accounts.
    VOUCHER = "voucher", "Voucher"
    BILL = "bill", "Vendor bill"
    PAY_SALARY = "pay_salary", "Salary payment"
    PAY_CLAIM = "pay_claim", "Expense claim payment"
    PAY_LOAN = "pay_loan", "Advance or loan payment"
    PAY_EXIT = "pay_exit", "Final settlement payment"
    PAY_VENDOR = "pay_vendor", "Vendor payment"


BOOK_KINDS = [
    RequestKind.VOUCHER, RequestKind.BILL, RequestKind.PAY_SALARY, RequestKind.PAY_CLAIM,
    RequestKind.PAY_LOAN, RequestKind.PAY_EXIT, RequestKind.PAY_VENDOR,
]  # fmt: skip


class Approver(models.TextChoices):
    MANAGER = "manager", "Their manager"
    HEAD = "head", "Head of their department"
    ROLE = "role", "Anyone with a role"
    PERSON = "person", "One person"


class ApprovalStep(TenantOwnedModel):
    """One step of an academy's own rule for a kind of request. Without any, whoever has the
    permission for that kind decides, in one step."""

    kind = models.CharField(max_length=12, choices=RequestKind.choices)
    order = models.PositiveSmallIntegerField()
    who = models.CharField(max_length=8, choices=Approver.choices)
    role = models.ForeignKey(
        "rbac.Role", null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    person = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    # Only asked when the days or the amount are more than this.
    above = money(null=True, blank=True)

    class Meta:
        ordering = ["kind", "order", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(~Q(who="role") | Q(role__isnull=False))
                & (~Q(who="person") | Q(person__isnull=False)),
                name="approval_step_says_who",
            )
        ]

    def __str__(self):
        return f"{self.kind} {self.order}: {self.who}"


class Approval(TenantOwnedModel):
    """Who has to agree to one request, and who has. `hr.approvals` runs it."""

    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"
        CANCELLED = "cancelled", "Withdrawn"

    kind = models.CharField(max_length=12, choices=RequestKind.choices)
    source_id = models.UUIDField()  # the request's public ID
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="approvals")
    summary = models.CharField(max_length=300)
    size = money(null=True, blank=True)  # days, hours or money
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.WAITING)
    # What earlier steps changed, such as a lower amount.
    terms = models.JSONField(default=dict)
    reminded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["academy", "status", "-created_at"])]
        constraints = [
            models.UniqueConstraint(fields=["kind", "source_id"], name="one_approval_per_request")
        ]

    def __str__(self):
        return self.summary


class ApprovalTask(TenantOwnedModel):
    """One step of one request, as the rule was when it was sent."""

    class Status(models.TextChoices):
        LATER = "later", "Not yet"
        WAITING = "waiting", "Waiting"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"
        CANCELLED = "cancelled", "Withdrawn"

    approval = models.ForeignKey(Approval, on_delete=models.CASCADE, related_name="tasks")
    order = models.PositiveSmallIntegerField()
    label = models.CharField(max_length=150)
    # Exactly one of these says who may decide.
    member = models.ForeignKey(
        "rbac.Membership", null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    role = models.ForeignKey(
        "rbac.Role", null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    permission = models.CharField(max_length=40, blank=True)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.LATER)
    by_user = user_link()
    acted_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["order", "id"]
        indexes = [
            models.Index(fields=["academy", "status", "member"]),
            models.Index(fields=["academy", "status", "role"]),
        ]

    def __str__(self):
        return f"{self.label}: {self.status}"


class StaffRequest(TenantOwnedModel):
    """What someone asks for besides leave and expenses. What each kind needs, and what its
    approval does, is in `hr.requests`."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Waiting"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"
        CANCELLED = "cancelled", "Withdrawn"

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="staff_requests")
    kind = models.CharField(max_length=12, choices=RequestKind.choices)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.REQUESTED)
    day = models.DateField(null=True, blank=True)
    amount = money(null=True, blank=True)
    months = models.PositiveSmallIntegerField(null=True, blank=True)
    hours = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    data = models.JSONField(default=dict)
    reason = models.CharField(max_length=500, blank=True)
    decided_by = user_link()
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["academy", "status", "-created_at"]),
            models.Index(fields=["employee", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} of {self.employee_id}"


# --- loans, extra pay, settlement --------------------------------------------------------------
class Loan(TenantOwnedModel):
    """An advance or loan without interest, taken back from the salary."""

    employee = models.ForeignKey(Employee, on_delete=models.RESTRICT, related_name="loans")
    request = models.OneToOneField(
        StaffRequest, null=True, blank=True, on_delete=models.SET_NULL, related_name="loan"
    )
    amount = money(validators=[MinValueValidator(Decimal("0.01"))])
    instalment = money(validators=[MinValueValidator(Decimal("0.01"))])
    starts_on = models.DateField()  # the first month it is taken from the salary
    repaid = money(default=0)
    note = models.CharField(max_length=300, blank=True)
    paid_on = models.DateField(null=True, blank=True)
    method = models.CharField(max_length=6, choices=PayMethod.choices, blank=True)
    reference = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["employee", "starts_on"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(repaid__gte=0) & Q(repaid__lte=F("amount")),
                name="loan_repaid_within_amount",
            )
        ]

    def __str__(self):
        return f"Loan of {self.employee_id}: {self.amount}"

    @property
    def left(self) -> Decimal:
        return self.amount - self.repaid


class Repayment(TenantOwnedModel):
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name="repayments")
    amount = money(validators=[MinValueValidator(Decimal("0.01"))])
    day = models.DateField()
    # From a salary, from the final settlement, or paid back by hand when neither is set.
    payroll = models.ForeignKey(
        Payroll, null=True, blank=True, on_delete=models.CASCADE, related_name="repayments"
    )
    settlement = models.ForeignKey(
        "Settlement", null=True, blank=True, on_delete=models.CASCADE, related_name="repayments"
    )
    method = models.CharField(max_length=6, choices=PayMethod.choices, blank=True)
    reference = models.CharField(max_length=120, blank=True)
    by_user = user_link()

    class Meta:
        ordering = ["-day", "-id"]

    def __str__(self):
        return f"{self.loan_id}: {self.amount}"


class PayExtra(TenantOwnedModel):
    """Something for one month's salary, known before that payroll is started: a bonus, overtime,
    arrears, or an amount to take off."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="extras")
    month = models.DateField()
    kind = models.CharField(max_length=9, choices=PayComponent.Kind.choices)
    name = models.CharField(max_length=60)
    amount = money(validators=[MinValueValidator(Decimal("0.01"))])
    by_user = user_link()

    class Meta:
        ordering = ["-month", "-id"]
        indexes = [models.Index(fields=["academy", "month"])]

    def __str__(self):
        return f"{self.name}: {self.amount}"


class Settlement(TenantOwnedModel):
    """Full and final: what is owed to someone who leaves besides their last salary, and what
    they owe."""

    employee = models.OneToOneField(Employee, on_delete=models.RESTRICT, related_name="settlement")
    paid_on = models.DateField(null=True, blank=True)
    method = models.CharField(max_length=6, choices=PayMethod.choices, blank=True)
    reference = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=300, blank=True)
    by_user = user_link()

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"Settlement of {self.employee_id}"


class SettlementLine(TenantOwnedModel):
    class Source(models.TextChoices):
        HAND = "hand", "By hand"
        GRATUITY = "gratuity", "Gratuity"
        LEAVE = "leave", "Leave left"
        LOAN = "loan", "Loan"

    settlement = models.ForeignKey(Settlement, on_delete=models.CASCADE, related_name="lines")
    kind = models.CharField(max_length=9, choices=PayComponent.Kind.choices)
    source = models.CharField(max_length=8, choices=Source.choices, default=Source.HAND)
    loan = models.ForeignKey(
        Loan, null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    name = models.CharField(max_length=80)
    amount = money(validators=[MinValueValidator(Decimal("0.01"))])

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.name}: {self.amount}"


# --- the life of an employee ----------------------------------------------------------------------
class When(models.TextChoices):
    JOINING = "joining", "Joining"
    LEAVING = "leaving", "Leaving"


class TaskTemplate(TenantOwnedModel):
    """What has to be done whenever someone joins or leaves."""

    when = models.CharField(max_length=7, choices=When.choices)
    name = models.CharField(max_length=120)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["when", "order", "id"]

    def __str__(self):
        return self.name


class EmployeeTask(TenantOwnedModel):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="tasks")
    when = models.CharField(max_length=7, choices=When.choices)
    name = models.CharField(max_length=120)
    done_at = models.DateTimeField(null=True, blank=True)
    done_by = user_link()

    class Meta:
        ordering = ["when", "id"]
        indexes = [models.Index(fields=["academy", "done_at"])]

    def __str__(self):
        return self.name


class JobChange(TenantOwnedModel):
    """A new department, job, manager or kind of employment, and a confirmation."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="changes")
    day = models.DateField()
    what = models.CharField(max_length=40)
    old = models.CharField(max_length=160, blank=True)
    new = models.CharField(max_length=160, blank=True)
    by_user = user_link()

    class Meta:
        ordering = ["-day", "-id"]

    def __str__(self):
        return f"{self.what}: {self.old} to {self.new}"


class LetterTemplate(TenantOwnedModel):
    """Words such as {name} are filled in from the employee's record. See `hr.letters`."""

    name = models.CharField(max_length=80)
    body = models.TextField()

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="letter_template_per_academy")
        ]

    def __str__(self):
        return self.name


class Letter(TenantOwnedModel):
    """A letter given to someone. It stays as it was written."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="letters")
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=80)
    body = models.TextField()
    day = models.DateField()
    by_user = user_link()

    class Meta:
        ordering = ["-day", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "number"], name="letter_number_per_academy")
        ]

    def __str__(self):
        return f"{self.title} {self.number}"
