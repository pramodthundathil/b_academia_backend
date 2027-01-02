"""The permission catalog (docs/04 section 6). Edit here; it syncs on every migrate."""

_ACTIONS = {
    "academy": "academy.view academy.update academy.branding_manage academy.billing_view "
    "academy.billing_manage",
    "role": "role.view role.create role.update role.delete role.assign",
    "user": "staff.view staff.create staff.update staff.suspend trainer.view trainer.create "
    "trainer.update trainer.suspend student.view student.create student.update student.suspend "
    "student.import",
    "course": "course.view course.create course.update course.delete course.publish "
    "course.assign_trainer material.upload material.delete subject.create subject.update "
    "subject.delete lesson.create lesson.update lesson.delete topic.create topic.update "
    "topic.delete",
    "progress": "progress.view_students progress.override",
    "live": "live.view live.schedule live.update live.cancel live.host live.attendance_view",
    "assignment": "assignment.view assignment.create assignment.update assignment.grade",
    "exam": "exam.view exam.create exam.update exam.publish exam.results_view "
    "exam.results_publish exam.grade exam_request.decide question.manage",
    "result": "scorecard.view scorecard.generate certificate.view certificate.issue "
    "certificate.revoke certificate_template.manage",
    "billing": "plan.view plan.manage enrollment.view enrollment.create enrollment.extend "
    "enrollment.revoke payment.view payment.refund coupon.manage",
    "notification": "notification.send notification.template_manage",
    "crm": "lead.view lead.view_all lead.create lead.update lead.assign lead.delete crm.manage",
    "report": "report.view report.export",
    "hr": "employee.view_private employee.manage_private salary.view salary.manage payroll.view "
    "payroll.run payroll.pay staff_leave.view staff_leave.decide staff_attendance.manage "
    "expense.view expense.decide hr.manage approval.override hr_request.view "
    "loan.view loan.manage letter.manage recruitment.manage performance.manage training.manage "
    "asset.manage hr_notice.manage feedback.view",
    "accounts": "books.view books.manage books.close books.export books.audit voucher.create "
    "voucher.approve payout.view payout.approve payout.pay bill.manage invoice.manage "
    "receipt.manage gst.manage bank.match",
}

CATALOG: dict[str, str] = {
    codename: module for module, names in _ACTIONS.items() for codename in names.split()
}


def _matching(*patterns: str) -> set[str]:
    out = set()
    for p in patterns:
        out |= {c for c in CATALOG if c == p or (p.endswith(".*") and c.startswith(p[:-1]))}
    return out


# (role name, base type, permissions)
DEFAULT_ROLES = [
    ("Academy Admin", "academy_admin", set(CATALOG)),
    (
        "Staff",
        "staff",
        _matching(
            "student.*",
            "enrollment.view",
            "enrollment.create",
            "enrollment.extend",
            "payment.view",
            "course.view",
            "progress.view_students",
            "report.view",
            "notification.send",
            "lead.view",
            "lead.view_all",
            "lead.create",
            "lead.update",
            "lead.assign",
        ),
    ),
    (
        "Trainer",
        "trainer",
        _matching(
            "course.view",
            "material.upload",
            "subject.*",
            "lesson.*",
            "topic.*",
            "progress.*",
            "live.*",
            "assignment.*",
            "exam.view",
            "exam.create",
            "exam.update",
            "exam.grade",
            "exam_request.decide",
            "exam.results_view",
            "question.manage",
            "scorecard.view",
            "certificate.view",
            "student.view",
        ),
    ),
    ("Student", "student", set()),
]
