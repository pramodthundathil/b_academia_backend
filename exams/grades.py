"""Percentages and grades, the same wherever marks are shown."""

GRADES = [(90, "A+"), (80, "A"), (70, "B"), (60, "C"), (50, "D")]


def grade_of(percent: float, passed: bool | None = None) -> str:
    """An exam has its own pass mark: below it is always F, and a pass is never F."""
    if passed is False:
        return "F"
    lowest = "D" if passed else "F"
    return next((grade for least, grade in GRADES if percent >= least), lowest)


def result(marks, out_of, passed: bool | None = None) -> dict | None:
    """None when there is nothing marked yet."""
    if marks is None or not out_of:
        return None
    exact = float(marks) * 100 / float(out_of)
    return {
        "marks": float(marks),
        "out_of": float(out_of),
        "percent": round(exact, 2),
        "grade": grade_of(exact, passed),
    }


def total(results) -> dict | None:
    marked = [r for r in results if r]
    return result(sum(r["marks"] for r in marked), sum(r["out_of"] for r in marked))
