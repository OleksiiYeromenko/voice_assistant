"""The shopping list tools: what the assistant says for each outcome."""

import pytest

from src.main import ACTION_TOOLS, TurnProgress
from src.tools import shopping_list
from src.tools.executor import execute_tool
from src.tools.family_lists import ListsError


class FakeLists:
    def __init__(self, items=(), outcome="added", error=None):
        self.items, self.outcome, self.error, self.calls = list(items), outcome, error, []

    def open_items(self, list_name):
        self.calls.append(list_name)
        if self.error:
            raise self.error
        return self.items

    def add(self, list_name, item):
        self.calls.append((list_name, item))
        if self.error:
            raise self.error
        return self.outcome


@pytest.fixture
def use(monkeypatch):
    def install(**kwargs):
        fake = FakeLists(**kwargs)
        monkeypatch.setattr(shopping_list, "_lists", lambda: fake)
        return fake

    return install


def test_reads_the_list(use):
    fake = use(items=["milk", "eggs"])
    assert execute_tool("get_shopping_list", {}) == "Shopping list: milk, eggs."
    assert fake.calls == ["Groceries"]


def test_asks_for_a_translation_only_when_it_is_needed(use):
    use(items=["milk", "Хліб"])
    assert "Translate" in execute_tool("get_shopping_list", {})


def test_empty_list(use):
    use()
    assert execute_tool("get_shopping_list", {}) == "The shopping list is empty."


@pytest.mark.parametrize(
    ("outcome", "spoken"),
    [
        ("added", "Added 'milk' to the shopping list."),
        ("unchecked", "Added 'milk' to the shopping list."),
        ("already open", "'milk' is already on the shopping list."),
    ],
)
def test_add(use, monkeypatch, outcome, spoken):
    monkeypatch.setenv("FAMILY_LISTS_LIST", "Tools")
    fake = use(outcome=outcome)
    assert execute_tool("add_to_shopping_list", {"item": "milk"}) == spoken
    assert fake.calls == [("Tools", "milk")]
    assert "add_to_shopping_list" in ACTION_TOOLS  # The result is spoken as it is.


def test_a_failure_is_never_reported_as_done(use):
    use(error=ListsError("There is no connection to the lists."))
    result = execute_tool("add_to_shopping_list", {"item": "milk"})
    assert result.startswith("ERROR") and "NOT saved" in result
    progress = TurnProgress(actions=[("add_to_shopping_list", result)])
    assert progress.completed_action_results() == []
    assert execute_tool("get_shopping_list", {}).startswith("ERROR")


def test_without_settings(monkeypatch):
    for name in shopping_list._SETTINGS:
        monkeypatch.delenv(name, raising=False)
    shopping_list._lists.cache_clear()
    assert "not configured" in execute_tool("get_shopping_list", {})
    assert "not configured" in execute_tool("add_to_shopping_list", {"item": "milk"})
    shopping_list._lists.cache_clear()
