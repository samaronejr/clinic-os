"""Display-boundary labels for Clinical Inbox items."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django import template

from apps.workflows.inbox import kind_label, owner_label

if TYPE_CHECKING:
    from apps.workflows.inbox import InboxItem, InboxObservation

register = template.Library()

KIND_GLYPHS = {
    "urgent": "alert",
    "result": "flask",
    "draft": "document",
    "task": "check",
    "question": "messages",
}


@register.filter
def inbox_owner(item: InboxItem) -> str:
    """Name the item's owner; a role-owned task names the role."""
    if item.owner == "role" and item.owner_label:
        return item.owner_label
    return owner_label(item.owner)


@register.filter
def inbox_kind(kind: str) -> str:
    """Name a registered feed kind."""
    return kind_label(kind)


@register.filter
def inbox_glyph(kind: str) -> str:
    """Name the icon that stands beside a feed kind's label."""
    return KIND_GLYPHS.get(kind, "inbox")


@register.filter
def values_to_read(item: InboxItem) -> tuple[InboxObservation, ...]:
    """Return the values whose source flag is not an explicit "normal"."""
    return tuple(row for row in item.preview if row.flag != "normal")


@register.filter
def source_flags(item: InboxItem) -> tuple[str, ...]:
    """Name each flag of the source once; "normal" and no flag make no claim.

    A critical result already says so itself.
    """
    said = {"", "normal"} | ({"critical"} if item.critical else set())
    return tuple(
        flag
        for flag in dict.fromkeys(row.flag for row in item.preview)
        if flag not in said
    )


@register.filter
def count_of(counts: dict[str, int], kind: str) -> int:
    """Read one feed's count from the page summary."""
    return counts.get(kind, 0)
