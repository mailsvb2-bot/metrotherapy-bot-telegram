from __future__ import annotations

_TELEGRAM_REPORT_PAGE_UNITS = 3900  # Leave room for the admin breadcrumb.


def telegram_report_pages(text: str) -> list[str]:
    """Split plain reports without dropping text or breaking a Unicode code point."""
    start = end = units = 0
    pages = []
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > _TELEGRAM_REPORT_PAGE_UNITS:
            pages.append(text[start:end])
            start, units = end, 0
        units += width
        end += 1
    if end > start:
        pages.append(text[start:end])
    return pages
