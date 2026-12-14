"""Ready-made certificate layouts.

Places and sizes are in millimetres from the top left of an A4 page; letter sizes are in points.
The app fills in {student}, {course}, {date}, {number} and {academy}.
"""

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


def starters(color: str) -> list[dict]:
    return [
        {"name": "Classic", "layout": standard(color)},
        {"name": "Modern", "layout": _modern(color)},
        {"name": "Portrait", "layout": _portrait(color)},
    ]
