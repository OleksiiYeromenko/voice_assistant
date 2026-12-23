"""Shopping list — reads and adds items in the family's own app "Family Lists"."""

import logging
import os
from functools import lru_cache

from src.tools.family_lists import FamilyLists

log = logging.getLogger(__name__)

_SETTINGS = (
    "FAMILY_LISTS_PROJECT",
    "FAMILY_LISTS_API_KEY",
    "FAMILY_LISTS_EMAIL",
    "FAMILY_LISTS_PASSWORD",
)
_NOT_SET_UP = (
    "ERROR: Family Lists is not configured."
    " Tell the user the shopping list is unavailable until it is set up."
)


@lru_cache(maxsize=1)
def _lists() -> FamilyLists | None:
    """The connection. It stays open, so only the first request has to sign in."""
    values = [os.getenv(name, "") for name in _SETTINGS]
    return FamilyLists(*values) if all(values) else None


def _list_name() -> str:
    return os.getenv("FAMILY_LISTS_LIST", "Groceries")


def get_shopping_list() -> str:
    """Return all open items of the shopping list."""
    lists = _lists()
    if not lists:
        return _NOT_SET_UP
    try:
        items = lists.open_items(_list_name())
    except Exception as e:
        log.error(f"Shopping list fetch failed: {e}")
        return (
            f"ERROR: Could not fetch shopping list: {e}"
            " Tell the user the fetch failed; do not invent items."
        )
    log.info(f"Fetched {len(items)} items from the shopping list")
    if not items:
        return "The shopping list is empty."
    result = "Shopping list: " + ", ".join(items) + "."
    # The family writes in several languages, but the voice speaks only English.
    if not result.isascii():
        result += " Translate item names that are not English before you say them."
    return result


def add_to_shopping_list(item: str) -> str:
    """Add an item to the shopping list. An item that is already there is not added twice."""
    lists = _lists()
    if not lists:
        return _NOT_SET_UP
    try:
        outcome = lists.add(_list_name(), item)
    except Exception as e:
        log.error(f"Shopping list add failed: {e}")
        return (
            f"ERROR: Could not add '{item}' to shopping list: {e}"
            " Tell the user the item was NOT saved."
        )
    log.info(f"Shopping list: {item} ({outcome})")
    if outcome == "already open":
        return f"'{item}' is already on the shopping list."
    return f"Added '{item}' to the shopping list."
