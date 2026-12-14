"""Formatted text from the CKEditor fields. Only cleaned HTML is ever stored (docs/11 section 6)."""

import nh3

MAX_LENGTH = 200_000
TAGS = set(
    "p br h2 h3 h4 strong b em i u s a ul ol li blockquote pre code hr figure figcaption "
    "table thead tbody tr th td".split()
)
_ALIGN = {"style"}
ATTRIBUTES = {
    "a": {"href"},
    "td": {"colspan", "rowspan", *_ALIGN},
    "th": {"colspan", "rowspan", *_ALIGN},
    "ol": {"start"},
    **{tag: _ALIGN for tag in ("p", "h2", "h3", "h4", "li")},
}


def clean(html: str) -> str:
    """Remove anything that could run, load or imitate part of the app."""
    out = nh3.clean(
        html,
        tags=TAGS,
        attributes=ATTRIBUTES,
        allowed_classes={"figure": {"table"}},
        filter_style_properties={"text-align"},
        url_schemes={"http", "https", "mailto", "tel"},
        set_tag_attribute_values={"a": {"target": "_blank"}},
        link_rel="noopener noreferrer",
    )
    return out if has_text(out) else ""


def has_text(html: str) -> bool:
    words = nh3.clean(html, tags=set()).replace("&nbsp;", " ").replace("\xa0", " ")
    return bool(words.strip())
