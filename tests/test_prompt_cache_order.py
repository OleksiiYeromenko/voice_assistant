"""The system prompt must stay byte-identical while the app runs.

llama.cpp reuses its KV cache only for an identical prefix, and the chat template puts the tool
schemas after the system text, so any change there costs a full prefill (~80 s on the Pi).
"""

import pytest

from src import state_machine
from src.memory import MarkdownMemoryStore
from src.state_machine import AssistantFSM
from src.tools import player


@pytest.fixture
def memory(tmp_path):
    (tmp_path / "PERSONA.md").write_text("You are Poondyk.")
    (tmp_path / "USER.md").write_text(
        "# Preferences\nuser_name: Alex\ntime_format: 24h\n\n# Facts\n- Has a cat\n"
    )
    return MarkdownMemoryStore(memory_dir=tmp_path, db_path=tmp_path / "memory.db")


@pytest.fixture
def machine(memory):
    sm = AssistantFSM.__new__(AssistantFSM)
    sm.memory = memory
    return sm


class _Backend:
    name = "local/test"


def _play(monkeypatch, station):
    monkeypatch.setattr(
        player, "get_radio_status", lambda: {"station": station, "active": station is not None}
    )


def test_system_prompt_contains_user_data_known_at_startup(memory):
    prompt = memory.build_system_prompt()
    assert "User's name: Alex" in prompt
    assert "24-hour" in prompt
    assert "- Has a cat" in prompt


@pytest.mark.parametrize(
    "text", ["I like tea", "always be brief", "my name is Sam", "use 12 hour time"]
)
def test_remember_does_not_change_system_prompt(memory, text):
    before = memory.build_system_prompt("m")
    memory.remember(text)
    assert memory.build_system_prompt("m") == before


def test_no_memory_update_when_nothing_changed(memory):
    assert memory.build_memory_update() == ""


def test_memory_update_contains_only_new_fact(memory):
    memory.remember("I like tea")
    update = memory.build_memory_update()
    assert "I like tea" in update
    assert "Has a cat" not in update


def test_memory_update_contains_changed_preference(memory):
    memory.remember("use 12 hour time")
    update = memory.build_memory_update()
    assert "12-hour" in update
    assert "Alex" not in update


def test_memory_update_contains_changed_name(memory):
    memory.remember("my name is Sam")
    assert "User's name: Sam" in memory.build_memory_update()


def test_radio_does_not_change_system_prompt(machine, monkeypatch):
    _play(monkeypatch, None)
    before = machine._build_system_prompt(_Backend(), "local")
    _play(monkeypatch, "BayRadio Spain")
    assert machine._build_system_prompt(_Backend(), "local") == before


def test_turn_context_has_playing_station(machine, monkeypatch):
    _play(monkeypatch, "BayRadio Spain")
    context = machine._build_turn_context()
    assert "<radio_status>\nCurrently playing: BayRadio Spain\n</radio_status>" in context


def test_turn_context_has_new_memory(machine, monkeypatch):
    _play(monkeypatch, None)
    machine.memory.remember("I like tea")
    assert "I like tea" in machine._build_turn_context()


def test_turn_context_empty_by_default(machine, monkeypatch):
    _play(monkeypatch, None)
    assert machine._build_turn_context() == ""


def test_context_goes_only_into_newest_message_and_not_into_history():
    history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": "what is playing?"},
    ]
    sent = state_machine.with_turn_context(history, "<radio_status>X</radio_status>")
    assert sent[:2] == history[:2]
    assert sent[2] == {
        "role": "user",
        "content": "<radio_status>X</radio_status>\n\nwhat is playing?",
    }
    assert history[2]["content"] == "what is playing?"


def test_messages_unchanged_without_context():
    history = [{"role": "user", "content": "hello"}]
    assert state_machine.with_turn_context(history, "") == history
