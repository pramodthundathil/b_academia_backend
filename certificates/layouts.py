"""Ready-made layouts for certificates and score cards.

Places and sizes are in millimetres from the top left of an A4 page; letter sizes are in points.
The app fills in {student}, {course}, {date}, {number} and {academy}. A score card also has
{marks}, {out_of}, {percentage}, {grade} and {progress}, and a table of marks.
"""

TABLE_COLUMNS = ["subject", "marks", "out_of", "percent", "grade", "result"]
PAGES = {"landscape": (297, 210), "portrait": (210, 297)}
INK, GREY = "#17142b", "#5e5a72"


def _text(text, x, y, w, h, size, *, font="inter", bold=False, align="center", color=INK):
    return {
        "type": "text", "x": x, "y": y, "w": w, "h": h, "text": text, "size": size,
        "font": font, "bold": bold, "italic": False, "case": "none", "align": align, "color": color,
    }  # fmt: skip


def _line(x, y, w, h, color=GREY):
    return {"type": "shape", "x": x, "y": y, "w": w, "h": h, "color": color}


def _foot(left, right, y, w, font="inter"):
    """The date on one side and the academy on the other, each above a line."""
    out = []
    for x, value, label in ((left, "{date}", "Date of issue"), (right, "{academy}", "Issued by")):
        out += [
            _text(value, x, y, w, 8, 15, font=font, bold=True),
            _line(x, y + 10, w, 0.4),
            _text(label, x, y + 12, w, 7, 12, font=font, color=GREY),
        ]
    return out


def standard(color: str) -> dict:
    """Used until an academy makes its own design."""
    return {
        "page": "landscape",
        "background": "#ffffff",
        "border": "double",
        "border_color": color,
        "items": [
            _text("{academy}", 40, 32, 217, 14, 25, font="poppins"),
            _text("Certificate", 40, 51, 217, 24, 50, font="poppins", color=color),
            _text("This certificate is given to", 40, 80, 217, 9, 17, color=GREY),
            _text("{student}", 40, 91, 217, 20, 40, font="poppins"),
            _line(107, 112, 83, 0.6, color),
            _text("for the course", 40, 118, 217, 9, 17, color=GREY),
            _text("{course}", 40, 129, 217, 16, 29, font="poppins"),
            *_foot(35, 191, 160, 71),
            _text("Certificate number: {number}", 40, 186, 217, 7, 11, color=GREY),
        ],
    }


def _modern(color: str) -> dict:
    def left(text, y, h, size, **kwargs):
        return _text(text, 45, y, 225, h, size, align="left", **kwargs)

    return {
        "page": "landscape",
        "background": "#ffffff",
        "border": "none",
        "border_color": color,
        "items": [
            _line(0, 0, 24, 210, color),
            left("{academy}", 28, 11, 20, font="poppins"),
            left("Certificate of completion", 48, 20, 42, font="poppins", color=color),
            left("This is to certify that", 78, 8, 15, color=GREY),
            left("{student}", 88, 20, 38, font="poppins", bold=True),
            left("has successfully completed", 112, 8, 15, color=GREY),
            left("{course}", 122, 14, 25, font="poppins"),
            *_foot(45, 199, 160, 71),
            left("Certificate number: {number}", 188, 7, 11, color=GREY),
        ],
    }


def _portrait(color: str) -> dict:
    def line(text, y, h, size, **kwargs):
        return _text(text, 25, y, 160, h, size, font="serif", **kwargs)

    return {
        "page": "portrait",
        "background": "#fffdf7",
        "border": "single",
        "border_color": color,
        "items": [
            line("{academy}", 42, 14, 25, bold=True),
            line("Certificate", 72, 24, 50, color=color),
            line("This is to certify that", 108, 9, 17, color=GREY),
            line("{student}", 122, 20, 38, bold=True),
            _line(65, 144, 80, 0.6, color),
            line("has successfully completed the course", 152, 9, 17, color=GREY),
            line("{course}", 165, 24, 27),
            *_foot(25, 125, 232, 60, "serif"),
            line("Certificate number: {number}", 268, 7, 11, color=GREY),
        ],
    }


def _table(x, y, w, h, color, *, size=11, font="inter"):
    return {
        "type": "table", "x": x, "y": y, "w": w, "h": h, "size": size, "font": font,
        "color": INK, "head_color": color, "columns": list(TABLE_COLUMNS),
    }  # fmt: skip


def scorecard(color: str) -> dict:
    """Used until an academy makes its own design."""

    def pair(label, value, x, y, w):
        return [
            _text(label, x, y, w, 5, 10, align="left", color=GREY),
            _text(value, x, y + 5, w, 8, 14, align="left", bold=True),
        ]

    return {
        "page": "portrait",
        "background": "#ffffff",
        "border": "single",
        "border_color": color,
        "items": [
            _text("{academy}", 20, 18, 170, 11, 20, font="poppins"),
            _text("Score card", 20, 30, 170, 13, 26, font="poppins", color=color),
            *pair("Student", "{student}", 20, 50, 82),
            *pair("Course", "{course}", 108, 50, 82),
            *pair("Date of issue", "{date}", 20, 66, 82),
            *pair("Number", "{number}", 108, 66, 82),
            _table(20, 84, 170, 142, color),
            _line(20, 232, 170, 0.4),
            *pair("Total marks", "{marks} of {out_of}", 20, 236, 54),
            *pair("Percentage", "{percentage}", 78, 236, 54),
            *pair("Grade", "{grade}", 136, 236, 54),
            _text("Issued by {academy}", 20, 266, 170, 7, 11, color=GREY),
        ],
    }


def _scorecard_wide(color: str) -> dict:
    return {
        "page": "landscape",
        "background": "#ffffff",
        "border": "none",
        "border_color": color,
        "items": [
            _line(0, 0, 297, 6, color),
            _text("{academy}", 18, 14, 170, 11, 20, font="poppins", align="left"),
            _text("Score card", 18, 26, 170, 12, 22, font="poppins", align="left", color=color),
            _text("{number}\n{date}", 199, 15, 80, 14, 11, align="right", color=GREY),
            _text("{student}", 18, 43, 130, 9, 16, bold=True, align="left"),
            _text("{course}", 149, 43, 130, 9, 16, align="right"),
            _table(18, 56, 261, 116, color),
            _line(18, 177, 261, 0.4),
            _text(
                "Total {marks} of {out_of}   |   {percentage}   |   Grade {grade}",
                18, 181, 261, 9, 16, bold=True,
            ),
        ],
    }  # fmt: skip


def default(kind: str, color: str) -> dict:
    return scorecard(color) if kind == "scorecard" else standard(color)


def starters(color: str, kind: str = "certificate") -> list[dict]:
    if kind == "scorecard":
        return [
            {"name": "Classic", "layout": scorecard(color)},
            {"name": "Wide", "layout": _scorecard_wide(color)},
        ]
    return [
        {"name": "Classic", "layout": standard(color)},
        {"name": "Modern", "layout": _modern(color)},
        {"name": "Portrait", "layout": _portrait(color)},
    ]
