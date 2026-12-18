"""Persistent memory — markdown files for personality/user data, SQLite for sessions.

Architecture:
  memory/PERSONA.md  — Assistant identity, rules, tool instructions (read-only at runtime)
  memory/USER.md     — User preferences + facts (written by remember tool)
  data/memory.db     — Session summaries only (SQLite, WAL mode)
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_MEMORY_DIR = Path("memory")
DEFAULT_DB_PATH = Path("data/memory.db")
MAX_PROMPT_FACTS = 10
MAX_STORED_FACTS = 100
MAX_MEMORY_TEXT_CHARS = 200  # longest single remembered fact/preference
MAX_STORED_SESSIONS = 50

# ---------------------------------------------------------------------------
# Regex patterns for classifying remembered text as preference vs fact
# ---------------------------------------------------------------------------

# Name detection: "my name is Alex", "call me Alex"
_NAME_PATTERNS = [
    re.compile(r"\bmy name is (\w+)", re.I),
    re.compile(r"\bcall me (\w+)", re.I),
]

# Preference detection: (pattern, preference_key)
_PREFERENCE_PATTERNS: list[tuple[re.Pattern, str]] = [
    # Time format
    (re.compile(r"\b24[- ]?h(our)?\b.*\btime\b", re.I), "time_format"),
    (re.compile(r"\btime\b.*\b24[- ]?h(our)?\b", re.I), "time_format"),
    (re.compile(r"\b12[- ]?h(our)?\b.*\btime\b", re.I), "time_format"),
    (re.compile(r"\btime\b.*\b12[- ]?h(our)?\b", re.I), "time_format"),
    (re.compile(r"\bmilitary time\b", re.I), "time_format"),
    # Temperature units
    (re.compile(r"\b(celsius|centigrade)\b", re.I), "temperature_unit"),
    (re.compile(r"\bfahrenheit\b", re.I), "temperature_unit"),
    # Unit system
    (re.compile(r"\b(use|prefer|always)\b.*\b(metric|imperial)\b", re.I), "unit_system"),
    (re.compile(r"\b(use|prefer|always)\b.*\b(kilometers?|miles)\b", re.I), "unit_system"),
    # Favorite radio station
    (re.compile(r"\bfavorite\s+radio(?:\s+station)?\b", re.I), "favorite_radio"),
    # Generic "always/never/prefer" — catch-all for unrecognized preferences
    (re.compile(r"^(always|never|prefer)\b", re.I), "_generic_preference"),
]

# Lookup table: preference key → {value_substring → imperative instruction}
_PREFERENCE_INSTRUCTIONS: dict[str, dict[str, str]] = {
    "time_format": {
        "24": "ALWAYS use 24-hour time format (e.g., 14:30, not 2:30 PM)",
        "12": "ALWAYS use 12-hour AM/PM time format",
        "military": "ALWAYS use 24-hour time format (e.g., 14:30, not 2:30 PM)",
    },
    "temperature_unit": {
        "celsius": "ALWAYS show temperatures in Celsius",
        "centigrade": "ALWAYS show temperatures in Celsius",
        "fahrenheit": "ALWAYS show temperatures in Fahrenheit",
    },
    "unit_system": {
        "metric": "ALWAYS use metric units (km, kg, etc.)",
        "imperial": "ALWAYS use imperial units (miles, lbs, etc.)",
        "kilometer": "ALWAYS use metric units (km, kg, etc.)",
        "mile": "ALWAYS use imperial units (miles, lbs, etc.)",
    },
}

_SESSIONS_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    summary    TEXT,
    topics     TEXT,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f','now','localtime')),
    ended_at   TEXT,
    status     TEXT NOT NULL DEFAULT 'open'
);
"""


class MarkdownMemoryStore:
    """Markdown-file + SQLite memory store.

    .md files hold personality, user profile, and facts (human-readable, git-friendly).
    SQLite holds session data only.
    """

    def __init__(
        self,
        memory_dir: Path = DEFAULT_MEMORY_DIR,
        db_path: Path = DEFAULT_DB_PATH,
    ):
        self._memory_dir = Path(memory_dir)
        self._persona_path = self._memory_dir / "PERSONA.md"
        self._user_path = self._memory_dir / "USER.md"

        # Ensure directories exist
        self._memory_dir.mkdir(parents=True, exist_ok=True)
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)

        # Load persona (cached, immutable at runtime)
        if self._persona_path.exists():
            self._persona = self._persona_path.read_text().strip()
        else:
            self._persona = ""
            log.warning(f"Persona file not found: {self._persona_path}")

        # Profile and facts as of startup; see build_system_prompt() for why they are frozen.
        self._startup_profile = self._read_profile()
        self._startup_facts = self._read_recent_facts()

        # SQLite for sessions only
        self._conn = self._connect(db_path)
        self._create_tables()

    # ------------------------------------------------------------------
    # Internal: SQLite connection
    # ------------------------------------------------------------------
    def _connect(self, db_path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(db_path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        return conn

    def _create_tables(self):
        self._conn.executescript(_SESSIONS_SQL)
        self._conn.commit()

    # ------------------------------------------------------------------
    # USER.md — preferences (key: value) + facts (- bullet) in two sections
    # ------------------------------------------------------------------
    def _read_section(self, section: str) -> list[str]:
        """Return raw lines from a named section of USER.md."""
        if not self._user_path.exists():
            return []
        lines = []
        in_section = False
        for line in self._user_path.read_text().splitlines():
            if line.strip() == f"# {section}":
                in_section = True
                continue
            if in_section and line.startswith("# "):
                break
            if in_section:
                lines.append(line)
        return lines

    def _read_profile(self) -> dict[str, str]:
        """Parse Preferences section of USER.md into key-value dict."""
        data: dict[str, str] = {}
        for line in self._read_section("Preferences"):
            line = line.strip()
            if line and ":" in line:
                key, _, value = line.partition(":")
                data[key.strip()] = value.strip()
        return data

    def _write_user_file(self, preferences: dict[str, str], facts: list[str]):
        """Atomically rewrite USER.md with updated Preferences and Facts."""
        pref_lines = "\n".join(f"{k}: {v}" for k, v in preferences.items())
        fact_lines = "\n".join(f"- {f}" for f in facts)
        content = f"# Preferences\n{pref_lines}\n\n# Facts\n{fact_lines}\n"
        self._atomic_write(self._user_path, content)
        log.info(f"Updated USER.md ({len(preferences)} prefs, {len(facts)} facts)")

    def _set_preference(self, key: str, value: str):
        """Update a single preference in USER.md."""
        profile = self._read_profile()
        profile[key] = value
        self._write_user_file(profile, self._read_all_facts())

    def _read_all_facts(self) -> list[str]:
        """Read fact lines from Facts section of USER.md."""
        facts = []
        for line in self._read_section("Facts"):
            line = line.strip()
            if line.startswith("- "):
                facts.append(line[2:])
        return facts

    def _read_recent_facts(self, limit: int = MAX_PROMPT_FACTS) -> list[str]:
        """Return the most recent N facts."""
        return self._read_all_facts()[-limit:]

    def _append_fact(self, text: str) -> str:
        """Append a dated fact to USER.md Facts section."""
        date = datetime.now().strftime("%Y-%m-%d")
        new_fact = f"{text} ({date})"
        profile = self._read_profile()
        facts = self._read_all_facts()
        facts.append(new_fact)
        if len(facts) > MAX_STORED_FACTS:
            facts = facts[-MAX_STORED_FACTS:]
            log.info(f"Pruned USER.md facts to {MAX_STORED_FACTS} entries")
        self._write_user_file(profile, facts)
        log.info(f"Memory: stored fact '{text}'")
        return f"I'll remember that: {text}"

    # ------------------------------------------------------------------
    # Atomic file write (crash-safe on Pi)
    # ------------------------------------------------------------------
    @staticmethod
    def _atomic_write(path: Path, content: str):
        """Write content to a file atomically using temp file + rename."""
        fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(content)
            os.replace(tmp_path, path)
        except BaseException:
            os.unlink(tmp_path)
            raise

    # ------------------------------------------------------------------
    # Sessions (SQLite — same as before)
    # ------------------------------------------------------------------
    def open_session(self) -> int:
        """Open a new session. Returns session ID."""
        cur = self._conn.execute("INSERT INTO sessions (status) VALUES ('open')")
        self._conn.commit()
        log.info(f"Opened session {cur.lastrowid}")
        return cur.lastrowid

    def close_session(
        self,
        session_id: int,
        summary: str | None = None,
        topics: str | None = None,
    ):
        """Close a session with optional summary and topics."""
        self._conn.execute(
            "UPDATE sessions SET status='closed', summary=?, topics=?, ended_at=? WHERE id=?",
            (summary, topics, datetime.now().isoformat(), session_id),
        )
        self._conn.commit()
        log.info(f"Session {session_id} closed. Summary: {summary}")

    def update_session_summary(
        self,
        session_id: int,
        summary: str | None = None,
        topics: str | None = None,
    ):
        """Attach a summary to an already-closed session (background thread safe)."""
        self._conn.execute(
            "UPDATE sessions SET summary=?, topics=? WHERE id=?",
            (summary, topics, session_id),
        )
        self._conn.commit()
        log.info(f"Session {session_id} summary updated: {summary}")

    def close_stale_sessions(self):
        """Close any sessions left open from a previous run (clean startup)."""
        rows = self._conn.execute("SELECT id FROM sessions WHERE status = 'open'").fetchall()
        for row in rows:
            self.close_session(row["id"], summary=None)
            log.info(f"Closed stale session {row['id']} from previous run")

    def get_latest_summary(self) -> dict | None:
        """Get the most recent closed session with a summary."""
        row = self._conn.execute(
            "SELECT summary, topics, ended_at FROM sessions "
            "WHERE status='closed' AND summary IS NOT NULL "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def search_sessions(self, query: str, limit: int = 5) -> list[dict]:
        """Search session summaries and topics for keywords."""
        rows = self._conn.execute(
            "SELECT summary, topics, ended_at FROM sessions "
            "WHERE status='closed' AND summary IS NOT NULL "
            "AND (summary LIKE ? OR topics LIKE ?) "
            "ORDER BY id DESC LIMIT ?",
            (f"%{query}%", f"%{query}%", limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Tool: remember — classify and store preference or fact
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_memory_text(text: str, max_len: int = MAX_MEMORY_TEXT_CHARS) -> str:
        """Make text safe to store in USER.md and later paste into the system prompt.

        Newlines would let one remembered "fact" add its own headings or bullet lines to
        USER.md, and angle brackets could close the <known_facts>/<user_profile> tags the
        text is placed inside. Also caps the length.
        """
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", text or "")  # newlines, tabs, control chars
        text = text.replace("<", " ").replace(">", " ")
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"^[#*\-\s]+", "", text)  # leading markdown heading / bullet markers
        return text[:max_len].rstrip()

    def remember(self, text: str) -> str:
        """Classify text as name, preference, or fact, then store accordingly.

        Called by the 'remember' tool. Uses zero-cost regex patterns to detect
        preferences before falling back to generic fact storage.
        """
        text = self._clean_memory_text(text)
        if not text:
            return "ERROR: There was nothing to remember. Ask the user what to remember."

        # 1. Check for name
        for pattern in _NAME_PATTERNS:
            m = pattern.search(text)
            if m:
                name = m.group(1).strip().title()
                self._set_preference("user_name", name)
                return f"Got it, I'll remember your name is {name}."

        # 2. Check for preference
        for pattern, pref_key in _PREFERENCE_PATTERNS:
            if pattern.search(text):
                if pref_key == "_generic_preference":
                    pref_key = f"pref_{abs(hash(text.lower().strip())) % 10000}"
                self._set_preference(pref_key, text)
                return f"Preference saved: {text}"

        # 3. Default: store as a fact
        return self._append_fact(text)

    # ------------------------------------------------------------------
    # Tool: recall — search past sessions OR list user profile
    # ------------------------------------------------------------------
    def recall(self, query: str = "") -> str:
        """Search past sessions or list all known user info.

        Called by the 'recall' tool.
        - Empty query or 'profile'/'all'/'me' → list all preferences + facts
        - Keyword query → search past session summaries
        """
        q = query.strip().lower()

        if not q or q in ("profile", "all", "me", "my profile", "preferences"):
            return self._format_full_memory()

        # Search past sessions
        results = self.search_sessions(query, limit=5)
        if not results:
            return "I don't have any past conversations matching that query."

        lines = []
        for r in results:
            date = (r.get("ended_at") or "")[:10]
            summary = r.get("summary", "")
            topics = r.get("topics", "")
            entry = f"[{date}] {summary}"
            if topics:
                entry += f" (topics: {topics})"
            lines.append(entry)

        return "Past conversations:\n" + "\n".join(lines)

    def _format_full_memory(self) -> str:
        """Format all stored preferences and facts for voice output."""
        parts: list[str] = []

        profile = self._read_profile()
        if profile:
            parts.append("Your preferences:")
            for key, val in profile.items():
                label = key.replace("_", " ")
                parts.append(f"- {label}: {val}")

        facts = self._read_all_facts()
        if facts:
            parts.append("Things I remember about you:")
            for f in facts:
                parts.append(f"- {f}")

        if not parts:
            return "I don't have any stored preferences or facts about you yet."

        return "\n".join(parts)

    # ------------------------------------------------------------------
    # System prompt assembly
    # ------------------------------------------------------------------
    def build_system_prompt(self, model_info: str = "") -> str:
        """Assemble the fixed system prompt: persona, model info, profile and facts.

        Must stay byte-identical while the app runs: llama.cpp only reuses its KV cache for
        an identical prefix, and the chat template puts the tool schemas AFTER this text, so
        one changed character costs a full prefill (~80 s on the Pi). Profile and facts are
        therefore the ones read at startup; anything that changes later goes through
        build_memory_update() into the newest user message.

        Token budget: ~950 tokens (PERSONA.md is ~770 of it; the 14 tool schemas add
        ~1.1k more, sent separately).
        """
        parts = [self._persona]

        if model_info:
            parts.append(f"\n<current_model>\n{model_info}\n</current_model>")

        user_lines = self._profile_lines(self._startup_profile)
        if user_lines:
            parts.append("\n<user_profile>\n" + "\n".join(user_lines) + "\n</user_profile>")

        if self._startup_facts:
            fact_lines = "\n".join(f"- {f}" for f in self._startup_facts)
            parts.append(f"\n<known_facts>\n{fact_lines}\n</known_facts>")

        return "\n".join(parts)

    def build_memory_update(self) -> str:
        """Preferences and facts saved since startup, or "" if there are none.

        Meant for the newest user message, never for the system prompt (see
        build_system_prompt). They move into the system prompt on the next app start.
        """
        changed = {
            k: v for k, v in self._read_profile().items() if self._startup_profile.get(k) != v
        }
        lines = self._profile_lines(changed)
        new_facts = [f for f in self._read_recent_facts() if f not in self._startup_facts]
        lines.extend(f"- {f}" for f in new_facts)
        if not lines:
            return ""
        return (
            "<memory_update>\nNewer than the user profile and known facts; "
            "if they conflict, follow these:\n" + "\n".join(lines) + "\n</memory_update>"
        )

    def _profile_lines(self, profile: dict[str, str]) -> list[str]:
        """Render preferences as prompt lines (name first, the rest as instructions)."""
        lines: list[str] = []
        if profile.get("user_name"):
            lines.append(f"User's name: {profile['user_name']}")
        prefs = {k: v for k, v in profile.items() if k != "user_name"}
        if prefs:
            lines.append("User preferences (ALWAYS follow these):")
            lines.extend(f"- {self._preference_to_instruction(k, v)}" for k, v in prefs.items())
        return lines

    @staticmethod
    def _preference_to_instruction(key: str, value: str) -> str:
        """Convert a stored preference into an imperative system prompt instruction."""
        if key == "location":
            return f"User's location is {value}"

        if key == "favorite_radio":
            m = re.search(r'\bfavorite\s+radio(?:\s+station)?\s+is\s+(.+)', value, re.I)
            station = m.group(1).strip().rstrip('.') if m else value
            return (
                f"User's favorite radio station is '{station}'. "
                f"When they ask to 'play some radio' without genre or station, "
                f"call play_radio with query='{station}'"
            )

        if key in _PREFERENCE_INSTRUCTIONS:
            val_lower = value.lower()
            for sub_key, instruction in _PREFERENCE_INSTRUCTIONS[key].items():
                if sub_key in val_lower:
                    return instruction

        if value.lower().startswith(("always", "never")):
            return value
        return f"ALWAYS: {value}"
