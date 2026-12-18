"""Finite State Machine for voice assistant orchestration.

Replaces the procedural loop in main.py with explicit states and transitions.
Each state manages its own resource lifecycle (mic ownership, threads, etc.).

States:
    IDLE           — waiting for wake word / keypress / text input
    SESSION_CHECK  — check inactivity timeout, rotate session if expired
    LISTENING      — STT: record + transcribe (mic owned by STT)
    THINKING       — route + LLM + tool loop + streaming TTS
    SHUTDOWN       — close session, exit
"""

import logging
import sys
import time
from enum import Enum, auto

log = logging.getLogger(__name__)


class State(Enum):
    IDLE = auto()
    SESSION_CHECK = auto()
    LISTENING = auto()
    THINKING = auto()
    SHUTDOWN = auto()


class InputMode(Enum):
    WAKE_WORD = auto()
    KEYBOARD = auto()
    TEXT = auto()


def recent_history(conversation: list[dict], min_messages: int = 6) -> list[dict]:
    """Last ``min_messages`` messages, extended back to the start of the turn they cut into.

    Starting mid-turn can leave a tool result without the call that made it, which the
    Claude API rejects, or an answer without its question.
    """
    start = max(0, len(conversation) - min_messages)
    while start > 0 and conversation[start]["role"] != "user":
        start -= 1
    return conversation[start:]


def with_turn_context(messages: list[dict], context: str) -> list[dict]:
    """Return ``messages`` with ``context`` put before the text of the newest user message.

    Changing data goes last so everything before it stays cached. The newest message is
    copied, so the context is sent once and never stored in conversation history.
    """
    if not context:
        return list(messages)
    last = messages[-1]
    return [*messages[:-1], {**last, "content": f"{context}\n\n{last['content']}"}]


class AssistantFSM:
    """Finite state machine orchestrating the voice assistant pipeline.

    Each ``_state_*()`` method returns ``(next_state, ctx)`` where *ctx* is a
    dict carrying data between states (e.g. transcribed text, latency record).
    """

    def __init__(self, cfg, stt, tts, backends, router, memory, wake_detector=None, health=None):
        self.cfg = cfg
        self.stt = stt
        self.tts = tts
        self.backends = backends
        self.router = router
        self.memory = memory
        self.wake_detector = wake_detector
        self._health = health

        self.conversation: list[dict] = []
        self.last_interaction_time: float | None = None
        self.session_id: int = memory.open_session()

        # Determine input mode
        if "--text" in sys.argv:
            self.input_mode = InputMode.TEXT
        elif "--no-wake" in sys.argv or wake_detector is None:
            self.input_mode = InputMode.KEYBOARD
        else:
            self.input_mode = InputMode.WAKE_WORD

        # For wake word mode, store the listen() generator
        self._wake_gen = None
        if self.input_mode == InputMode.WAKE_WORD:
            self._wake_gen = self.wake_detector.listen()

        # UI event bus — injected by run_ui() before starting FSMWorker.
        # All emit calls are gated by ``if self.ui_bus`` so console-only
        # mode is fully unaffected.
        self.ui_bus = None
        self._turn_count: int = 0

        # State handler dispatch table
        self._handlers = {
            State.IDLE: self._state_idle,
            State.SESSION_CHECK: self._state_session_check,
            State.LISTENING: self._state_listening,
            State.THINKING: self._state_thinking,
            State.SHUTDOWN: self._state_shutdown,
        }

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------
    def run(self):
        """Dispatch to state handlers until SHUTDOWN."""
        state = State.IDLE
        ctx: dict = {}

        log.info(f"FSM started (input_mode={self.input_mode.name})")

        from src.runtime_state import assistant_idle
        from src.tools.player import release

        try:
            while state != State.SHUTDOWN:
                handler = self._handlers[state]
                prev = state
                state, ctx = handler(ctx)
                if state == State.IDLE:
                    assistant_idle.set()
                else:
                    assistant_idle.clear()
                if state == State.IDLE and prev != State.IDLE:
                    # Wake-word trigger pauses the radio; whichever way the turn ended
                    # (no speech, switch command, normal reply) let go of the audio device;
                    # the radio restarts once nothing else (e.g. an alert) holds it either.
                    release("interaction")
                if state != prev:
                    log.info(f"State: {prev.name} → {state.name}")
                    if self.ui_bus is not None:
                        self.ui_bus.state_changed.emit(state.name)
        finally:
            assistant_idle.set()  # never leave a waiting local summary blocked on shutdown
            release("interaction")  # an exception mid-turn must not leave the radio paused
            self.memory.close_session(self.session_id)
            log.info("Session closed on shutdown.")

    # ------------------------------------------------------------------
    # State: IDLE
    # ------------------------------------------------------------------
    def _state_idle(self, ctx: dict) -> tuple[State, dict]:
        """Wait for user trigger based on input mode."""
        if self.input_mode == InputMode.TEXT:
            try:
                text = input("\n[Type message] ").strip()
                if not text:
                    return State.IDLE, {}
                return State.SESSION_CHECK, {"text": text}
            except (EOFError, KeyboardInterrupt):
                print("\nGoodbye!")
                return State.SHUTDOWN, {}

        elif self.input_mode == InputMode.KEYBOARD:
            try:
                input("\n[Press Enter to speak] ")
                return State.SESSION_CHECK, {}
            except (EOFError, KeyboardInterrupt):
                print("\nGoodbye!")
                return State.SHUTDOWN, {}

        else:  # WAKE_WORD
            try:
                from src.main import _maybe_end_session

                while True:
                    val = next(self._wake_gen)
                    if val is None:  # heartbeat — check for session expiry while idle
                        new_sid = _maybe_end_session(
                            self.conversation,
                            self.memory,
                            self.backends,
                            self.cfg,
                            self.last_interaction_time,
                            self.session_id,
                            health=getattr(self, "_health", None),
                        )
                        if new_sid is not None:
                            self.session_id = new_sid
                    else:
                        break  # wake word detected; mic released
                # Take the audio device from any playing stream so STT can hear cleanly;
                # release() fires at the end of _state_thinking after TTS has finished.
                from src.tools.player import hold

                hold("interaction")
                proc = self.tts.play_greeting()
                if proc is not None:
                    proc.wait()  # wait for greeting to finish before recording
                return State.SESSION_CHECK, {}
            except (StopIteration, KeyboardInterrupt):
                return State.SHUTDOWN, {}

    # ------------------------------------------------------------------
    # State: SESSION_CHECK
    # ------------------------------------------------------------------
    def _state_session_check(self, ctx: dict) -> tuple[State, dict]:
        """Check inactivity timeout and rotate session if expired."""
        from src.main import _maybe_end_session

        new_sid = _maybe_end_session(
            self.conversation,
            self.memory,
            self.backends,
            self.cfg,
            self.last_interaction_time,
            self.session_id,
            health=getattr(self, "_health", None),
        )
        if new_sid is not None:
            self.session_id = new_sid

        # --text mode provides text directly; skip LISTENING
        if "text" in ctx:
            if self.ui_bus is not None:
                self.ui_bus.state_changed.emit("LISTENING")  # clears log + user label
                self.ui_bus.user_said.emit(ctx["text"])
            return State.THINKING, ctx
        return State.LISTENING, ctx

    # ------------------------------------------------------------------
    # State: LISTENING
    # ------------------------------------------------------------------
    def _state_listening(self, ctx: dict) -> tuple[State, dict]:
        """Record and transcribe speech via STT."""
        from src.monitor import LatencyRecord, Timer

        latency = ctx.get("latency", LatencyRecord())

        with Timer() as stt_timer:
            text, rec_time, trans_time = self.stt.record_and_transcribe(
                silence_timeout_s=self.cfg["stt"]["silence_timeout_s"],
                initial_silence_timeout_s=self.cfg["stt"].get("initial_silence_timeout_s", 4.0),
            )
        latency.stt_ms = stt_timer.elapsed_ms

        if not text:
            log.info("No speech detected.")
            return State.IDLE, {}

        if self.ui_bus is not None:
            self.ui_bus.user_said.emit(text)

        return State.THINKING, {"text": text, "latency": latency}

    # ------------------------------------------------------------------
    # State: THINKING
    # ------------------------------------------------------------------
    def _state_thinking(self, ctx: dict) -> tuple[State, dict]:
        """Route, run LLM with tools, stream TTS."""
        from src.llm.backends import LlamaCppBackend, OllamaBackend
        from src.main import (
            TurnProgress,
            is_connectivity_error,
            run_llm_with_tools,
            strip_untrusted_tool_messages,
        )
        from src.monitor import LatencyRecord, Timer, check_thresholds, snapshot
        from src.tools.executor import ALL_TOOLS, VOLATILE_TOOLS

        text = ctx["text"]
        latency = ctx.get("latency", LatencyRecord())
        start = time.perf_counter()

        print(f"\n🎤 You: {text}")

        # Thinking sound — plays in parallel with LLM processing
        thinking_proc = self.tts.play_thinking()

        # Route
        with Timer() as route_timer:
            decision = self.router.route(text)
        latency.router_ms = route_timer.elapsed_ms

        backend = self.router.get_backend(decision.backend_key)
        actual_key = next(
            (k for k, v in self.router.backends.items() if v is backend), decision.backend_key
        )
        log.info(f"Router: {decision.reason} → {backend.name}")

        # Explicit backend switch with no follow-up query (e.g. "switch to remote GPU").
        # Skip the LLM entirely and just confirm verbally.
        if decision.is_explicit and not decision.cleaned_text.strip():
            if thinking_proc is not None:
                # _DelayedSound is cancel()-able, a plain Popen is terminate()-able
                stop = getattr(thinking_proc, "cancel", None) or thinking_proc.terminate
                stop()
            confirm = f"Switched to {decision.backend_key}."
            self._speak_with_ui(confirm)
            self.last_interaction_time = time.time()
            from src.tools.player import release
            release("interaction")
            return State.IDLE, {}

        if self.ui_bus is not None:
            self.ui_bus.model_changed.emit(actual_key, backend.name)

        # Keep UI and health monitor in sync with the active backend
        if hasattr(self, "_health") and self._health is not None:
            self._health.set_active(actual_key)

        if not isinstance(backend, (OllamaBackend, LlamaCppBackend)):
            print(f"  [Using {actual_key}]")
        elif actual_key != self.router.preferred_backend_key:
            print(f"  [Using {actual_key}]")

        # Build messages with memory context
        self.conversation.append({"role": "user", "content": decision.cleaned_text})
        # Include tool call and tool result messages so the small local model sees
        # the full tool-call pattern and doesn't copy canned responses verbatim.
        # Only recent messages are sent, to limit context size on the RPi.
        recent = with_turn_context(recent_history(self.conversation), self._build_turn_context())

        system_prompt = self._build_system_prompt(backend, decision.backend_key)

        # LLM + Tools + TTS
        tools_used: set[str] = set()
        tool_delta: list[dict] = []
        progress = TurnProgress()
        try:
            response, tools_used, tool_delta = run_llm_with_tools(
                backend,
                list(recent),
                ALL_TOOLS,
                system_prompt,
                self.tts,
                latency,
                thinking_proc=thinking_proc,
                ui_bus=self.ui_bus,
                progress=progress,
            )
        except Exception as e:
            log.error(f"LLM failed ({decision.backend_key}): {e}")
            # Stop trying a dead GPU PC on every question; the 60 s poll flips it back up.
            # Only for connection/timeout errors: a bug in our own code must not take the
            # GPU PC out of routing.
            if (
                actual_key == "remote"
                and getattr(self, "_health", None) is not None
                and is_connectivity_error(e)
            ):
                self._health.mark_down("remote", f"request failed: {e}")
            if decision.is_explicit:
                # User explicitly requested this backend — voice the error, reset to auto routing.
                error_msg = (
                    f"{decision.backend_key} backend failed: {e}. Switching back to automatic mode."
                )
                log.info("Explicit backend request failed — voicing error, resetting preference")
                self.router.session_preference = None
                self._speak_with_ui(error_msg)
                response = error_msg
            elif not progress.safe_to_retry():
                # Part of the reply was already spoken, or a tool with side effects already
                # ran. Re-running the whole turn on another backend would repeat both.
                log.warning(
                    f"{decision.backend_key} failed mid-turn (spoke={progress.spoke}, "
                    f"tools={sorted(progress.tools)}); not re-running on a fallback"
                )
                done = progress.completed_action_results()
                if done:
                    # The action DID happen: say so, so the user does not ask again and
                    # get it done twice.
                    response = (
                        " ".join(done) + " But I lost my connection before I could say more."
                    )
                else:
                    response = "Sorry, I lost my connection partway through. Please ask again."
                self._speak_with_ui(response)
            else:
                fallback = self.router.get_fallback(decision.backend_key)
                if fallback:
                    fallback_key = next(
                        (k for k, v in self.router.backends.items() if v is fallback),
                        "local",
                    )
                    log.info(f"Silently falling back to {fallback_key} ({fallback.name})")
                    if self.ui_bus is not None:
                        self.ui_bus.model_changed.emit(fallback_key, fallback.name)
                    try:
                        response, tools_used, tool_delta = run_llm_with_tools(
                            fallback,
                            list(recent),
                            ALL_TOOLS,
                            # Name the backend actually answering (and keep a local
                            # fallback's prompt identical to its primed cache prefix).
                            self._build_system_prompt(fallback, fallback_key),
                            self.tts,
                            latency,
                            thinking_proc=thinking_proc,
                            ui_bus=self.ui_bus,
                        )
                    except Exception:
                        response = "Sorry, I'm having trouble right now."
                        self._speak_with_ui(response)
                else:
                    response = "Sorry, I'm having trouble right now."
                    self._speak_with_ui(response)

        # A failed turn leaves no assistant message, so history would end with an unanswered
        # user message (and two in a row on the next turn). Record what was actually said.
        if not tool_delta and response:
            tool_delta = [{"role": "assistant", "content": response}]

        # Store response in conversation history
        if tools_used & VOLATILE_TOOLS:
            self.conversation.pop()  # Remove user message — no stale data in context
        else:
            # Extend with full delta (tool calls, results, final response) so the
            # local 2B model sees the correct tool-call pattern on the next turn. Raw web
            # search output is dropped: it is untrusted text and must not linger in history.
            self.conversation.extend(strip_untrusted_tool_messages(tool_delta))

        # Metrics
        latency.total_ms = (time.perf_counter() - start) * 1000
        print(f"  📊 {latency.summary()}")
        log.info(latency.summary())

        if self.ui_bus is not None:
            self._turn_count += 1
            self.ui_bus.turn_count_updated.emit(self._turn_count)
            self.ui_bus.metrics_updated.emit(
                latency.stt_ms,
                latency.llm_first_token_ms,
                latency.llm_ms,
                float(latency.token_count),
                latency.model_used,
            )

        snap = snapshot()
        log.info(f"Resources: {snap.summary()}")
        thresholds = self.cfg.get("monitor", {}).get("thresholds", {})
        if thresholds:
            alerts = check_thresholds(snap, thresholds)
            for alert in alerts:
                print(f"  ⚠️  {alert}")

        self.last_interaction_time = time.time()

        # Let go of the audio device taken on the wake-word trigger (radio restarts if free).
        from src.tools.player import release

        release("interaction")

        return State.IDLE, {}

    def _build_system_prompt(self, backend, backend_key: str) -> str:
        """Fixed system prompt for ``backend``. Changing data belongs in _build_turn_context."""
        from src.main import model_info_line

        model_info = model_info_line(backend, backend_key)
        return self.memory.build_system_prompt(model_info=model_info) if self.memory else ""

    def _build_turn_context(self) -> str:
        """Data that changes between turns: new memories + radio status ("" if none)."""
        parts: list[str] = []
        if self.memory:
            update = self.memory.build_memory_update()
            if update:
                parts.append(update)

        # Include current radio station so the LLM can answer status questions
        # and include the exact name in remember() calls.
        from src.tools.player import get_radio_status

        _radio = get_radio_status()
        if _radio["active"] and _radio["station"]:
            parts.append(
                f"<radio_status>\nCurrently playing: {_radio['station']}\n</radio_status>"
            )
        return "\n".join(parts)

    def _speak_with_ui(self, text: str) -> None:
        """Speak text and mirror it to the UI chat view."""
        if self.ui_bus is not None:
            self.ui_bus.state_changed.emit("SPEAKING")
            self.ui_bus.text_chunk.emit(text)
        self.tts.speak(text)
        if self.ui_bus is not None:
            self.ui_bus.response_complete.emit()

    # ------------------------------------------------------------------
    # State: SHUTDOWN
    # ------------------------------------------------------------------
    def _state_shutdown(self, ctx: dict) -> tuple[State, dict]:
        """Terminal state. Cleanup handled by run()'s finally block."""
        return State.SHUTDOWN, {}
