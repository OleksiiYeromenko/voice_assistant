"""After a lookup tool, the local model must see the same prompt prefix (tools included)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from src import main
from src.llm.backends import LlamaCppBackend, LLMChunk, ToolCall
from src.monitor import LatencyRecord
from src.tools.executor import ALL_TOOLS

RAW_CALL = '<|tool_call>call:play_radio{query:<|"|>jazz<|"|>}<tool_call|>'


@pytest.fixture
def llama():
    """Real HTTP server that streams ``server.pieces`` and records request bodies."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.requests.append(json.loads(body))
            self.send_response(200)
            self.end_headers()
            try:
                for piece in self.server.pieces:
                    event = {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
            except ConnectionError:
                pass  # the client hangs up once it sees a raw tool call

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.pieces = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _reply(server, **kwargs):
    backend = LlamaCppBackend(base_url=f"http://127.0.0.1:{server.server_port}")
    messages = [{"role": "user", "content": "hi"}]
    return "".join(c.text for c in backend.stream(messages, tools=ALL_TOOLS, **kwargs))


def test_tool_choice_none_still_sends_tools(llama):
    llama.pieces = ["Hello."]
    assert _reply(llama, tool_choice="none") == "Hello."
    assert llama.requests[0]["tools"] == ALL_TOOLS
    assert llama.requests[0]["tool_choice"] == "none"


def test_tool_choice_is_not_sent_by_default(llama):
    _reply(llama)
    assert "tool_choice" not in llama.requests[0]


@pytest.mark.parametrize("size", [1, 5, 1000])
def test_raw_tool_call_text_is_never_returned(llama, size):
    text = "Here is the news." + RAW_CALL
    llama.pieces = [text[i : i + size] for i in range(0, len(text), size)]
    assert _reply(llama, tool_choice="none") == "Here is the news."


def test_text_that_only_resembles_the_marker_is_kept(llama):
    llama.pieces = ["a <", "b and 1 <"]
    assert _reply(llama, tool_choice="none") == "a <b and 1 <"


class _TTS:
    def stream_speak(self, tokens, latency=None, pre_proc=None):
        yield from tokens


def _scripted(base, replies):
    """A ``base`` backend that plays back one reply per call and records the arguments."""

    class Scripted(base):
        name = "test"

        def __init__(self):
            self.calls = []

        def stream(self, messages, tools=None, system=None, **kwargs):
            reply = replies[len(self.calls)]
            self.calls.append({"tools": tools, **kwargs})
            yield reply if isinstance(reply, LLMChunk) else LLMChunk(text=reply)

    return Scripted()


def _run(monkeypatch, backend):
    monkeypatch.setattr(main, "execute_tool", lambda *a, **k: "12:00")
    return main.run_llm_with_tools(
        backend, [{"role": "user", "content": "time?"}], ALL_TOOLS, "s", _TTS(), LatencyRecord()
    )[0]


CALL = LLMChunk(tool_calls=[ToolCall("get_time", {})])


def test_local_second_step_keeps_tools_but_forbids_calls(monkeypatch):
    backend = _scripted(LlamaCppBackend, [CALL, "Noon."])
    assert _run(monkeypatch, backend) == "Noon."
    assert backend.calls == [{"tools": ALL_TOOLS}, {"tools": ALL_TOOLS, "tool_choice": "none"}]


def test_other_backends_second_step_is_unchanged(monkeypatch):
    backend = _scripted(object, [CALL, "Noon."])
    assert _run(monkeypatch, backend) == "Noon."
    assert backend.calls == [{"tools": ALL_TOOLS}, {"tools": None}]


def test_user_hears_something_when_every_reply_is_empty(monkeypatch):
    backend = _scripted(LlamaCppBackend, [CALL, "", ""])
    assert _run(monkeypatch, backend) == main.INCOMPLETE_REPLY
    assert backend.calls[2] == {"tools": ALL_TOOLS, "tool_choice": "none"}
