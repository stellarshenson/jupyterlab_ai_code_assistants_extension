"""Fixtures shared by the server-side suite.

Two invariants hold for every test in this package:

* no test reads or writes a real assistant store - each one gets a scratch
  tree, pointed at through the same environment overrides the UI suite uses
  (``CLAUDE_CONFIG_DIR``, ``CODEX_HOME``, ``KIMI_CODE_HOME``, ``DSH_HOME``,
  ``COPILOT_HOME``, and ``HOME`` for Gemini and Antigravity, which resolve
  their roots from the home directory like their CLIs do)
* no test spawns an assistant CLI - the one path that would
  (``claude agents --json``: the sessions listing starts a background refresh
  when the shared roster snapshot is stale, while the context menu's branches
  fetch serves the same snapshot without refreshing and spawns synchronously
  only when no snapshot exists) is stubbed out, so a wedged or absent binary
  cannot slow or fail the suite
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

import pytest
import zstandard

from jupyterlab_ai_code_assistants_extension.core import registry, routes, state
from jupyterlab_ai_code_assistants_extension.providers import (
    claude as claude_provider,
)


# A project the fixtures pretend the user works in. It never has to exist on
# disk: every store keys a project by its own recorded string, and keeping the
# path synthetic is what stops a fixture from depending on where pytest ran.
PROJECT_PATH = "/home/lab/projects/demo"
# Claude's own encoding of it - "/", "_" and "." all become "-".
CLAUDE_ENCODED = "-home-lab-projects-demo"
# The DeepSeek Harness's project key for it - separators become "-", the
# leading one is dropped, the whole is wrapped in "--".
DEEPSEEK_ENCODED = "--home-lab-projects-demo--"


@pytest.fixture(autouse=True)
def scratch_stores(tmp_path, monkeypatch):
    """Point every store and the extension's own state at a scratch tree."""
    scratch = tmp_path / "scratch"
    home = scratch / "home"
    home.mkdir(parents=True, exist_ok=True)
    # Gemini resolves its root from the home directory, exactly as its CLI
    # does, and the retired extensions' sidecars are home-relative paths - so
    # the home a test sees has to be scratch too.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(state.STATE_DIR_ENV, str(scratch / "state"))
    monkeypatch.setenv(claude_provider.CONFIG_DIR_ENV, str(scratch / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(scratch / "codex"))
    monkeypatch.setenv("KIMI_CODE_HOME", str(scratch / "kimi"))
    monkeypatch.setenv("DSH_HOME", str(scratch / "dsh"))
    monkeypatch.setenv("COPILOT_HOME", str(scratch / "copilot"))
    # The DeepSeek launch preflights `$DSH_HOME/profiles/tui` and refuses
    # without it, so the scratch harness stands provisioned the way the UI
    # suite's does; the refusal test unmounts it itself.
    (scratch / "dsh" / "profiles" / "tui").mkdir(parents=True, exist_ok=True)
    # The background-agent roster is the only listing path that shells out;
    # its refresh is stubbed and the shared snapshot state reset per test.
    monkeypatch.setattr(claude_provider, "bg_agents", lambda binary=None: {})
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", lambda binary=None: {})
    monkeypatch.setattr(claude_provider, "bg_agents_cached", lambda: {})
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", None)
    monkeypatch.setattr(claude_provider, "_bg_agents_epoch", 0)
    monkeypatch.setattr(claude_provider, "_bg_agents_refreshing", False)
    # A real ``claude stop`` would end a real agent; a test that needs the stop
    # to succeed says so.
    monkeypatch.setattr(claude_provider, "stop_bg_agent", lambda *_a: False)
    yield scratch


@pytest.fixture(autouse=True)
def server_isolation(monkeypatch):
    """A fresh status pool, no open push sockets and an empty process table
    for every test.

    The pool keeps the last roster for a second, and each test runs its own
    event loop, so a roster or a probe left by the previous test would answer
    this one; a socket a failed test left open would count as a window of
    this one. The live-session check walks ``/proc``, where the developer's
    own assistants run; a test that needs a running process supplies one.
    """
    monkeypatch.setattr(routes, "_roster_pool", routes._RosterPool())
    monkeypatch.setattr(routes, "_listeners", set())
    monkeypatch.setattr(routes, "_proc_pids", lambda: [])


@pytest.fixture(autouse=True)
def fresh_registry():
    """Drop the discovery cache around every test.

    The registry memoises discovery per process, and the registry tests swap
    the providers package underneath it - without this the swap would leak into
    whatever ran next.
    """
    registry.reload()
    # monkeypatch undoes a method patched on a store instance by setting the
    # bound original back ON the instance. The stores are module singletons,
    # so that copy would outlive its test and hide a later patch of the class.
    for provider in registry.providers().values():
        store = provider.store
        for name, value in list(vars(store).items()):
            if getattr(value, "__self__", None) is store and getattr(
                value, "__func__", None
            ) is getattr(type(store), name, None):
                delattr(store, name)
    yield
    registry.reload()


# ------------------------------------------------------------ store fixtures


def write_claude_tree(root: Path, sessions: list[dict]) -> Path:
    """A ``~/.claude``-shaped tree: one project dir of ``<id>.jsonl`` transcripts.

    Each entry is ``{"id", "cwd", "title"?, "colour"?, "turns"?}``; the records
    written are the three the store's tail scan looks for.
    """
    project_dir = root / claude_provider.PROJECTS_DIRNAME / CLAUDE_ENCODED
    project_dir.mkdir(parents=True, exist_ok=True)
    for entry in sessions:
        # ``timestamp`` is the record's own clock, which the store prefers over
        # the file mtime; omitted by default so a tree stays mtime-ordered.
        stamp = {"timestamp": entry["timestamp"]} if entry.get("timestamp") else {}
        lines = [{"type": "user", "cwd": entry.get("cwd", PROJECT_PATH), **stamp}]
        for _ in range(entry.get("turns", 0)):
            lines.append(
                {"type": "assistant", "cwd": entry.get("cwd", PROJECT_PATH), **stamp}
            )
        if entry.get("title"):
            lines.append({"type": "custom-title", "customTitle": entry["title"]})
        if entry.get("colour"):
            lines.append({"type": "agent-color", "agentColor": entry["colour"]})
        path = project_dir / f"{entry['id']}.jsonl"
        path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
        )
    return project_dir


def write_codex_db(root: Path, threads: list[dict]) -> Path:
    """A ``~/.codex``-shaped tree with the newest-generation thread index."""
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "state_5.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE threads (id TEXT, cwd TEXT, name TEXT, preview TEXT, "
        "first_user_message TEXT, created_at_ms INTEGER, updated_at_ms INTEGER, "
        "recency_at_ms INTEGER, git_branch TEXT, model TEXT, tokens_used INTEGER, "
        "source TEXT, archived INTEGER, has_user_event INTEGER)"
    )
    for thread in threads:
        conn.execute(
            "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                thread["id"],
                thread.get("cwd", PROJECT_PATH),
                thread.get("name"),
                thread.get("preview", ""),
                thread.get("first_user_message", ""),
                thread.get("created_ms", 1000),
                thread.get("updated_ms", 2000),
                thread.get("recency_ms", 2000),
                thread.get("git_branch"),
                thread.get("model"),
                thread.get("tokens_used", 0),
                thread.get("source"),
                int(thread.get("archived", False)),
                int(thread.get("has_user_event", True)),
            ),
        )
    conn.commit()
    conn.close()
    return db_path


def write_kimi_tree(root: Path, wd_id: str, sessions: list[dict]) -> Path:
    """A ``~/.kimi-code``-shaped tree: workspace registry plus session dirs."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "workspaces.json").write_text(
        json.dumps(
            {
                "workspaces": {wd_id: {"root": PROJECT_PATH}},
                "deleted_workspace_ids": ["wd-deleted"],
            }
        ),
        encoding="utf-8",
    )
    wd_dir = root / "sessions" / wd_id
    wd_dir.mkdir(parents=True, exist_ok=True)
    # Recency is the state.json mtime, and this call rewrites sessions that
    # already exist - microseconds before the new ones. On a filesystem whose
    # timestamp grain merges those writes the new conversation ties with an
    # older one and stops being the newest, so stamp the list at one-second
    # steps above everything the tree already holds: the list order is the
    # recency order on any timestamp grain.
    existing = [path.stat().st_mtime for path in wd_dir.glob("*/state.json")]
    base = max([time.time(), *existing]) + 1
    index_lines = []
    for position, entry in enumerate(sessions):
        session_dir = wd_dir / entry["id"]
        (session_dir / "agents" / "main").mkdir(parents=True, exist_ok=True)
        state_path = session_dir / "state.json"
        state_path.write_text(
            json.dumps(
                {
                    "title": entry.get("title", ""),
                    "isCustomTitle": entry.get("custom_title", False),
                    "createdAt": entry.get("created", "2026-08-01T10:00:00.000Z"),
                    "updatedAt": entry.get("updated", "2026-08-01T10:00:00.000Z"),
                    "workDir": PROJECT_PATH,
                }
            ),
            encoding="utf-8",
        )
        stamp = base + position
        os.utime(state_path, (stamp, stamp))
        wire = session_dir / "agents" / "main" / "wire.jsonl"
        wire.write_text(
            "".join(
                '{"type":"context.append_message","i":%d}\n' % i
                for i in range(entry.get("messages", 0))
            ),
            encoding="utf-8",
        )
        index_lines.append(
            json.dumps(
                {
                    "sessionId": entry["id"],
                    "sessionDir": str(session_dir),
                    "workDir": PROJECT_PATH,
                }
            )
        )
    (root / "session_index.jsonl").write_text(
        "\n".join(index_lines) + "\n" if index_lines else "", encoding="utf-8"
    )
    return wd_dir


def write_gemini_tree(root: Path, short_id: str, chats: list[dict]) -> Path:
    """A ``~/.gemini``-shaped tree: project registry plus one chat file each."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "projects.json").write_text(
        json.dumps({"projects": {PROJECT_PATH: short_id}}), encoding="utf-8"
    )
    project_dir = root / "tmp" / short_id
    chats_dir = project_dir / "chats"
    chats_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / ".project_root").write_text(PROJECT_PATH, encoding="utf-8")
    for entry in chats:
        meta = {
            "sessionId": entry["id"],
            "projectHash": "0" * 64,
            "startTime": "2026-08-01T10:00:00.000Z",
            "lastUpdated": "2026-08-01T11:00:00.000Z",
            "summary": entry.get("summary"),
        }
        if entry.get("kind"):
            meta["kind"] = entry["kind"]
        # Compact, exactly as the CLI's own ``JSON.stringify`` writes it, with
        # ``id`` the first key of every message record - the store recognises
        # message records by substring and reads the id off the line's head, so
        # both are part of the fixture's fidelity.
        lines = [json.dumps(meta, separators=(",", ":"))]
        for i in range(entry.get("messages", 2)):
            role = "user" if i % 2 == 0 else "gemini"
            lines.append(
                json.dumps(
                    {
                        "id": new_uuid(),
                        "timestamp": "2026-08-01T10:00:00.000Z",
                        "type": role,
                        "content": f"turn {i}",
                    },
                    separators=(",", ":"),
                )
            )
        name = f"session-2026-08-01T10-00-{entry['id'][:8]}.jsonl"
        (chats_dir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return chats_dir


def write_deepseek_tree(
    root: Path, sessions: list[dict], compressed: bool = True, version: int = 3
) -> Path:
    """A ``$DSH_HOME/sessions``-shaped tree: one ``--<key>--`` project
    directory holding one log per conversation, in the harness's own frame
    layout - the header line alone in the first Zstandard frame, the events in
    a second - or as plain lines for a ``compression: 'none'`` root.

    Each entry is ``{"id", "cwd"?, "title"?, "messages"?, "origin"?}``.
    """
    project_dir = root / "sessions" / DEEPSEEK_ENCODED
    project_dir.mkdir(parents=True, exist_ok=True)
    compressor = zstandard.ZstdCompressor(write_checksum=True)
    for entry in sessions:
        header = {
            "type": "session",
            "version": version,
            "id": entry["id"],
            "createdAt": 1789384398650,
            "cwd": entry.get("cwd", PROJECT_PATH),
            "isSeeded": False,
            "delegationDepth": 0,
        }
        if entry.get("origin"):
            header["origin"] = entry["origin"]
        events = []
        for i in range(entry.get("messages", 0)):
            kind = "user/message" if i % 2 == 0 else "assistant/message"
            events.append({"type": kind, "seq": i, "time": 1789384398660 + i, "data": {}})
        # Tool events sit between the messages and must not count as one.
        events.append({"type": "tool/call", "seq": 90, "time": 1789384398750, "data": {}})
        if entry.get("title"):
            events.append({
                "type": "session/title",
                "seq": 91,
                "time": 1789384398760,
                "data": {"title": entry["title"], "messageSeqs": [0], "source": {"kind": "llm"}},
            })
        dump = lambda record: json.dumps(record, separators=(",", ":"))  # noqa: E731
        head = dump(header) + "\n"
        body = "".join(dump(event) + "\n" for event in events)
        session_dir = project_dir / entry["id"]
        session_dir.mkdir(parents=True, exist_ok=True)
        if compressed:
            raw = compressor.compress(head.encode()) + compressor.compress(body.encode())
            (session_dir / f"session.v{version}.jsonl.zstd").write_bytes(raw)
        else:
            (session_dir / f"session.v{version}.jsonl").write_text(head + body, encoding="utf-8")
    return project_dir


def new_uuid() -> str:
    return str(uuid.uuid4())
