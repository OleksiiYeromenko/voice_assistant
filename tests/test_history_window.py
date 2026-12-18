"""History sent to the model must start at a user message, never inside a tool exchange."""

from src import state_machine
from src.llm.backends import ClaudeBackend


def _user(text):
    return {"role": "user", "content": text}


def _assistant(text):
    return {"role": "assistant", "content": text}


def _tool_turn():
    """user, call, result, call, result, answer (recall then play_radio)."""
    out = [_user("play my favorite")]
    for name in ("recall", "play_radio"):
        call = {"function": {"name": name, "arguments": {}}}
        out.append({"role": "assistant", "content": "", "tool_calls": [call]})
        out.append({"role": "tool", "tool_name": name, "content": "ok"})
    return [*out, _assistant("Playing.")]


def test_cut_inside_tool_exchange_keeps_the_whole_turn():
    turn = _tool_turn()
    history = [_user("hi"), _assistant("hello"), *turn, _user("louder")]
    # A plain [-6:] would start at the first tool call, without the user's request.
    assert state_machine.recent_history(history) == [*turn, _user("louder")]


def test_claude_never_gets_a_tool_result_without_its_call():
    history = [*_tool_turn(), _user("thanks"), _assistant("Welcome."), _user("louder")]
    for end in (i + 1 for i, m in enumerate(history) if m["role"] == "user"):
        sent = ClaudeBackend._normalize_messages(state_machine.recent_history(history[:end]))
        assert sent[0]["role"] == "user"
        called = set()
        for msg in sent:
            for block in msg["content"] if isinstance(msg["content"], list) else []:
                if block["type"] == "tool_use":
                    called.add(block["id"])
                elif block["type"] == "tool_result":
                    assert block["tool_use_id"] in called


def test_old_turns_are_dropped():
    history = []
    for i in range(10):
        history += [_user(f"q{i}"), _assistant(f"a{i}")]
    history.append(_user("last"))
    assert state_machine.recent_history(history) == history[-7:]


def test_short_history_is_unchanged():
    history = [_user("hi")]
    assert state_machine.recent_history(history) == history
