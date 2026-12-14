from django import template
from django.utils.html import format_html

from adminpanel.icons import ICONS

register = template.Library()

TONES = {
    "income": "ok", "expense": "warn",
    "active": "ok", "paid": "ok", "trial": "brand", "invited": "brand", "pending": "warn",
    "past_due": "warn", "suspended": "bad", "expired": "bad", "cancelled": "neutral",
    "void": "neutral",
}  # fmt: skip


@register.inclusion_tag("adminpanel/components/badge.html")
def badge(value, label=None):
    text = label or str(value).replace("_", " ").capitalize()
    return {"tone": TONES.get(str(value), "neutral"), "label": text}


@register.inclusion_tag("adminpanel/components/sort_header.html", takes_context=True)
def sort_header(context, key, label):
    current = context.get("sort", "")
    direction = "asc" if current == key else "desc" if current == f"-{key}" else ""
    query = context.get("sort_query", "")
    target = f"-{key}" if current == key else key
    return {
        "label": label,
        "direction": direction,
        "url": f"?{query + '&' if query else ''}sort={target}",
    }


# Heading, then the pages under it: section, label, icon.
NAV = [
    ("", [("dashboard", "Dashboard", "home"), ("academies", "Academies", "building")]),
    (
        "Billing",
        [
            ("plans", "Plans", "layers"),
            ("subscriptions", "Subscriptions", "calendar"),
            ("invoices", "Invoices", "bill"),
            ("discounts", "Discounts", "tag"),
            ("billing_settings", "Billing settings", "settings"),
        ],
    ),
    (
        "Accounting",
        [
            ("accounting", "Overview", "chart"),
            ("entries", "Income and expenses", "wallet"),
            ("gst", "GST report", "percent"),
        ],
    ),
    (
        "Platform",
        [
            ("users", "Users", "users"),
            ("announcements", "Announcements", "horn"),
            ("audit", "Audit log", "clock"),
            ("system", "System", "server"),
        ],
    ),
]
QUICK = ["dashboard", "academies", "invoices", "entries"]


@register.inclusion_tag("adminpanel/components/nav.html")
def panel_nav(section):
    return {"groups": NAV, "section": section}


@register.inclusion_tag("adminpanel/components/bottom_bar.html")
def bottom_bar(section):
    """The four pages used most, for the bottom of a phone."""
    pages = {page[0]: page for _, group in NAV for page in group}
    short = {"entries": "Money"}
    items = [(s, short.get(s, pages[s][1]), pages[s][2]) for s in QUICK]
    return {"items": items, "section": section}


@register.simple_tag
def icon(name, size="size-5"):
    return format_html(
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
        'class="shrink-0 {}"><path d="{}"/></svg>',
        size,
        ICONS[name],
    )


@register.simple_tag
def avatar(name, size="size-9"):
    """A person's or an academy's initials, always in the same colour."""
    words = str(name or "B").split() or ["B"]
    initials = (words[0][0] + (words[-1][0] if len(words) > 1 else "")).upper()
    tone = sum(map(ord, str(name))) % 5
    return format_html(
        '<span aria-hidden="true" class="avatar avatar-{} {}">{}</span>', tone, size, initials
    )


@register.filter
def action_name(value):
    """academy.suspended -> Academy suspended"""
    return str(value).replace(".", " ").replace("_", " ").capitalize()


@register.filter
def money(value):
    return f"{value:,.2f}"
