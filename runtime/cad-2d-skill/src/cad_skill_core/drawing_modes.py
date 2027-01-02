"""Drawing-mode choices shared with commands that must load without CAD libraries."""

PRESENTATIONS = ("彩平图", "景观效果图", "汇报展板")


def validate_presentation(value: str | None) -> str | None:
    if value is not None and value not in PRESENTATIONS:
        raise ValueError("彩色表现仅限用户明确要求彩平图、景观效果图或汇报展板")
    return value
