"""Per-adapter store scans against fixture trees.

Each assistant keeps its history in a different shape, and the store adapter is
the only place that shape is understood. The trees below mirror the layouts of the
retired standalone extensions; nothing here reads a real assistant directory.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pytest
import zstandard

from jupyterlab_ai_code_assistants_extension.core import state
from jupyterlab_ai_code_assistants_extension.core import store as store_module
from jupyterlab_ai_code_assistants_extension.core.store import (
    LaunchRefused,
    MoveRefused,
    SessionNotFound,
)
from jupyterlab_ai_code_assistants_extension.providers import codex as codex_provider
from jupyterlab_ai_code_assistants_extension.providers import deepseek as deepseek_provider
from jupyterlab_ai_code_assistants_extension.providers import gemini as gemini_provider
from jupyterlab_ai_code_assistants_extension.providers import kimi as kimi_provider
from jupyterlab_ai_code_assistants_extension.providers import claude as claude_provider
from jupyterlab_ai_code_assistants_extension.providers.claude import ClaudeStore

# Taken before the autouse fixture stubs them, for the tests of the stop and
# of the roster cache themselves.
REAL_STOP_BG_AGENT = claude_provider.stop_bg_agent
REAL_BG_AGENTS_CACHED = claude_provider.bg_agents_cached
REAL_BG_AGENTS_REFRESH = claude_provider._bg_agents_refresh
REAL_BG_AGENTS_START = claude_provider._bg_agents_start_refresh
from jupyterlab_ai_code_assistants_extension.providers.codex import CodexStore
from jupyterlab_ai_code_assistants_extension.providers.deepseek import DeepSeekStore
from jupyterlab_ai_code_assistants_extension.providers.gemini import (
    GeminiStore,
    parse_resume_id as gemini_resume_id,
)
from jupyterlab_ai_code_assistants_extension.providers.kimi import (
    KimiStore,
    derived_colour,
    normalize_session_id,
    parse_resume_id as kimi_resume_id,
)

from .conftest import (
    CLAUDE_ENCODED,
    DEEPSEEK_ENCODED,
    PROJECT_PATH,
    new_uuid,
    write_claude_tree,
    write_codex_db,
    write_deepseek_tree,
    write_gemini_tree,
    write_kimi_tree,
)


def _iso_ago(seconds: float) -> str:
    """A transcript timestamp, the shape Claude writes them."""
    return (
        datetime.fromtimestamp(time.time() - seconds, timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        + "Z"
    )


def cmdline(*args: str) -> bytes:
    """A ``/proc/<pid>/cmdline`` - NUL separated, NUL terminated."""
    return b"\0".join(arg.encode() for arg in args) + b"\0"


def touch(path, offset_s: float) -> None:
    """Stamp a file's mtime relative to now, so recency is not a race.

    Every store resolves a project's current conversation by recency, and a
    fixture written in one burst leaves the files tied to the microsecond.
    """
    when = time.time() + offset_s
    os.utime(path, (when, when))


# ------------------------------------------------------------------- claude


@pytest.fixture
def claude(scratch_stores):
    store = ClaudeStore()
    store.provider_id = "claude"
    return store, scratch_stores / "claude"


def test_a_malformed_number_costs_a_row_a_field_not_the_whole_listing(
    claude, scratch_stores
):
    """The assistants write these files; the panel only reads them.

    ``updatedAt`` is compared and subtracted, so an ISO string there - from a future or older CLI, in a directory
    Claude never prunes - used to raise out of the executor and 500 the
    sessions poll for EVERY project, on every tick, with nothing naming the
    file. One unusable value must cost its own field and nothing else.
    """
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])

    states = root / "sessions"
    states.mkdir(parents=True, exist_ok=True)
    (states / "999.json").write_text(
        json.dumps(
            {"cwd": PROJECT_PATH, "pid": 999, "updatedAt": "2026-01-01T00:00:00Z"}
        ),
        encoding="utf-8",
    )
    index = root / "sessions-index.json"
    if index.exists():
        data = json.loads(index.read_text(encoding="utf-8"))
    else:
        data = {}
    index.write_text(json.dumps(data), encoding="utf-8")

    rows = store.list_sessions()
    assert len(rows) == 1
    assert rows[0]["session_id"] == sid


def test_an_out_of_range_pid_costs_a_row_a_field_not_the_whole_listing(
    claude, scratch_stores
):
    """The defect above, one field over - and this one reaches ``os.kill``.

    ``os.kill`` answers an int outside C ``pid_t`` with ``OverflowError``,
    which is NOT an ``OSError`` and so passed straight through ``pid_alive``'s
    own handler, out of the executor, and 500'd the sessions poll for EVERY
    project on every tick. Found by adversarial review of a change that was
    then dropped; the fault is older than that change and independent of it
    (DEF-126).
    """
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])

    states = root / "sessions"
    states.mkdir(parents=True, exist_ok=True)
    (states / "1.json").write_text(
        json.dumps({"cwd": PROJECT_PATH, "pid": 2**63, "updatedAt": 1}),
        encoding="utf-8",
    )

    rows = store.list_sessions()
    assert len(rows) == 1
    assert rows[0]["session_id"] == sid
    # The unit underneath: a pid no process can hold reads dead, never raises.
    assert store_module.pid_alive(2**63) is False


def test_a_non_positive_pid_is_dead_and_never_gates_the_repair(claude):
    """The defect above, one value over in the other direction (DEF-129).

    ``os.kill(0, 0)`` signals the CALLER's own process group and
    ``os.kill(-N, 0)`` signals group N, so every non-positive pid used to
    measure ALIVE. A record carrying ``"pid": 0`` then made a conversation
    look live forever and the transcript repair a permanent no-op for it -
    with no log and nothing the user could see.
    """
    store, root = claude
    # The unit: a signalling idiom is not a process handle.
    assert store_module.pid_alive(0) is False
    assert store_module.pid_alive(-1) is False
    assert store_module.pid_alive(-os.getpid()) is False

    # The consequence: the repair runs instead of being gated by that record.
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)
    states = root / "sessions"
    states.mkdir(parents=True, exist_ok=True)
    (states / "0.json").write_text(
        json.dumps({"pid": 0, "sessionId": sid, "cwd": PROJECT_PATH}),
        encoding="utf-8",
    )

    assert claude_provider.make_continuable(sid) == 1
    assert _chain_root(path)["type"] == "user"


def test_claude_lists_one_row_per_project(claude, scratch_stores):
    store, root = claude
    older, newer = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [
            {"id": older, "cwd": PROJECT_PATH, "turns": 3},
            {"id": newer, "cwd": PROJECT_PATH, "title": "Refactor", "colour": "blue"},
        ],
    )
    touch(project_dir / f"{older}.jsonl", -600)
    touch(project_dir / f"{newer}.jsonl", 0)

    rows = store.list_sessions()
    assert len(rows) == 1
    row = rows[0]
    assert row["project_path"] == PROJECT_PATH
    assert row["encoded_path"] == CLAUDE_ENCODED
    assert row["session_id"] == newer
    # A ``/rename`` record is the conversation's own name and beats the folder.
    assert (row["name"], row["name_source"]) == ("Refactor", "session")
    assert row["extra_sessions"] == 1
    # Claude's own colour maps onto the tab vocabulary, never passed through
    # raw - and it is spelled the British way the wire uses, in the store too.
    assert row["colour"] == "sky"


def test_claude_branches_exclude_the_current_conversation(claude):
    store, root = claude
    first, second = new_uuid(), new_uuid()
    write_claude_tree(
        root,
        [
            {"id": first, "cwd": PROJECT_PATH, "title": "Parent"},
            {"id": second, "cwd": PROJECT_PATH},
        ],
    )
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["total"] == 2
    assert len(listing["branches"]) == 1
    assert listing["branches"][0]["session_id"] != listing["current"]
    assert set(store.project_session_ids(CLAUDE_ENCODED)) == {first, second}


def test_claude_metadata_only_transcripts_are_not_branches(claude):
    """A transcript with no message in it is not a conversation (DEF-PANE-320).

    While a fork or bridge session is created, Claude writes a file holding
    only metadata - ``last-prompt``, ``custom-title``, ``agent-name``,
    ``mode``, ``bridge-session`` and ``cost-state`` records - until the first
    message lands. Offering it as a branch, and counting it as an extra
    session, shows an empty conversation the user can neither read nor resume.
    """
    store, root = claude
    current, sibling = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": current, "cwd": PROJECT_PATH}, {"id": sibling, "cwd": PROJECT_PATH}],
    )
    touch(project_dir / f"{current}.jsonl", 0)
    touch(project_dir / f"{sibling}.jsonl", -600)
    pending = project_dir / f"{new_uuid()}.jsonl"
    pending.write_text(
        "\n".join(
            json.dumps(record)
            for record in (
                {"type": "last-prompt", "lastPrompt": "hello"},
                {"type": "custom-title", "customTitle": "Pending"},
                {"type": "agent-name", "agentName": "claude"},
                {"type": "mode", "mode": "normal"},
                {"type": "bridge-session", "bridgeSessionId": "bridge"},
                {"type": "cost-state", "totalCostUsd": 0},
            )
        )
        + "\n",
        encoding="utf-8",
    )
    # Written last, so its mtime would otherwise make it the current one.
    touch(pending, -1200)

    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == current
    assert [b["session_id"] for b in listing["branches"]] == [sibling]
    assert listing["total"] == 2
    assert store.list_sessions()[0]["extra_sessions"] == 1


def test_claude_a_large_metadata_prefix_is_still_a_conversation(claude):
    """A real conversation can open past the first 256 KiB (DEF-PROV-322).

    A bridge or resumed session writes file-history snapshots before its first
    message: the live 225 MB transcript carries six of them, and its first user
    record sits at byte 265,252. A fixed head budget reads the conversation as
    metadata-only and hides it from the branch list and the extra count.
    """
    store, root = claude
    current, sibling, late = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": current, "cwd": PROJECT_PATH}, {"id": sibling, "cwd": PROJECT_PATH}],
    )
    snapshot = json.dumps(
        {"type": "file-history-snapshot", "data": "x" * (44 * 1024)}
    )
    prefix = "\n".join([snapshot] * 6) + "\n"
    assert len(prefix) > 262_144, "the prefix must exceed the old head budget"
    late_path = project_dir / f"{late}.jsonl"
    late_path.write_text(
        prefix + json.dumps({"type": "user", "cwd": PROJECT_PATH}) + "\n",
        encoding="utf-8",
    )
    touch(project_dir / f"{current}.jsonl", 0)
    touch(project_dir / f"{sibling}.jsonl", -600)
    touch(late_path, -300)

    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == current
    assert late in [b["session_id"] for b in listing["branches"]]
    assert store.list_sessions()[0]["extra_sessions"] == 2


def test_claude_extra_sessions_excludes_the_current_stub(claude):
    """A pinned metadata-only current must not cost a real sibling (DEF-PROV-323).

    ``extra_sessions`` is the conversations beyond the current one. Counting
    the files that pass the conversation filter and subtracting one silently
    subtracts a real conversation whenever the pinned current is itself a stub.
    """
    store, root = claude
    stub, first, second = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": first, "cwd": PROJECT_PATH}, {"id": second, "cwd": PROJECT_PATH}],
    )
    stub_path = project_dir / f"{stub}.jsonl"
    stub_path.write_text(
        "\n".join(
            json.dumps(record)
            for record in (
                {"type": "last-prompt", "lastPrompt": "hello"},
                {"type": "custom-title", "customTitle": "Stub"},
                {"type": "mode", "mode": "normal"},
                {"type": "cost-state", "totalCostUsd": 0},
            )
        )
        + "\n",
        encoding="utf-8",
    )
    # A switch made before the metadata filter could leave a stub pinned current.
    state.write_pin("claude", CLAUDE_ENCODED, stub)
    touch(project_dir / f"{first}.jsonl", 0)
    touch(project_dir / f"{second}.jsonl", -60)
    touch(stub_path, -120)

    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == stub
    assert {b["session_id"] for b in listing["branches"]} == {first, second}
    assert store.list_sessions()[0]["extra_sessions"] == 2


def test_claude_the_route_side_pin_outlives_recency(claude):
    store, root = claude
    first, second = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": first, "cwd": PROJECT_PATH}, {"id": second, "cwd": PROJECT_PATH}]
    )
    result = store.switch(CLAUDE_ENCODED, first)
    assert result == {"requested": first}
    # The route writes the pin once the store's switch returns (state writes
    # are loop-owned, DEF-99/DEF-101), so the fixture reproduces both halves -
    # the same split kimi's test below documents.
    state.write_pin("claude", CLAUDE_ENCODED, first)
    # The pin outlives recency: the other transcript being newer must not drag
    # the row back to it. The rival has to clear the switch's own stamp, or the
    # stamp alone would keep `first` current and the pin would prove nothing.
    touch(
        project_dir / f"{second}.jsonl",
        claude_provider.SWITCH_MTIME_LEAD_S + 60,
    )
    assert store.resolve_current(CLAUDE_ENCODED) == first
    assert store.switch(CLAUDE_ENCODED, new_uuid()) == {"error": "branch_not_found"}


def test_claude_switch_outranks_a_sibling_that_keeps_being_written(claude):
    """The panel, not recency, decides what `claude -c` resumes (DEF-PANE-176).

    `claude -c` resolves a project to its newest transcript by file mtime. The
    switch used to touch its target to "now", which any later append anywhere in
    the project overtook - and a sibling conversation open in a panel terminal
    appends constantly, so the panel's choice lost the lead within seconds.
    """
    store, root = claude
    chosen, rival = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": chosen, "cwd": PROJECT_PATH}, {"id": rival, "cwd": PROJECT_PATH}]
    )
    assert store.switch(CLAUDE_ENCODED, chosen) == {"requested": chosen}
    # The rival is written to AFTER the switch. An append can only ever stamp
    # "now", which is the whole reason the switch stamps ahead of now.
    touch(project_dir / f"{rival}.jsonl", 0)
    newest = max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    assert newest.stem == chosen


def test_claude_switch_never_reports_the_future_stamp_to_the_panel(claude):
    """The stamp is for `claude -c` only; the UI must still see real activity.

    A future ``file_mtime`` makes the row's age negative, so the panel's
    "recently active" rule - under a minute old - would latch its blue on for
    good. The transcript's own last record is what the panel reports instead,
    and it stays the answer after the stamp has aged into the past, where the
    mtime is no longer distinguishable from a real one.
    """
    store, root = claude
    chosen, rival = new_uuid(), new_uuid()
    stamp_iso = "2026-01-02T03:04:05.678Z"
    stamp_ms = 1767323045678
    project_dir = write_claude_tree(
        root,
        [
            {"id": chosen, "cwd": PROJECT_PATH, "timestamp": stamp_iso},
            {"id": rival, "cwd": PROJECT_PATH},
        ],
    )
    store.switch(CLAUDE_ENCODED, chosen)
    # The stamp really is in the future - without this the assertions below
    # would pass against a switch that never stamped at all.
    assert (project_dir / f"{chosen}.jsonl").stat().st_mtime > time.time()
    # The route writes the pin once the store's switch returns (DEF-99/DEF-101).
    state.write_pin("claude", CLAUDE_ENCODED, chosen)

    row = next(r for r in store.list_sessions() if r["session_id"] == chosen)
    assert row["file_mtime"] == stamp_ms

    # SWITCH_MTIME_LEAD_S later the stamp has aged into the past, where nothing
    # distinguishes it from an mtime a real append wrote. The record is still
    # the answer; reading the mtime here would report the switch as activity.
    touch(project_dir / f"{chosen}.jsonl", 0)
    row = next(r for r in store.list_sessions() if r["session_id"] == chosen)
    assert row["file_mtime"] == stamp_ms

    state.write_pin("claude", CLAUDE_ENCODED, rival)
    branch = next(
        b
        for b in store.list_branches(CLAUDE_ENCODED)["branches"]
        if b["session_id"] == chosen
    )
    assert branch["file_mtime"] == stamp_ms


def test_claude_new_conversation_takes_the_row_and_the_cli_together(claude):
    """Switch, then start a new conversation: BOTH must follow, not just the row.

    A launch that opens a new conversation clears the pin deliberately
    (core/routes.py) - the new one is meant to become current on its own. The
    stamp ``switch`` left behind is 30 days ahead, so until it is given back it
    outranks that new conversation for ``claude -c``, and the terminal keeps
    resuming the abandoned one while this panel shows the new one. Asserting
    only the panel side is what let that ship (docs/defects.md DEF-PANE-184),
    so the CLI's own rule - newest file mtime, nothing else - is asserted here
    beside it.
    """
    store, root = claude
    old, fresh = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": old, "cwd": PROJECT_PATH, "timestamp": "2026-01-02T03:04:05.678Z"}]
    )
    store.switch(CLAUDE_ENCODED, old)
    state.write_pin("claude", CLAUDE_ENCODED, old)
    write_claude_tree(
        root, [{"id": fresh, "cwd": PROJECT_PATH, "timestamp": _iso_ago(0)}]
    )

    def claude_c() -> str:
        """What the CLI would resume: the newest transcript by file mtime."""
        return max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime).stem

    # Before the release the stamp still speaks for the abandoned conversation.
    assert claude_c() == old

    # The route's own sequence for a launch that opens a new conversation.
    state.clear_pin("claude", CLAUDE_ENCODED)
    store.release_switch(CLAUDE_ENCODED)

    assert store.resolve_current(CLAUDE_ENCODED) == fresh
    assert claude_c() == fresh
    assert [b["session_id"] for b in store.list_branches(CLAUDE_ENCODED)["branches"]] == [
        old
    ]


def test_claude_picks_the_conversation_the_cli_would_pick(claude):
    """With no pin, the row and ``claude -c`` must name the SAME conversation.

    That is the whole point of the panel: what sits on top is what a terminal
    resumes. The CLI orders by file mtime and nothing else, so the selection
    scan has to order by it too. Ordering the scan by real activity instead
    reads better and is wrong here - a transcript's mtime runs ahead of its last
    turn whenever anything touched the file without adding one, which on a real
    store is the common case, not the exception (docs/defects.md DEF-PANE-184).
    The time each row REPORTS is still the honest one; only the choice is the
    CLI's.
    """
    store, root = claude
    touched, recent = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [
            # Last turn ten days ago, but the file was written a minute ago by
            # something that added no turn - a restore, a sync, a repair.
            {"id": touched, "cwd": PROJECT_PATH, "timestamp": _iso_ago(10 * 86400)},
            {"id": recent, "cwd": PROJECT_PATH, "timestamp": _iso_ago(2 * 86400)},
        ],
    )
    touch(project_dir / f"{touched}.jsonl", -60)
    touch(project_dir / f"{recent}.jsonl", -2 * 86400)
    state.clear_pin("claude", CLAUDE_ENCODED)

    cli_would_take = max(
        project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime
    ).stem
    assert cli_would_take == touched
    assert store.resolve_current(CLAUDE_ENCODED) == cli_would_take

    # ...and the row still tells the truth about when it last ran.
    row = next(r for r in store.list_sessions() if r["session_id"] == touched)
    assert row["file_mtime"] < (time.time() - 9 * 86400) * 1000


def test_claude_release_leaves_an_unstamped_transcript_alone(claude):
    """Only a future mtime is a stamp; a real one is not the store's to rewrite."""
    store, root = claude
    sid = new_uuid()
    project_dir = write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH}])
    path = project_dir / f"{sid}.jsonl"
    touch(path, -3600)
    before = path.stat().st_mtime

    store.release_switch(CLAUDE_ENCODED)
    assert path.stat().st_mtime == before


def test_claude_branches_are_ordered_by_the_time_they_report(claude):
    store, root = claude
    current, switched, recent = new_uuid(), new_uuid(), new_uuid()
    write_claude_tree(
        root,
        [
            {"id": current, "cwd": PROJECT_PATH, "timestamp": _iso_ago(0)},
            {
                "id": switched,
                "cwd": PROJECT_PATH,
                "timestamp": "2026-01-02T03:04:05.678Z",
            },
            {"id": recent, "cwd": PROJECT_PATH, "timestamp": _iso_ago(3600)},
        ],
    )
    state.write_pin("claude", CLAUDE_ENCODED, current)
    store.switch(CLAUDE_ENCODED, switched)
    branches = store.list_branches(CLAUDE_ENCODED)["branches"]
    assert [b["session_id"] for b in branches] == [recent, switched]


def test_claude_survives_a_transcript_timestamp_outside_the_epoch(claude):
    """One unusable timestamp costs its own row's precision, not the listing."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(
        root, [{"id": sid, "cwd": PROJECT_PATH, "timestamp": "0001-01-01T00:00:00"}]
    )
    assert [r["session_id"] for r in store.list_sessions()] == [sid]


def test_claude_ignores_the_file_mtime_its_own_index_records(claude):
    """The index's ``fileMtime`` is a file mtime, and the row reports activity.

    The two answer different questions, and the file's is always the later of
    them, so taking the larger handed every maintained index entry a raw mtime -
    including a switch's future stamp, whose negative age latches the panel's
    "recently active" blue on for good.
    """
    store, root = claude
    sid = new_uuid()
    stamp_iso, stamp_ms = "2026-01-02T03:04:05.678Z", 1767323045678
    project_dir = write_claude_tree(
        root, [{"id": sid, "cwd": PROJECT_PATH, "timestamp": stamp_iso}]
    )
    (project_dir / claude_provider.INDEX_FILENAME).write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "sessionId": sid,
                        "fileMtime": int((time.time() + claude_provider.SWITCH_MTIME_LEAD_S) * 1000),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    row = next(r for r in store.list_sessions() if r["session_id"] == sid)
    assert row["file_mtime"] == stamp_ms


def test_claude_delete_never_touches_the_current_conversation(claude):
    store, root = claude
    keep, drop = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": keep, "cwd": PROJECT_PATH}, {"id": drop, "cwd": PROJECT_PATH}]
    )
    # Age the rival: with no store-side pin (DEF-101), `resolve_current` here
    # rides on recency, and both transcripts are written in the same instant -
    # the switch's utime must be the unambiguous newest or glob order decides
    # which conversation the delete protects.
    touch(project_dir / f"{drop}.jsonl", -600)
    store.switch(CLAUDE_ENCODED, keep)
    # The ids that ACTUALLY went, so the core drops exactly those colours.
    assert store.delete_branches(CLAUDE_ENCODED, [keep, drop]) == [drop]
    assert store.project_session_ids(CLAUDE_ENCODED) == [keep]
    # An id already gone was removed by someone else, not a failure.
    assert store.delete_branches(CLAUDE_ENCODED, [drop]) == []


def test_claude_delete_removes_when_the_trash_refuses(claude, monkeypatch):
    """A filesystem with no usable trash must not turn a delete into a no-op.

    send2trash refusing the move used to leave the id out of the answer, so the
    panel reported zero removed and the conversation stayed. The delete now
    falls back to a permanent removal, and the id is answered as removed.
    """
    import send2trash

    store, root = claude
    keep, drop = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": keep, "cwd": PROJECT_PATH}, {"id": drop, "cwd": PROJECT_PATH}]
    )
    touch(project_dir / f"{drop}.jsonl", -600)
    store.switch(CLAUDE_ENCODED, keep)
    side_dir = project_dir / drop
    side_dir.mkdir()
    (side_dir / "agent.jsonl").write_text("{}", encoding="utf-8")

    def refuse(_path):
        raise OSError("no trash on this filesystem")

    monkeypatch.setattr(send2trash, "send2trash", refuse)

    assert store.delete_branches(CLAUDE_ENCODED, [drop], to_trash=True) == [drop]
    assert not (project_dir / f"{drop}.jsonl").exists()
    assert not side_dir.exists()


def test_claude_launch_argv(claude):
    store, _root = claude
    session_id = new_uuid()
    assert store.launch_argv("/bin/claude") == ["/bin/claude"]
    assert store.launch_argv("/bin/claude", session_id=session_id) == [
        "/bin/claude",
        "--resume",
        session_id,
    ]
    assert store.launch_argv("/bin/claude", new_session_id=session_id) == [
        "/bin/claude",
        "--session-id",
        session_id,
    ]
    assert "--dangerously-skip-permissions" in store.launch_argv(
        "/bin/claude", mode="dangerouslySkipPermissions"
    )


def stop_records(monkeypatch, succeeds: bool) -> list:
    """Stub the agent stop with one that succeeds or fails, and record its calls."""
    calls: list = []

    def stop(binary, short, session_id):
        calls.append((binary, short, session_id))
        return succeeds

    monkeypatch.setattr(claude_provider, "stop_bg_agent", stop)
    return calls


def test_claude_a_background_agent_is_stopped_and_its_conversation_resumed(
    claude, monkeypatch
):
    """An attach leaves the conversation with the agent however long the user
    works in that terminal, so the agent is stopped and the same id resumed
    there - with the launch mode, which a resume carries (DEF-PROV-272)."""
    store, _root = claude
    session_id = new_uuid()
    short = session_id[:8]
    monkeypatch.setattr(claude_provider, "bg_agents", lambda _b=None: {session_id: short})
    calls = stop_records(monkeypatch, succeeds=True)

    argv = store.launch_argv(
        "/bin/claude", session_id=session_id, mode="dangerouslySkipPermissions"
    )
    assert argv == [
        "/bin/claude",
        "--resume",
        session_id,
        "--dangerously-skip-permissions",
    ]
    assert calls == [("/bin/claude", short, session_id)]


def test_claude_a_failed_stop_attaches_with_no_mode_and_no_name(claude, monkeypatch):
    """A conversation whose agent could not be stopped refuses ``--resume``, so
    it is still reached through the agent. ``claude attach`` answers an extra
    argument with a warning it prints into the user's terminal, and the running
    agent already owns its permission mode."""
    store, _root = claude
    session_id = new_uuid()
    short = session_id[:8]
    monkeypatch.setattr(claude_provider, "bg_agents", lambda _b=None: {session_id: short})
    stop_records(monkeypatch, succeeds=False)

    argv = store.launch_argv(
        "/bin/claude",
        session_id=session_id,
        mode="dangerouslySkipPermissions",
    )
    assert argv == ["/bin/claude", "attach", short]
    assert "--dangerously-skip-permissions" not in argv


def test_claude_the_launch_verb_is_read_at_launch_time_not_carried_from_the_panel(
    claude, monkeypatch
):
    """The same conversation id stops an agent only while one holds it.

    The panel polls every 30s, so an answer read in the browser can be wrong by
    the time the launch lands; the decision therefore lives in the store and is
    taken from a roster read at that moment (acc-crit "Launch verb resolved
    server-side").
    """
    store, _root = claude
    session_id = new_uuid()
    short = session_id[:8]
    calls = stop_records(monkeypatch, succeeds=True)

    live = {session_id: short}
    monkeypatch.setattr(claude_provider, "bg_agents", lambda _b=None: live)
    assert store.launch_argv("/bin/claude", session_id=session_id)[1] == "--resume"
    assert len(calls) == 1

    # The agent finished between one launch and the next; nothing about the
    # request changed.
    live.clear()
    assert store.launch_argv("/bin/claude", session_id=session_id)[1] == "--resume"
    assert len(calls) == 1


def fake_claude_stop(tmp_path, record):
    """A ``claude`` that obeys ``stop abcd1234`` only on a terminal.

    The real CLI, measured on 2.1.283, turns ``stop <id>`` without a TTY into a
    new conversation with the prompt "stop" and leaves the agent running; the
    fake exits 3 instead, and on a terminal removes the worker's record the way
    a clean stop does.
    """
    binary = tmp_path / "claude"
    binary.write_text(
        "#!/bin/sh\n"
        "[ -t 0 ] && [ -t 1 ] || exit 3\n"
        '[ "$1" = stop ] && [ "$2" = abcd1234 ] || exit 4\n'
        f"rm -f '{record}'\n"
        "exit 0\n"
    )
    binary.chmod(0o755)
    return str(binary)


def worker_record(claude_root, session_id):
    """A live worker's record for ``session_id``, under this test's pid."""
    sessions = claude_root / claude_provider.SESSIONS_DIRNAME
    sessions.mkdir(parents=True, exist_ok=True)
    record = sessions / f"{os.getpid()}.json"
    record.write_text(json.dumps({"pid": os.getpid(), "sessionId": session_id}))
    return record


def test_claude_stop_bg_agent_runs_the_stop_on_a_terminal(claude, tmp_path, monkeypatch):
    """Without a TTY the CLI never sees the subcommand, so the stop would
    silently leave the agent running and start a conversation instead."""
    _store, root = claude
    session_id = new_uuid()
    record = worker_record(root, session_id)
    binary = fake_claude_stop(tmp_path, record)
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", (0.0, {session_id: "abcd1234"}))

    assert REAL_STOP_BG_AGENT(binary, "abcd1234", session_id) is True
    assert not record.exists()
    # The next menu fetch reads a fresh roster rather than the stopped agent.
    assert claude_provider._bg_agents_cache is None


def test_claude_stop_bg_agent_fails_while_a_live_worker_still_holds_it(
    claude, tmp_path, monkeypatch
):
    """An exit code of 0 is not enough: a record naming a live process is what
    makes ``--resume`` refuse the conversation, so that is what is read."""
    _store, root = claude
    session_id = new_uuid()
    record = worker_record(root, session_id)
    binary = fake_claude_stop(tmp_path, tmp_path / "not-the-record")

    assert REAL_STOP_BG_AGENT(binary, "abcd1234", session_id) is False
    assert record.exists()


def test_claude_an_attach_cmdline_is_recognised_only_in_its_exact_shape(claude):
    """``attach`` must be the first positional and the id must look like one,
    so a prompt that merely contains the word is never mistaken for a client."""
    parse = claude_provider._parse_attach_id
    assert parse(cmdline("claude", "attach", "abcd1234")) == "abcd1234"
    # A prompt carrying the word.
    assert parse(cmdline("claude", "-p", "attach", "abcd1234")) is None
    # An argument that is not id-shaped.
    assert parse(cmdline("claude", "attach", "my notes")) is None
    assert parse(cmdline("claude", "attach")) is None
    assert parse(cmdline("claude")) is None


def test_claude_parse_session_id_prefers_the_fork(claude):
    store, _root = claude
    parent, fork = new_uuid(), new_uuid()
    assert (
        store.parse_session_id(
            cmdline("claude", "--resume", parent, "--fork-session", "--session-id", fork)
        )
        == fork
    )
    assert store.parse_session_id(cmdline("claude", f"--resume={parent}")) == parent
    assert store.parse_session_id(cmdline("claude")) is None
    # A flag with its value missing must not swallow the next flag as an id.
    assert store.parse_session_id(cmdline("claude", "--resume", "--verbose")) is None


def test_claude_default_colour_reads_the_conversation_not_the_row(claude):
    store, root = claude
    plain, coloured = new_uuid(), new_uuid()
    write_claude_tree(
        root,
        [
            {"id": plain, "cwd": PROJECT_PATH},
            {"id": coloured, "cwd": PROJECT_PATH, "colour": "green"},
        ],
    )
    assert store.default_colour(coloured) == "mint"
    assert store.default_colour(plain) is None
    assert store.default_colour("../escape") is None


# -------------------------------------------------------------------- codex


@pytest.fixture
def codex(scratch_stores, monkeypatch):
    # The live-process dot scans /proc for a running codex; a developer's own
    # session must not decide a test's outcome.
    monkeypatch.setattr(codex_provider, "live_cwds", lambda: set())
    store = CodexStore()
    store.provider_id = "codex"
    return store, scratch_stores / "codex"


def test_codex_reads_the_newest_state_generation(codex, scratch_stores):
    store, root = codex
    old_thread, new_thread = new_uuid(), new_uuid()
    write_codex_db(root, [{"id": new_thread, "name": "Current", "recency_ms": 5000}])
    # An abandoned older generation must never win.
    (root / "state_4.sqlite").write_bytes(b"")
    assert codex_provider.state_db_path(root).name == "state_5.sqlite"
    rows = store.list_sessions()
    assert [row["session_id"] for row in rows] == [new_thread]
    assert rows[0]["encoded_path"] == PROJECT_PATH
    assert (rows[0]["name"], rows[0]["name_source"]) == ("Current", "session")
    assert old_thread not in [row["session_id"] for row in rows]


def test_codex_hides_archived_and_subagent_threads(codex):
    store, root = codex
    visible, archived, sub = new_uuid(), new_uuid(), new_uuid()
    write_codex_db(
        root,
        [
            {"id": visible, "recency_ms": 3000},
            {"id": archived, "archived": True, "recency_ms": 4000},
            {"id": sub, "source": "sub_agent", "recency_ms": 5000},
        ],
    )
    assert [row["session_id"] for row in store.list_sessions()] == [visible]


def test_codex_husks_are_enumerable_but_never_current(codex):
    """A thread with no turns yet must be forkable-watchable, not the row."""
    store, root = codex
    real, husk = new_uuid(), new_uuid()
    write_codex_db(
        root,
        [
            {"id": real, "preview": "hello", "recency_ms": 1000},
            {"id": husk, "has_user_event": False, "recency_ms": 9000},
        ],
    )
    rows = store.list_sessions()
    assert [row["session_id"] for row in rows] == [real]
    listing = store.list_branches(PROJECT_PATH)
    assert listing["current"] == real
    assert [b["session_id"] for b in listing["branches"]] == [husk]


def test_codex_marks_only_the_projects_a_codex_process_is_running_in(
    codex, monkeypatch
):
    """The activity dot answers "running right now", not "has a thread".

    Codex keeps no per-pid session record, so the working directories of the
    live ``codex`` processes are the whole signal (acc-crit "Live activity
    indicator").
    """
    store, root = codex
    write_codex_db(root, [{"id": new_uuid(), "preview": "hello"}])

    monkeypatch.setattr(codex_provider, "live_cwds", lambda: set())
    assert [row["live"] for row in store.list_sessions()] == [False]

    monkeypatch.setattr(codex_provider, "live_cwds", lambda: {PROJECT_PATH})
    assert [row["live"] for row in store.list_sessions()] == [True]

    # A codex running somewhere else is not this project's activity.
    monkeypatch.setattr(codex_provider, "live_cwds", lambda: {"/srv/other"})
    assert [row["live"] for row in store.list_sessions()] == [False]


def test_codex_falls_back_to_the_rollout_scan(codex):
    """An unreadable index degrades to a disk scan, never to an empty panel."""
    store, root = codex
    thread = new_uuid()
    rollout = root / "sessions" / "2026" / "08" / "07"
    rollout.mkdir(parents=True)
    (rollout / f"rollout-2026-08-07T10-00-00-{thread}.jsonl").write_text(
        json.dumps({"payload": {"id": thread, "cwd": PROJECT_PATH}}) + "\n",
        encoding="utf-8",
    )
    (root / "state_5.sqlite").write_bytes(b"not a database")
    assert [row["session_id"] for row in store.list_sessions()] == [thread]


def test_codex_switch_answers_without_writing(codex):
    store, root = codex
    current, other = new_uuid(), new_uuid()
    write_codex_db(
        root,
        [
            {"id": current, "preview": "a", "recency_ms": 9000},
            {"id": other, "preview": "b", "recency_ms": 1000},
        ],
    )
    assert store.switch(PROJECT_PATH, other) == {"requested": other}
    assert store.switch(PROJECT_PATH, new_uuid()) == {"error": "branch_not_found"}
    # Not a thread id at all - refused before it can reach an argv.
    assert store.switch(PROJECT_PATH, "--all") is None


def test_codex_launch_argv(codex):
    store, _root = codex
    thread = new_uuid()
    assert store.launch_argv("/bin/codex") == ["/bin/codex"]
    assert store.launch_argv("/bin/codex", session_id=thread) == [
        "/bin/codex",
        "resume",
        thread,
    ]
    assert store.launch_argv(
        "/bin/codex", mode="dangerouslyBypassApprovalsAndSandbox"
    ) == ["/bin/codex", "--dangerously-bypass-approvals-and-sandbox"]
    # A tampered id never becomes an argument.
    assert store.launch_argv("/bin/codex", session_id="--all") == ["/bin/codex"]


def test_codex_parse_session_id(codex):
    store, _root = codex
    thread = new_uuid()
    assert store.parse_session_id(cmdline("codex", "resume", thread)) == thread
    assert (
        store.parse_session_id(cmdline("codex", "resume", "-C", "/tmp", thread))
        == thread
    )
    # A fork argv names the parent, not what the terminal ends up running.
    assert store.parse_session_id(cmdline("codex", "fork", thread)) is None
    assert store.parse_session_id(cmdline("codex")) is None


# --------------------------------------------------------------------- kimi


KIMI_WD = "wd-7788"


@pytest.fixture
def kimi(scratch_stores):
    store = KimiStore(scratch_stores / "kimi")
    # What the registry binds at discovery.
    store.provider_id = "kimi"
    store.session_id_prefix = kimi_provider.DESCRIPTOR.session_id_prefix
    return store, scratch_stores / "kimi"


def test_kimi_lists_registered_workspaces_only(kimi, scratch_stores):
    store, root = kimi
    session = f"session_{new_uuid()}"
    write_kimi_tree(
        root,
        KIMI_WD,
        [{"id": session, "title": "Ported panel", "custom_title": True, "messages": 4}],
    )
    # A tombstoned workspace keeps its directory but must not produce a row.
    (root / "sessions" / "wd-deleted").mkdir(parents=True)
    rows = store.list_sessions()
    assert len(rows) == 1
    row = rows[0]
    assert row["encoded_path"] == KIMI_WD
    assert row["session_id"] == session
    assert (row["name"], row["name_source"]) == ("Ported panel", "session")
    assert row["message_count"] == 4


def test_kimi_auto_title_does_not_beat_the_folder_name(kimi):
    store, root = kimi
    session = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": session, "title": "auto summary"}])
    row = store.list_sessions()[0]
    assert (row["name"], row["name_source"]) == ("demo", "basename")


def test_kimi_fork_copies_the_directory_and_appends_the_index(kimi):
    store, root = kimi
    parent = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": parent, "title": "Parent", "messages": 2}])
    new_id = store.fork(KIMI_WD, parent, "Branch")
    assert new_id and new_id != parent
    copied = root / "sessions" / KIMI_WD / new_id
    assert copied.is_dir()
    state = json.loads((copied / "state.json").read_text(encoding="utf-8"))
    assert state["title"] == "Branch"
    assert state["isCustomTitle"] is True
    assert state["workDir"] == PROJECT_PATH
    # The copy carries the conversation, so its transcript comes along.
    assert (copied / "agents" / "main" / "wire.jsonl").read_text().count("\n") == 2
    index = (root / "session_index.jsonl").read_text(encoding="utf-8")
    assert new_id in index
    assert store.fork(KIMI_WD, "session_not-a-uuid") is None


def test_kimi_fork_default_title_names_its_parent(kimi):
    store, root = kimi
    parent = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": parent, "title": "Parent"}])
    new_id = store.fork(KIMI_WD, parent)
    state = json.loads(
        (root / "sessions" / KIMI_WD / new_id / "state.json").read_text("utf-8")
    )
    assert state["title"] == "Fork of Parent"


def test_kimi_delete_keeps_the_current_and_prunes_the_index(kimi):
    store, root = kimi
    keep = f"session_{new_uuid()}"
    drop = f"session_{new_uuid()}"
    write_kimi_tree(
        root,
        KIMI_WD,
        [
            {"id": keep, "updated": "2026-08-02T10:00:00.000Z"},
            {"id": drop, "updated": "2026-08-01T10:00:00.000Z"},
        ],
    )
    touch(root / "sessions" / KIMI_WD / keep / "state.json", 0)
    touch(root / "sessions" / KIMI_WD / drop / "state.json", -600)
    assert store.delete_branches(KIMI_WD, [keep, drop]) == [drop]
    assert store.resolve_current(KIMI_WD) == keep
    assert drop not in (root / "session_index.jsonl").read_text(encoding="utf-8")


def test_kimi_pin_outlives_recency(kimi):
    """Work continuing in another conversation must not drag the row back."""
    store, root = kimi
    pinned = f"session_{new_uuid()}"
    busier = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": pinned}, {"id": busier}])
    touch(root / "sessions" / KIMI_WD / pinned / "state.json", -600)
    touch(root / "sessions" / KIMI_WD / busier / "state.json", 0)
    assert store.resolve_current(KIMI_WD) == busier

    # The route writes the pin once the store's switch returns, so the fixture
    # reproduces both halves.
    store.switch(KIMI_WD, pinned)
    state.write_pin("kimi", KIMI_WD, pinned)
    assert state.read_pin("kimi", KIMI_WD) == pinned
    # The other conversation is worked in again and overtakes on mtime.
    touch(root / "sessions" / KIMI_WD / busier / "state.json", 60)
    assert store.resolve_current(KIMI_WD) == pinned


def test_kimi_launch_argv_and_argv_read_back(kimi):
    store, _root = kimi
    session = f"session_{new_uuid()}"
    assert store.launch_argv("/bin/kimi") == ["/bin/kimi"]
    assert store.launch_argv("/bin/kimi", session_id=session) == [
        "/bin/kimi",
        "-S",
        session,
    ]
    assert store.launch_argv("/bin/kimi", mode="yoloMode") == ["/bin/kimi", "--yolo"]
    # The two directions must agree or terminal reuse degrades to duplicates.
    assert store.parse_session_id(cmdline(*store.launch_argv("kimi", session_id=session)))
    assert kimi_resume_id(cmdline("kimi", "-S", session)) == session
    assert kimi_resume_id(cmdline("kimi", "-c")) is None
    assert normalize_session_id(session[8:]) == session
    assert normalize_session_id("nonsense") is None


def test_kimi_derived_colour_is_stable_and_in_vocabulary(kimi):
    session = f"session_{new_uuid()}"
    colour = derived_colour(session)
    assert colour in ("rose", "peach", "lemon", "mint", "sky", "lavender")
    assert derived_colour(session) == colour
    # Bound to the SAME literals Jest pins for the TypeScript hash
    # (src/__tests__/colour.spec.ts). Both runtimes hash the same string over
    # the same ordered six-colour vocabulary, and nothing else forces them to
    # agree: reorder either list and a fork inherits the server's colour while
    # the tab is immediately repainted the frontend's, one visible flip per
    # fork, with every test still green.
    assert derived_colour("session_demo") == "peach"
    assert derived_colour("11111111-1111-4111-8111-111111111111") == "peach"
    assert derived_colour("22222222-2222-4222-8222-222222222222") == "lavender"
    assert kimi[0].default_colour(session) == colour


# ------------------------------------------------------------------- gemini


GEMINI_SHORT_ID = "demo-4c5d"


@pytest.fixture
def gemini(scratch_stores):
    store = GeminiStore()
    store.provider_id = "gemini"
    return store, scratch_stores / "home" / ".gemini"


def test_gemini_scans_the_registry_and_chat_files(gemini):
    store, root = gemini
    session = new_uuid()
    write_gemini_tree(root, GEMINI_SHORT_ID, [{"id": session, "messages": 4}])
    rows = store.list_sessions()
    assert len(rows) == 1
    row = rows[0]
    assert row["encoded_path"] == GEMINI_SHORT_ID
    assert row["session_id"] == session
    assert row["message_count"] == 4
    # The first prompt is read for the BRANCH label, not put on the row - no
    # client reads it there.
    assert store.list_branches(GEMINI_SHORT_ID) is not None


def test_gemini_a_project_in_both_the_registry_and_the_markers_yields_one_row(
    gemini,
):
    """Migration listing, without duplicates.

    While the CLI re-points a slug it drops the registry entry and re-claims the
    slug from the ``.project_root`` markers, so for a moment a project owns a
    directory the registry has forgotten. Both maps are read and both are keyed
    by PROJECT ROOT, which is what makes a project present in both one row
    rather than two (acc-crit "Edge: registry migration").
    """
    store, root = gemini
    write_gemini_tree(root, GEMINI_SHORT_ID, [{"id": new_uuid()}])

    # Present in the registry and in the marker, the ordinary steady state.
    rows = store.list_sessions()
    assert [row["encoded_path"] for row in rows] == [GEMINI_SHORT_ID]

    # Mid-migration: the registry entry is gone, the marker still names the
    # project. The row must survive rather than vanish from the panel.
    (root / "projects.json").write_text(
        json.dumps({"projects": {}}), encoding="utf-8"
    )
    rows = store.list_sessions()
    assert [row["encoded_path"] for row in rows] == [GEMINI_SHORT_ID]


def test_gemini_a_repointed_slug_is_listed_where_the_registry_says(gemini):
    """The registry wins over a stale marker, and neither is listed twice.

    The old slug is deliberately the one that sorts LAST, so it is the marker
    map's surviving entry for this project: with the precedence reversed the
    stale directory would be the row, which is what this asserts against. An
    old slug sorting first would leave both orders agreeing and the assertion
    unable to fail.
    """
    store, root = gemini
    stale = "demo-9f9f"
    current = "demo-4c5d"
    write_gemini_tree(root, stale, [{"id": new_uuid()}])
    # The second call re-points the registry at `current` and leaves the stale
    # directory's `.project_root` marker naming the same project.
    write_gemini_tree(root, current, [{"id": new_uuid()}])

    rows = store.list_sessions()
    assert [row["encoded_path"] for row in rows] == [current]


def test_gemini_lists_without_the_cli(gemini, monkeypatch):
    """A binary with no auth configured still fills the panel.

    The listing is a disk scan of ``~/.gemini``; the auth error belongs inside
    the launched terminal, not in an empty panel. Both ways of reaching the CLI
    are made to fail loudly, so a listing that ever grows one reddens here
    (acc-crit "Edge: unauthenticated CLI").
    """
    store, root = gemini
    session = new_uuid()
    write_gemini_tree(root, GEMINI_SHORT_ID, [{"id": session, "messages": 2}])

    def _no_cli(*args, **kwargs):
        raise AssertionError("the listing must not run the gemini CLI")

    monkeypatch.setattr(subprocess, "run", _no_cli)
    monkeypatch.setattr(subprocess, "check_output", _no_cli)
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    rows = store.list_sessions()
    assert [row["session_id"] for row in rows] == [session]
    assert store.list_branches(GEMINI_SHORT_ID)["total"] == 1


def test_gemini_skips_subagent_transcripts(gemini):
    store, root = gemini
    real, sub = new_uuid(), new_uuid()
    write_gemini_tree(
        root,
        GEMINI_SHORT_ID,
        [{"id": real, "summary": "Main"}, {"id": sub, "kind": "subagent"}],
    )
    listing = store.list_branches(GEMINI_SHORT_ID)
    assert listing["total"] == 1
    assert listing["current"] == real


def test_gemini_fork_rewrites_every_metadata_record(gemini):
    store, root = gemini
    parent = new_uuid()
    chats = write_gemini_tree(
        root, GEMINI_SHORT_ID, [{"id": parent, "summary": "Parent", "messages": 2}]
    )
    # A later `$set` re-sends the id, so stamping the head alone would leave the
    # parent's id in the copy.
    source = next(chats.iterdir())
    with source.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"$set": {"sessionId": parent, "summary": "Parent"}}) + "\n")

    new_id = store.fork(GEMINI_SHORT_ID, parent, "Branch")
    assert new_id and new_id != parent
    copy = next(p for p in chats.iterdir() if new_id[:8] in p.name)
    text = copy.read_text(encoding="utf-8")
    assert parent not in text
    assert text.count(new_id) == 2
    assert '"summary":"Branch"' in text
    listing = store.list_branches(GEMINI_SHORT_ID)
    assert {b["session_id"] for b in listing["branches"]} | {listing["current"]} == {
        parent,
        new_id,
    }


def test_gemini_fork_copies_a_record_carrying_a_line_separator_untouched(gemini):
    """A raw U+2028 and non-ASCII text survive the copy byte for byte.

    ``str.splitlines()`` breaks on U+2028, U+2029 and U+0085 - which a Node
    CLI's ``JSON.stringify`` writes unescaped - and ``ensure_ascii`` at its
    default rewrites every non-ASCII character, so either one re-authors the
    file the fork docstring says is copied through untouched.
    """
    store, root = gemini
    parent = new_uuid()
    chats = write_gemini_tree(
        root, GEMINI_SHORT_ID, [{"id": parent, "summary": "Parent", "messages": 2}]
    )
    source = next(chats.iterdir())
    lines = source.read_text(encoding="utf-8").split("\n")
    content = "line one\u2028line two za\u017c\u00f3\u0142\u0107"
    lines[1] = json.dumps(
        {"type": "user", "content": content},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    source.write_text("\n".join(lines), encoding="utf-8")
    before = [line for line in source.read_bytes().split(b"\n") if line.strip()]

    new_id = store.fork(GEMINI_SHORT_ID, parent, "Branch")
    assert new_id
    copy = next(p for p in chats.iterdir() if new_id[:8] in p.name)
    raw = copy.read_bytes()
    after = [line for line in raw.split(b"\n") if line.strip()]
    assert len(after) == len(before)
    for line in after:
        json.loads(line)
    assert "\u2028".encode() in raw and b"\\u2028" not in raw
    assert "za\u017c\u00f3\u0142\u0107".encode() in raw and b"\\u017c" not in raw

    # The legacy single-object shape is not written by ``write_gemini_tree``,
    # so its own re-encode is pinned with a direct call.
    legacy = gemini_provider.stamp_fork(
        json.dumps(
            {
                "sessionId": parent,
                "summary": "podsumowanie",
                "startTime": "x",
                "lastUpdated": "y",
                "messages": [{"type": "user", "content": "za\u017c\u00f3\u0142\u0107"}],
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ),
        new_uuid(),
        "Fork",
    )
    assert legacy is not None
    assert "\\u" not in legacy


def test_gemini_lists_a_chat_whose_metadata_record_carries_a_line_separator(gemini):
    """A separator inside the METADATA record hides the whole conversation.

    Split on it, the record shreds into fragments, ``_parse_chat`` never sees
    ``sessionId`` and the conversation is absent from the listing - a read-only
    path, not the fork file.
    """
    store, root = gemini
    parent = new_uuid()
    chats = write_gemini_tree(
        root, GEMINI_SHORT_ID, [{"id": parent, "summary": "Parent", "messages": 2}]
    )
    source = next(chats.iterdir())
    lines = source.read_text(encoding="utf-8").split("\n")
    meta = json.loads(lines[0])
    meta["summary"] = "parent\u2028chat"
    lines[0] = json.dumps(meta, separators=(",", ":"), ensure_ascii=False)
    source.write_text("\n".join(lines), encoding="utf-8")

    listing = store.list_branches(GEMINI_SHORT_ID)
    assert listing is not None
    seen = {b["session_id"] for b in listing["branches"]} | {listing["current"]}
    assert parent in seen
    assert store.fork(GEMINI_SHORT_ID, parent, "Branch") is not None


def test_gemini_fork_declines_a_record_that_cannot_be_encoded(gemini):
    """A lone surrogate survives ``json.loads`` and fails only at the write,
    where it raises ``UnicodeEncodeError`` - a ``ValueError``, not an
    ``OSError``. The store method the route awaits bare must not be the thing
    that raises, and no zero-byte orphan may be left in the chats dir."""
    store, root = gemini
    parent = new_uuid()
    chats = write_gemini_tree(
        root, GEMINI_SHORT_ID, [{"id": parent, "summary": "Parent"}]
    )
    source = next(chats.iterdir())
    with source.open("a", encoding="utf-8") as fh:
        fh.write('{"type":"user","content":"bad \\ud800 here","id":"m1"}\n')
    before = sorted(p.name for p in chats.iterdir())

    assert store.fork(GEMINI_SHORT_ID, parent, "Branch") is None
    assert sorted(p.name for p in chats.iterdir()) == before


def _gemini_064_chat(chats_dir, session, *, prompt="list the files", summary=None):
    """A chat file in the shape gemini-cli 0.64.0 writes, with made-up text.

    The header, then the CLI's ``<session_context>`` user record, then one
    prompt whose answer calls a tool: the calling gemini message is written
    twice under one id, the second time with ``toolCalls`` - six message
    lines, five messages.
    """
    stamp = "2026-10-19T17:58:13.367Z"
    tokens = {
        "input": 10, "output": 2, "cached": 0, "thoughts": 3, "tool": 0, "total": 15
    }
    response = {"id": "glob__call_1", "name": "glob", "response": {"output": "a.txt"}}
    call = {
        "id": "glob__call_1",
        "name": "glob",
        "args": {"pattern": "*"},
        "status": "success",
        "timestamp": stamp,
        "result": [{"functionResponse": response}],
        "resultDisplay": "Found 1 matching file",
        "description": "*",
        "displayName": "FindFiles",
        "renderOutputAsMarkdown": True,
    }

    def message(kind, content, **extra):
        return {
            "id": extra.pop("id", None) or new_uuid(),
            "timestamp": stamp,
            "type": kind,
            "content": content,
            **extra,
        }

    def answer(content, **extra):
        return message(
            "gemini", content, tokens=tokens, model="gemini-3.8-flash", **extra
        )

    updated = {"$set": {"lastUpdated": stamp}}
    context = "<session_context>\nThis is the Gemini CLI.\n</session_context>"
    records = [
        {
            "sessionId": session,
            "projectHash": "ab" * 32,
            "startTime": stamp,
            "lastUpdated": stamp,
            "kind": "main",
        },
        message("user", [{"text": context}], id="c0ffee" * 5 + "00"),
        updated,
    ]
    if prompt is not None:
        thought = {"subject": "Listing", "description": "Find files.", "timestamp": stamp}
        calling = answer("", thoughts=[thought])
        records += [
            message("user", [{"text": prompt}]),
            updated,
            calling,
            updated,
            {**calling, "toolCalls": [call]},
            message("user", [{"functionResponse": response}]),
            updated,
            answer("One file: a.txt", thoughts=[]),
            updated,
        ]
    if summary is not None:
        records.append({"$set": {"summary": summary, "memoryScratchpad": {}}})
    path = chats_dir / f"session-2026-10-19T17-58-{session[:8]}.jsonl"
    path.write_text(
        "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records),
        encoding="utf-8",
    )
    return path


def test_gemini_counts_a_same_id_rewrite_once(gemini):
    """A record under an id already seen replaces the earlier one.

    The CLI writes a gemini message that calls tools twice under one id, so a
    count by line reads every tool turn as two messages - 17 for the CLI's 13
    on a real four-tool chat (DEF-PROV-330-RESUME-COPY).
    """
    store, root = gemini
    session = new_uuid()
    chats = write_gemini_tree(root, GEMINI_SHORT_ID, [])
    path = _gemini_064_chat(chats, session)
    assert store.list_sessions()[0]["message_count"] == 5

    # A ``$set`` re-sending the message list replaces everything before it,
    # and a later rewrite of an id in that list still adds nothing.
    kept = {"id": new_uuid(), "timestamp": "t", "type": "user", "content": [{"text": "again"}]}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"$set": {"messages": [kept]}}, separators=(",", ":")) + "\n")
        fh.write(json.dumps(kept, separators=(",", ":")) + "\n")
    assert store.list_sessions()[0]["message_count"] == 1


def test_gemini_branch_label_skips_the_session_context_record(gemini):
    """The CLI opens every chat with a ``<session_context>`` user record, which
    is context, not a prompt: an unsummarised conversation is labelled by the
    first prompt the user typed, and by its short id when there is none."""
    store, root = gemini
    current, typed, empty = new_uuid(), new_uuid(), new_uuid()
    chats = write_gemini_tree(root, GEMINI_SHORT_ID, [])
    touch(_gemini_064_chat(chats, current, summary="Current"), 0)
    touch(_gemini_064_chat(chats, typed, prompt="rename the module"), -60)
    touch(_gemini_064_chat(chats, empty, prompt=None), -120)

    labels = {b["session_id"]: b["label"] for b in store.list_branches(GEMINI_SHORT_ID)["branches"]}
    assert labels == {typed: "rename the module", empty: empty[:8]}


def test_gemini_lists_a_chat_before_its_first_prompt(gemini):
    """gemini-cli 0.64.0 writes a chat's header record at startup, before the
    first prompt. That chat is the folder's newest row, so a row or tile click
    names the session the open terminal's ``--session-id`` carries and the
    panel focuses that terminal instead of opening a second one
    (DEF-PROV-334-NO-ROW)."""
    store, root = gemini
    older, newer = new_uuid(), new_uuid()
    chats = write_gemini_tree(root, GEMINI_SHORT_ID, [])
    touch(_gemini_064_chat(chats, older, prompt="rename the module"), -60)
    header = {
        "sessionId": newer,
        "projectHash": "ab" * 32,
        "startTime": "2026-10-19T18:00:00.000Z",
        "lastUpdated": "2026-10-19T18:00:00.000Z",
        "kind": "main",
    }
    path = chats / f"session-2026-10-19T18-00-{newer[:8]}.jsonl"
    path.write_text(json.dumps(header, separators=(",", ":")) + "\n", encoding="utf-8")
    touch(path, 0)

    assert [row["session_id"] for row in store.list_sessions()] == [newer]


def test_gemini_fork_then_resume_runs_the_copy_in_place(gemini):
    """A fork is resumed like any row, by its own id: the CLI's ``--resume``
    lookup reads the copy as an ordinary conversation, which needs the
    source's ``projectHash`` and messages carried over."""
    store, root = gemini
    parent = new_uuid()
    chats = write_gemini_tree(root, GEMINI_SHORT_ID, [])
    _gemini_064_chat(chats, parent, summary="Parent")

    child = store.fork(GEMINI_SHORT_ID, parent)
    assert child and child != parent
    copy = next(p for p in chats.iterdir() if child[:8] in p.name)
    head = json.loads(copy.read_text(encoding="utf-8").split("\n", 1)[0])
    assert head["sessionId"] == child and head["projectHash"] == "ab" * 32
    assert gemini_provider.read_chat_meta(copy)["message_count"] == 5

    argv = store.launch_argv("/bin/gemini", session_id=child)
    assert argv == ["/bin/gemini", "--resume", child]
    assert store.parse_session_id(cmdline(*argv)) == child


def test_gemini_launch_argv_resumes_in_place_by_id_never_by_session_file(gemini):
    """Resume names the conversation by its full id, never by its file.

    gemini-cli 0.64.0 matches a full id before it reads ``--resume`` as a
    listing index and goes on writing that conversation's file, while
    ``--session-file`` imports the chat as a new conversation under an id the
    CLI mints (docs/defects.md DEF-PROV-330-RESUME-COPY, acc-crit "Gemini /
    Resume").
    """
    store, root = gemini
    session = new_uuid()
    chats = write_gemini_tree(root, GEMINI_SHORT_ID, [{"id": session}])
    chat_file = next(p for p in chats.iterdir() if session[:8] in p.name)

    argv = store.launch_argv("/bin/gemini", session_id=session)
    assert argv == ["/bin/gemini", "--resume", session]
    assert "--session-file" not in argv

    # A conversation whose file is gone REFUSES the launch: a bare ``gemini``
    # would open a brand-new conversation in the clicked row's place, which
    # reads as the resume that was asked for. The route turns this into the
    # 404 the panel already renders.
    chat_file.unlink()
    with pytest.raises(SessionNotFound):
        store.launch_argv("/bin/gemini", session_id=session)


def test_gemini_launch_argv_starts_and_modes(gemini):
    store, _root = gemini
    session = new_uuid()
    assert store.launch_argv("/bin/gemini", new_session_id=session) == [
        "/bin/gemini",
        "--session-id",
        session,
    ]
    assert store.launch_argv("/bin/gemini", mode="yoloMode") == [
        "/bin/gemini",
        "--yolo",
    ]
    # The approval ladder is gone (DEF-111): an old `approvalMode` token a
    # stale client could still send is ignored, never passed to the CLI.
    assert store.launch_argv("/bin/gemini", mode="approvalMode=plan") == [
        "/bin/gemini"
    ]


def test_gemini_parse_session_id_never_claims_a_session_file_copy(gemini):
    """The terminal is claimed for the id that receives its turns: the resume
    this extension spawns reads back as that id, and a ``--session-file``
    process - running an imported copy under an id the CLI minted - is never
    claimed for the conversation it was imported from."""
    store, root = gemini
    session = new_uuid()
    chats = write_gemini_tree(root, GEMINI_SHORT_ID, [{"id": session}])
    chat_file = next(p for p in chats.iterdir() if session[:8] in p.name)
    argv = store.launch_argv("/bin/gemini", session_id=session)
    assert store.parse_session_id(cmdline(*argv)) == session
    assert (
        store.parse_session_id(cmdline("gemini", "--session-file", str(chat_file)))
        is None
    )


def test_gemini_parse_session_id_ignores_the_positional_forms(gemini):
    store, _root = gemini
    session = new_uuid()
    assert store.parse_session_id(cmdline("gemini", "--resume", session)) == session
    assert store.parse_session_id(cmdline("gemini", "--session-id", session)) == session
    assert store.parse_session_id(cmdline("gemini", "--resume", "latest")) is None
    assert store.parse_session_id(cmdline("gemini", "--resume", "3")) is None
    assert gemini_resume_id(cmdline("gemini")) is None


def test_gemini_remove_drops_only_the_conversations(gemini):
    store, root = gemini
    session = new_uuid()
    write_gemini_tree(root, GEMINI_SHORT_ID, [{"id": session}])
    project_dir = root / "tmp" / GEMINI_SHORT_ID
    assert store.remove(GEMINI_SHORT_ID) == [session]
    assert not (project_dir / "chats").exists()
    # The CLI's own working state and its registry survive.
    assert (project_dir / ".project_root").is_file()
    assert (root / "projects.json").is_file()


@pytest.mark.parametrize("node_comm", ["MainThread", "node-MainThread", "node"])
def test_gemini_claims_only_a_node_process_that_is_actually_gemini(
    gemini, monkeypatch, node_comm
):
    """Every node process reports the same comm, so the argv decides.

    Whatever Node writes there is what a plain ``node`` writes too, so a comm match alone claims ``npm run dev``
    in a registered project as a running conversation - and the colour loop
    then writes that terminal's tab colour into gemini's store under a
    cwd-guessed id.
    """
    store, _root = gemini
    # Patched in gemini's own namespace, and over EVERY spelling Node uses for
    # its main thread - `MainThread` up to Node 24, `node-MainThread` from 26.
    # Pinning one of them here is what hid the version skew that made Gemini
    # terminals unidentifiable on the Node releases the CLI supports.
    monkeypatch.setattr(gemini_provider, "process_comm", lambda pid: node_comm)
    cmdlines = {
        11: cmdline("node", "/home/lab/project/node_modules/.bin/vite", "dev"),
        22: cmdline(
            "node", "/usr/lib/node_modules/@google/gemini-cli/dist/gemini.js"
        ),
        33: None,
        44: cmdline("node", "/home/lab/projects/my-gemini-app/server.js", "--port"),
    }
    monkeypatch.setattr(
        gemini_provider, "process_cmdline", lambda pid: cmdlines.get(pid)
    )
    assert store.owns_pid(11) is False
    assert store.owns_pid(22) is True
    # An unreadable cmdline is never claimed either.
    assert store.owns_pid(33) is False
    # The name of the folder the user works in is not the CLI: a substring
    # match claims this one, an argv ELEMENT that IS the bundle does not.
    assert store.owns_pid(44) is False


def test_claude_claims_its_native_binary_by_comm_alone(claude, monkeypatch):
    """The native installer's binary has its own comm, so the comm is exact."""
    store, _root = claude
    monkeypatch.setattr(claude_provider, "process_comm", lambda pid: "claude")
    monkeypatch.setattr(claude_provider, "process_cmdline", lambda pid: None)
    assert store.owns_pid(1) is True
    monkeypatch.setattr(claude_provider, "process_comm", lambda pid: "bash")
    assert store.owns_pid(1) is False


def test_a_native_binary_store_claims_a_pid_by_comm_alone(codex, monkeypatch):
    """The base rule is the comm, exact for a native binary."""
    store, _root = codex
    monkeypatch.setattr(store_module, "process_comm", lambda pid: "codex")
    assert store_module.SessionStore.owns_pid(store, 1) is True
    monkeypatch.setattr(store_module, "process_comm", lambda pid: "bash")
    assert store_module.SessionStore.owns_pid(store, 1) is False


@pytest.mark.parametrize("node_comm", ["MainThread", "node-MainThread", "node"])
def test_claude_claims_the_npm_distribution_from_the_argv(
    claude, monkeypatch, node_comm
):
    """An npm-installed Claude Code is a node process, so the argv decides.

    The comm is the runtime's, whatever this Node spells it, so without the
    argv check the terminal is never recognised: every row click after a
    reload opens a second ``claude --resume`` on the same conversation.
    """
    store, _root = claude
    monkeypatch.setattr(claude_provider, "process_comm", lambda pid: node_comm)
    cmdlines = {
        # The bin symlink as invoked - the shape `claude` on PATH gives.
        11: cmdline("node", "/home/lab/.local/bin/claude", "--resume", "abc"),
        # The package's entry point when node is called directly.
        22: cmdline(
            "node",
            "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js",
        ),
        33: None,
        # The folder the user works in is not the CLI.
        44: cmdline("node", "/home/lab/projects/my-claude-app/server.js"),
        55: cmdline("node", "/home/lab/claude/node_modules/.bin/vite", "dev"),
    }
    monkeypatch.setattr(
        claude_provider, "process_cmdline", lambda pid: cmdlines.get(pid)
    )
    assert store.owns_pid(11) is True
    assert store.owns_pid(22) is True
    assert store.owns_pid(33) is False
    assert store.owns_pid(44) is False
    assert store.owns_pid(55) is False


# ------------------------------------------------ `claude -c` continuability


def _compacted(project_dir, sid, *, compacted=True):
    """A transcript shaped as Claude writes one, optionally post-compaction."""
    boundary, first, second = new_uuid(), new_uuid(), new_uuid()
    records = [{"type": "custom-title", "customTitle": "Ported", "sessionId": sid}]
    if compacted:
        records.append(
            {
                "parentUuid": None,
                "type": "system",
                "subtype": "compact_boundary",
                "content": "Conversation compacted",
                "uuid": boundary,
                "sessionId": sid,
                "cwd": PROJECT_PATH,
                "version": "2.1.218",
                "gitBranch": "main",
                "logicalParentUuid": second,
                "compactMetadata": {"trigger": "manual", "preTokens": 607119},
            }
        )
    records.append(
        {
            "parentUuid": boundary if compacted else None,
            "type": "user",
            "uuid": first,
            "cwd": PROJECT_PATH,
            "sessionId": sid,
        }
    )
    path = project_dir / f"{sid}.jsonl"
    path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )
    path.chmod(0o600)
    return path


def _records(path):
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _chain_root(path):
    return next(
        (r for r in _records(path) if r.get("parentUuid") is None and r.get("uuid")),
        None,
    )


def _live_record(root, sid):
    """A pid file claiming a RUNNING process serves this conversation."""
    states = root / "sessions"
    states.mkdir(parents=True, exist_ok=True)
    (states / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": sid, "cwd": PROJECT_PATH}),
        encoding="utf-8",
    )


def test_a_compacted_transcript_gets_a_root_claude_c_will_select(claude):
    """`claude -c` walks a conversation to its chain root and refuses one rooted
    at a compact_boundary - the shape every conversation takes once compacted -
    then falls back to the next transcript. A project whose only conversation
    was compacted therefore answers "No conversation found to continue" against
    a transcript that is intact and still resumable by id.
    """
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)

    assert claude_provider.ensure_continuable(path) is True

    fixed = _chain_root(path)
    assert (fixed["type"], fixed["isMeta"]) == ("user", True)
    # Nothing is removed. The boundary survives, re-pointed at the new root,
    # and keeps the metadata saying what was compacted away.
    boundary = next(r for r in _records(path) if r.get("subtype") == "compact_boundary")
    assert boundary["parentUuid"] == fixed["uuid"]
    assert boundary["compactMetadata"]["preTokens"] == 607119
    assert boundary["logicalParentUuid"]


def test_a_repair_keeps_the_mtime_the_transcript_carried(claude):
    """A repair is not a turn, and it must not spend a switch's stamp.

    A conversation that was live when the panel switched to it is repaired
    later, on the launch that opens it. Rewriting through ``os.replace`` gave
    the file a fresh mtime - which is the one thing ``switch`` stamped ahead of
    now so a sibling's appends could not overtake it (DEF-PANE-176).
    """
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)
    stamp = time.time() + claude_provider.SWITCH_MTIME_LEAD_S
    os.utime(path, (stamp, stamp))

    assert claude_provider.ensure_continuable(path) is True

    assert path.stat().st_mtime == pytest.approx(stamp)


def test_an_already_continuable_transcript_is_left_byte_for_byte(claude):
    """The common case, and the one that makes a repair on every launch safe to
    run: a conversation that was never compacted is not rewritten at all."""
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid, compacted=False)
    before = path.read_bytes()

    assert claude_provider.ensure_continuable(path) is False
    assert path.read_bytes() == before


def test_a_transcript_that_cannot_be_parsed_whole_is_declined(claude):
    """A file we cannot read whole is one we cannot write back whole, and half a
    transcript is worse than an unhelpful `-c`."""
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")
    before = path.read_bytes()

    assert claude_provider.ensure_continuable(path) is False
    assert path.read_bytes() == before


def test_a_live_conversation_is_never_rewritten(claude):
    """Transcripts are append-only, so a rewrite racing an append drops the
    appended turns. A conversation open elsewhere is left alone entirely."""
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)
    before = path.read_bytes()
    _live_record(root, sid)

    assert claude_provider.make_continuable(sid) == 0
    assert path.read_bytes() == before


def test_switching_to_a_compacted_conversation_makes_claude_c_select_it(claude):
    """Wiring, panel side. The switch already touches the mtime so the picker
    sorts this transcript first; being selectable at all is the other half."""
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)

    assert store.switch(CLAUDE_ENCODED, sid) == {"requested": sid}
    assert _chain_root(path)["type"] == "user"


def test_launching_a_compacted_conversation_makes_claude_c_select_it(claude):
    """Wiring, launch side - the path a user actually takes to open a session,
    and the one that repairs a project the panel has never switched."""
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)

    assert store.launch_argv("/bin/claude", session_id=sid) == [
        "/bin/claude",
        "--resume",
        sid,
    ]
    assert _chain_root(path)["type"] == "user"


def test_the_repair_keeps_the_transcript_private(claude):
    """The rewrite goes through a temp file, which is created with the process
    umask rather than the mode of the file it replaces. A conversation is not
    world-readable and must not become so by being repaired."""
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)

    assert claude_provider.ensure_continuable(path) is True
    assert path.stat().st_mode & 0o777 == 0o600


class _AppendsWhileRead:
    """A transcript that grows while it is being read - a live CLI writing a turn
    the reader has already passed."""

    def __init__(self, path, turn):
        self._path = path
        self._turn = turn
        self.name = path.name

    def __fspath__(self):
        return str(self._path)

    def stat(self):
        return self._path.stat()

    def with_name(self, name):
        return self._path.with_name(name)

    def open(self, *args, **kwargs):
        content = self._path.read_text(encoding="utf-8")
        with self._path.open("a", encoding="utf-8") as appender:
            appender.write(json.dumps(self._turn) + "\n")
        return io.StringIO(content)


def test_an_append_racing_the_read_is_never_published(claude):
    """The size/mtime guard is anchored BEFORE the read. A turn landing while the
    transcript is read would otherwise already be inside the baseline, so the
    guard would agree with itself and publish a record list that never held it -
    losing what the user just typed, and reporting success."""
    store, root = claude
    sid = new_uuid()
    path = _compacted(write_claude_tree(root, []), sid)
    turn = {
        "parentUuid": new_uuid(),
        "type": "user",
        "uuid": new_uuid(),
        "sessionId": sid,
    }

    assert claude_provider.ensure_continuable(_AppendsWhileRead(path, turn)) is False
    assert turn["uuid"] in {r.get("uuid") for r in _records(path)}


def test_the_repair_rewrites_only_the_two_records_it_touches(claude):
    """Writing into another program's append-only file is authorised here on the
    grounds that the repair is additive. Claude writes compact, unescaped JSON,
    so re-encoding with Python's defaults would rewrite every line and inflate
    the file - measured at 1.8x on a transcript that is mostly non-ASCII."""
    store, root = claude
    sid = new_uuid()
    boundary, tail = new_uuid(), new_uuid()
    records = [
        {"type": "custom-title", "customTitle": "Ported - caf\u00e9", "sessionId": sid},
        {
            "parentUuid": None,
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": boundary,
            "sessionId": sid,
            "cwd": PROJECT_PATH,
        },
        {
            "parentUuid": boundary,
            "type": "user",
            "uuid": tail,
            "message": {"role": "user", "content": "\u65e5\u672c\u8a9e na\u00efve"},
        },
    ]
    path = write_claude_tree(root, []) / f"{sid}.jsonl"
    path.write_text(
        "".join(
            json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n"
            for r in records
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    original = path.read_bytes().splitlines()

    assert claude_provider.ensure_continuable(path) is True

    after = path.read_bytes().splitlines()
    # One record added, the boundary re-pointed, and nothing else re-encoded.
    assert len(after) == len(original) + 1
    assert after[0] == original[0]
    assert after[-1] == original[-1]
    assert "\u65e5\u672c\u8a9e".encode() in after[-1]


def test_a_record_that_cannot_be_encoded_declines_instead_of_raising(claude):
    """A lone surrogate survives `json.loads` and fails only at the write, where
    it raises `UnicodeEncodeError` - a `ValueError`, not an `OSError`. The store
    method the route awaits bare must not be the thing that raises, and the
    transcript must be left exactly as it was found."""
    store, root = claude
    sid = new_uuid()
    project_dir = write_claude_tree(root, [])
    path = _compacted(project_dir, sid)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            '{"parentUuid":"p","type":"user","uuid":"x",'
            '"message":{"role":"user","content":"\\ud800"}}\n'
        )
    before = path.read_bytes()

    assert claude_provider.ensure_continuable(path) is False
    assert path.read_bytes() == before
    assert list(project_dir.glob("*.continuable")) == []
    assert store.switch(CLAUDE_ENCODED, sid) == {"requested": sid}


def test_claude_a_second_switch_hands_the_first_one_its_time_back(claude):
    """Two switches must leave ONE lead, or the CLI resumes the abandoned one.

    The stamp outranks every real append for thirty days, so a lead left on a
    conversation the user has switched away from is not a stale label - it is
    the CLI's answer. The panel would show the second conversation and the
    terminal would open the first (docs/defects.md DEF-PANE-184).
    """
    store, root = claude
    first, second = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [
            {"id": first, "cwd": PROJECT_PATH, "timestamp": _iso_ago(10 * 86400)},
            {"id": second, "cwd": PROJECT_PATH, "timestamp": _iso_ago(86400)},
        ],
    )

    def claude_c() -> str:
        return max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime).stem

    store.switch(CLAUDE_ENCODED, first)
    assert claude_c() == first

    store.switch(CLAUDE_ENCODED, second)
    assert (project_dir / f"{first}.jsonl").stat().st_mtime <= time.time()
    assert claude_c() == second


def test_claude_release_gives_back_exactly_what_the_switch_took(claude):
    """The release subtracts the lead it added; it does not invent a time.

    A transcript's mtime and its last recorded turn are routinely far apart -
    a repair, a sync or this extension's own touch moves one and not the other
    - so restoring "the last turn" moves the file somewhere it has never been.
    Backwards, at that: on the author's own store the gap reaches 85 days,
    which is past the CLI's own retention window.
    """
    store, root = claude
    sid = new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": sid, "cwd": PROJECT_PATH, "timestamp": _iso_ago(60 * 86400)}]
    )
    jsonl = project_dir / f"{sid}.jsonl"
    before = time.time() - 5 * 86400
    os.utime(jsonl, (before, before))

    switched_at = time.time()
    store.switch(CLAUDE_ENCODED, sid)
    store.release_switch(CLAUDE_ENCODED)

    # Back to the moment of the switch - never to the 60-day-old turn, which
    # would drop the file behind conversations the user never chose.
    assert jsonl.stat().st_mtime == pytest.approx(switched_at, abs=5)
    assert jsonl.stat().st_mtime > time.time() - 10 * 86400


def test_claude_release_drops_the_retired_extension_s_own_pin(claude):
    """The sidecar is a pin too, so the release has to reach it.

    ``_pin`` falls back to the standalone extension's ``.jl-current`` when the
    core holds none, which is exactly the state a launch that opens a new
    conversation leaves behind. Clearing only the core's pin leaves the panel
    reading the retired one and naming the conversation just abandoned.
    """
    store, root = claude
    old, fresh = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [
            {"id": old, "cwd": PROJECT_PATH, "timestamp": _iso_ago(10 * 86400)},
            {"id": fresh, "cwd": PROJECT_PATH, "timestamp": _iso_ago(60)},
        ],
    )
    (project_dir / claude_provider.LEGACY_PIN_FILENAME).write_text(old, encoding="utf-8")
    store.switch(CLAUDE_ENCODED, old)
    assert store.resolve_current(CLAUDE_ENCODED) == old

    state.clear_pin("claude", CLAUDE_ENCODED)
    store.release_switch(CLAUDE_ENCODED)
    assert not (project_dir / claude_provider.LEGACY_PIN_FILENAME).exists()

    # The launch that cleared the pin writes its own transcript a moment later,
    # which is what makes it current by recency. With the sidecar still in
    # place the pin would override that and name the abandoned conversation.
    written = time.time() + 1
    os.utime(project_dir / f"{fresh}.jsonl", (written, written))
    assert store.resolve_current(CLAUDE_ENCODED) == fresh


def test_claude_a_turn_stamped_ahead_of_this_host_is_not_reported_as_activity(claude):
    """A future record latches the same blue a future mtime would.

    ``~/.claude`` shared with a machine whose clock runs ahead, or a backward
    time step on this one, leaves a transcript whose last turn is stamped after
    now. Reported verbatim it makes the row's age negative, which latches the
    panel's under-a-minute "recently active" blue and sorts the row first for
    as long as the file exists - permanently, where the switch stamp at least
    expires (DEF-PANE-189).
    """
    store, root = claude
    sid = new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": sid, "cwd": PROJECT_PATH, "timestamp": _iso_ago(-600)}]
    )
    honest = time.time() - 3600
    os.utime(project_dir / f"{sid}.jsonl", (honest, honest))

    row = next(r for r in store.list_sessions() if r["session_id"] == sid)
    assert row["file_mtime"] <= time.time() * 1000
    # Falls through to the mtime, which here is the honest one.
    assert row["file_mtime"] == pytest.approx(honest * 1000, abs=1000)


def test_claude_a_pinned_row_reports_the_directory_path_not_the_pin_own_cwd(claude):
    """The project's path is a property of the directory, not of the pin.

    A pinned transcript re-homed from another project records THAT tree's cwd.
    Adopting it renamed the row, launched the terminal in the wrong directory,
    and pointed ``claude -c`` at a different store than the switch had just
    stamped; where the foreign directory was itself a Claude project, the
    dedupe by ``project_path`` absorbed this project's row and it left the
    panel altogether (DEF-PANE-197). The filesystem walk cannot stand in for
    this - it refuses any encoded name with two adjacent dashes - so a sibling
    that does encode to this directory is what answers for it.
    """
    store, root = claude
    foreign, native = new_uuid(), new_uuid()
    write_claude_tree(
        root,
        [
            {"id": foreign, "cwd": "/somewhere/else", "timestamp": _iso_ago(600)},
            {"id": native, "cwd": PROJECT_PATH, "timestamp": _iso_ago(300)},
        ],
    )
    state.write_pin("claude", CLAUDE_ENCODED, foreign)

    row = next(r for r in store.list_sessions() if r["encoded_path"] == CLAUDE_ENCODED)

    # The pin still decides WHICH conversation (DEF-PANE-192) ...
    assert row["session_id"] == foreign
    # ... and the directory still decides WHERE it runs.
    assert row["project_path"] == PROJECT_PATH


def test_claude_a_pin_outranks_a_cwd_that_does_not_encode_to_its_directory(claude):
    """An explicit choice is not overruled by a heuristic meant for ranking.

    ``switch`` stamps its target and drops the retired extension's sidecar
    before anything decides whether the pin will be honoured. A pin the scan
    then discarded left the panel reporting the switch as failed while the
    stamp it had already written kept steering ``claude -c`` to that very
    conversation for thirty days, and the sidecar that had been the working pin
    was gone (DEF-PANE-192). The cwd check ranks UNPINNED transcripts; a pin is
    the user saying which one, and it wins.
    """
    store, root = claude
    foreign, native = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [
            {"id": foreign, "cwd": "/somewhere/else", "timestamp": _iso_ago(600)},
            {"id": native, "cwd": PROJECT_PATH, "timestamp": _iso_ago(300)},
        ],
    )

    result = store.switch(CLAUDE_ENCODED, foreign)
    assert result == {"requested": foreign}
    state.write_pin("claude", CLAUDE_ENCODED, foreign)

    # What the panel reports and what the CLI resumes must be the same
    # conversation - the failure this guards was the two disagreeing.
    assert store.resolve_current(CLAUDE_ENCODED) == foreign
    assert (
        max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime).stem
        == foreign
    )


# ----------------------------------------------------------------- deepseek


def _dsh_id() -> str:
    return f"session-{new_uuid()}"


@pytest.fixture
def deepseek(scratch_stores):
    store = DeepSeekStore()
    # What the registry binds at discovery.
    store.provider_id = "deepseek"
    store.session_id_prefix = deepseek_provider.DESCRIPTOR.session_id_prefix
    # The TUI bundle mounted, as a machine with it has things: launch_argv
    # preflights the `tui` profile and refuses without it, so every launching
    # test runs against the mounted shape, and the refusal test unmounts it
    # itself.
    (scratch_stores / "dsh" / "profiles" / "tui").mkdir(parents=True, exist_ok=True)
    return store, scratch_stores / "dsh"


@pytest.mark.parametrize("compressed", [True, False])
def test_deepseek_lists_a_project_from_its_log_headers(deepseek, compressed):
    """The project key is lossy, so the row's path comes from the header, and
    only message events count - the tool events between them do not."""
    store, root = deepseek
    newer, older = _dsh_id(), _dsh_id()
    project = write_deepseek_tree(
        root,
        [{"id": newer, "title": "Port the panel", "messages": 5}, {"id": older}],
        compressed=compressed,
    )
    touch(next((project / newer).iterdir()), 0)
    touch(next((project / older).iterdir()), -600)
    rows = store.list_sessions()
    assert len(rows) == 1
    row = rows[0]
    assert row["encoded_path"] == DEEPSEEK_ENCODED
    assert row["project_path"] == PROJECT_PATH
    assert row["session_id"] == newer
    assert (row["name"], row["name_source"]) == ("Port the panel", "session")
    assert row["message_count"] == 5
    assert row["extra_sessions"] == 1
    branches = store.list_branches(DEEPSEEK_ENCODED)
    assert branches["current"] == newer
    assert [b["session_id"] for b in branches["branches"]] == [older]
    # No title: the label is the uuid's head, past the constant prefix.
    assert branches["branches"][0]["label"] == older[8:16]


def test_deepseek_reads_the_highest_generation_only(deepseek):
    store, root = deepseek
    session = _dsh_id()
    write_deepseek_tree(root, [{"id": session, "title": "old", "messages": 1}], version=2)
    write_deepseek_tree(root, [{"id": session, "title": "new", "messages": 3}], version=3)
    (row,) = store.list_sessions()
    assert (row["name"], row["message_count"]) == ("new", 3)


def test_deepseek_hides_subagents_and_conversations_without_a_project(deepseek):
    store, root = deepseek
    write_deepseek_tree(root, [{"id": _dsh_id(), "origin": "subagent"}])
    orphan = root / "sessions" / "_no-cwd" / _dsh_id()
    orphan.mkdir(parents=True)
    (orphan / "session.v3.jsonl").write_text(
        '{"type":"session","version":3,"id":"x","createdAt":1,"isSeeded":false,"delegationDepth":0}\n'
    )
    assert store.list_sessions() == []
    assert store.list_branches(DEEPSEEK_ENCODED) is None


def test_deepseek_a_torn_log_lists_with_the_records_it_holds_whole(deepseek):
    """The harness's own recovery rule: a torn final frame contributes its
    complete blocks. Cut inside the checksum the events all survive; cut
    inside the block they are gone and the header frame alone lists."""
    store, root = deepseek
    session = _dsh_id()
    project = write_deepseek_tree(root, [{"id": session, "title": "T", "messages": 4}])
    log = next((project / session).iterdir())
    intact = log.read_bytes()
    text = deepseek_provider.read_log(log)
    log.write_bytes(intact[:-2])
    (row,) = store.list_sessions()
    assert (row["session_id"], row["name"], row["message_count"]) == (session, "T", 4)
    log.write_bytes(intact[:-40])
    (row,) = store.list_sessions()
    assert (row["session_id"], row["name_source"], row["message_count"]) == (
        session, "basename", 0
    )
    # A raw log torn mid-record drops that record and nothing else.
    raw = project / session / "session.v3.jsonl"
    log.unlink()
    raw.write_text(text + '{"type":"user/message","seq":9', encoding="utf-8")
    assert store.list_sessions()[0]["message_count"] == 4


def test_deepseek_pin_outlives_recency(deepseek):
    store, root = deepseek
    pinned, busier = _dsh_id(), _dsh_id()
    project = write_deepseek_tree(root, [{"id": pinned}, {"id": busier}])
    touch(next((project / pinned).iterdir()), -600)
    touch(next((project / busier).iterdir()), 0)
    assert store.resolve_current(DEEPSEEK_ENCODED) == busier
    assert store.switch(DEEPSEEK_ENCODED, pinned) == {"requested": pinned}
    state.write_pin("deepseek", DEEPSEEK_ENCODED, pinned)
    touch(next((project / busier).iterdir()), 30)
    assert store.resolve_current(DEEPSEEK_ENCODED) == pinned
    assert store.switch(DEEPSEEK_ENCODED, _dsh_id()) == {"error": "branch_not_found"}
    assert store.switch(DEEPSEEK_ENCODED, "../etc") is None
    assert store.switch("no-such-key", pinned) is None


def test_deepseek_fork_copies_the_log_in_the_harness_layout(deepseek):
    """The copy carries the new id in its header and the name in its newest
    title event, as the harness's own two-frame file: header alone first."""
    store, root = deepseek
    parent = _dsh_id()
    project = write_deepseek_tree(
        root, [{"id": parent, "title": "Parent", "messages": 2}]
    )
    # The copy must be current by recency alone (the route's pin is not in
    # play here), so the parent is backdated past the mtime tie a same-burst
    # write leaves.
    touch(next((project / parent).iterdir()), -600)
    new_id = store.fork(DEEPSEEK_ENCODED, parent, "Branch")
    assert new_id and new_id != parent and deepseek_provider.SESSION_ID_RE.fullmatch(new_id)
    copy = project / new_id / "session.v3.jsonl.zstd"
    lines = deepseek_provider.read_log(copy).rstrip("\n").split("\n")
    header = json.loads(lines[0])
    assert header["id"] == new_id and header["cwd"] == PROJECT_PATH
    titles = [json.loads(line) for line in lines if line.startswith('{"type":"session/title"')]
    assert [t["data"]["title"] for t in titles] == ["Branch"]
    assert sum(line.startswith('{"type":"user/message"') for line in lines) == 1
    # First frame decodes to the header line and nothing else.
    first = zstandard.ZstdDecompressor().decompressobj().decompress(copy.read_bytes())
    assert first == (lines[0] + "\n").encode()
    # The parent is untouched and both now list, the copy as current.
    parent_lines = deepseek_provider.read_log(next((project / parent).iterdir()))
    assert json.loads(parent_lines.split("\n")[0])["id"] == parent
    (row,) = store.list_sessions()
    assert (row["session_id"], row["name"], row["extra_sessions"]) == (new_id, "Branch", 1)
    # A fork of a fork defaults its name to the parent's.
    touch(copy, -300)
    grandchild = store.fork(DEEPSEEK_ENCODED, new_id)
    assert store.list_branches(DEEPSEEK_ENCODED)["current"] == grandchild
    assert next(
        b["label"] for b in store.list_branches(DEEPSEEK_ENCODED)["branches"]
        if b["session_id"] == new_id
    ) == "Branch"
    assert store.list_sessions()[0]["name"] == "Fork of Branch"
    assert store.fork(DEEPSEEK_ENCODED, _dsh_id()) is None


def test_deepseek_fork_of_an_untitled_conversation_writes_no_event(deepseek):
    """The harness records a title only as an event and this store writes no
    events of its own, so an untitled parent yields an untitled copy."""
    store, root = deepseek
    parent = _dsh_id()
    project = write_deepseek_tree(root, [{"id": parent, "messages": 2}], compressed=False)
    new_id = store.fork(DEEPSEEK_ENCODED, parent, "Branch")
    text = (project / new_id / "session.v3.jsonl").read_text(encoding="utf-8")
    assert "session/title" not in text
    assert json.loads(text.split("\n")[0])["id"] == new_id
    assert store.list_sessions()[0]["name_source"] == "basename"


def test_deepseek_delete_keeps_the_current_and_remove_answers_every_id(deepseek):
    store, root = deepseek
    keep, drop = _dsh_id(), _dsh_id()
    project = write_deepseek_tree(root, [{"id": keep}, {"id": drop}])
    touch(next((project / keep).iterdir()), 0)
    touch(next((project / drop).iterdir()), -600)
    assert store.delete_branches(DEEPSEEK_ENCODED, [keep, drop, _dsh_id()]) == [drop]
    assert not (project / drop).exists()
    assert store.delete_branches(DEEPSEEK_ENCODED, ["../x"]) is None
    assert store.remove(DEEPSEEK_ENCODED) == [keep]
    assert not project.exists()
    assert store.remove(DEEPSEEK_ENCODED) is None


def test_deepseek_launch_argv_runs_the_tui(deepseek):
    """A bare launch starts a conversation, a named one resumes it, and only a
    resume of a conversation that is gone is refused."""
    store, root = deepseek
    session = _dsh_id()
    write_deepseek_tree(root, [{"id": session}])
    assert store.launch_argv("/bin/dsh") == ["/bin/dsh", "tui"]
    assert store.launch_argv("/bin/dsh", session_id=session) == [
        "/bin/dsh",
        "tui",
        "--resume",
        session,
    ]
    with pytest.raises(SessionNotFound):
        store.launch_argv("/bin/dsh", session_id=_dsh_id())
    # The two directions must agree or terminal reuse degrades to duplicates.
    assert (
        store.parse_session_id(cmdline(*store.launch_argv("dsh", session_id=session)))
        == session
    )
    # The value arrives in both spellings flag_value handles.
    assert (
        store.parse_session_id(cmdline("dsh", "tui", f"--resume={session}"))
        == session
    )
    # A bare launch starts a conversation whose id only the TUI knows.
    assert store.parse_session_id(cmdline("dsh", "tui")) is None
    # A flag with its value missing must not swallow the next flag as an id.
    assert store.parse_session_id(cmdline("dsh", "tui", "--resume", "--verbose")) is None


def test_deepseek_launch_refuses_without_the_tui_profile(deepseek):
    """A harness with no `tui` profile refuses the launch in words the user
    can act on: the community bundle's real name and the exact mount command,
    where dsh's own failure names only its literal `<package>` placeholder
    under a stack trace. The preflight is a directory check, so a file
    squatting on the profile's name mounts nothing either."""
    store, root = deepseek
    session = _dsh_id()
    write_deepseek_tree(root, [{"id": session}])
    profile = root / "profiles" / "tui"
    shutil.rmtree(profile)

    with pytest.raises(LaunchRefused) as refusal:
        store.launch_argv("/bin/dsh")
    assert "@deepseek-harness-tui/dsh-tui" in str(refusal.value)
    assert (
        "dsh plugin --profile tui add @deepseek-harness-tui/dsh-tui"
        in str(refusal.value)
    )
    # Short enough that the panel's copy plus this text fits a JupyterLab
    # toast: it clips at its first 140 characters with an ellipsis
    # (``jp-toast-message``); the longest copy the panel can prepend, with
    # its ``": "`` separator, takes 43 of those, and the panel side pins
    # that budget in src/__tests__/panel.spec.ts. A message over 97
    # characters showed the row-click toast cut off mid-bundle-name in a
    # browser, the name gone from the message that exists to carry it.
    assert len(str(refusal.value)) <= 97
    # The refusal is about the harness, not the verb: a resume meets it too.
    with pytest.raises(LaunchRefused):
        store.launch_argv("/bin/dsh", session_id=session)

    profile.write_text("")
    with pytest.raises(LaunchRefused):
        store.launch_argv("/bin/dsh")

    # Mounted as a directory, the same launches run.
    profile.unlink()
    profile.mkdir()
    assert store.launch_argv("/bin/dsh") == ["/bin/dsh", "tui"]


def test_deepseek_owns_pid_needs_the_harness_in_the_argv(deepseek, monkeypatch):
    store, _root = deepseek
    cmdlines = {
        1: cmdline("node", "/opt/node_modules/.bin/dsh", "tui"),
        2: cmdline(
            "node",
            "/opt/node_modules/@deepseek-ai/dsh/lib/bin.js",
            "tui",
            "--resume",
            _dsh_id(),
        ),
        3: cmdline("node", "/srv/my-dsh-app/bin.js"),
        4: cmdline("node", "/srv/app/node_modules/.bin/vite", "dev"),
    }
    monkeypatch.setattr(deepseek_provider, "process_comm", lambda pid: "node")
    monkeypatch.setattr(deepseek_provider, "process_cmdline", lambda pid: cmdlines.get(pid))
    assert [pid for pid in cmdlines if store.owns_pid(pid)] == [1, 2]
    monkeypatch.setattr(deepseek_provider, "process_comm", lambda pid: "bash")
    assert not store.owns_pid(1)


# --------------------------------------------------------------------- rename

# The five answers together, because rename is the one behaviour whose whole
# point is that each assistant keeps its name somewhere else - read side by
# side, the section IS the divergence the capability flag declares.


def test_claude_rename_appends_the_record_its_own_slash_command_writes(claude):
    """The tail scan takes the LAST ``custom-title``, so a rename is one
    appended line and the previous name stays in the file behind it."""
    store, root = claude
    session = new_uuid()
    write_claude_tree(root, [{"id": session, "cwd": PROJECT_PATH, "title": "Old"}])
    assert store.list_sessions()[0]["name"] == "Old"

    assert store.rename(CLAUDE_ENCODED, session, "New") == "New"
    jsonl = root / claude_provider.PROJECTS_DIRNAME / CLAUDE_ENCODED / f"{session}.jsonl"
    titles = [
        json.loads(line)["customTitle"]
        for line in jsonl.read_text(encoding="utf-8").splitlines()
        if line and json.loads(line).get("type") == "custom-title"
    ]
    assert titles == ["Old", "New"]
    row = store.list_sessions()[0]
    assert (row["name"], row["name_source"]) == ("New", "session")


def test_claude_rename_does_not_fuse_onto_a_transcript_cut_mid_write(claude):
    """A transcript whose last write was cut short has no trailing newline.
    Appending straight onto it would fuse the two records and lose both."""
    store, root = claude
    session = new_uuid()
    write_claude_tree(root, [{"id": session, "cwd": PROJECT_PATH, "title": "Old"}])
    jsonl = root / claude_provider.PROJECTS_DIRNAME / CLAUDE_ENCODED / f"{session}.jsonl"
    text = jsonl.read_text(encoding="utf-8")
    assert text.endswith("\n")
    jsonl.write_text(text.rstrip("\n"), encoding="utf-8")

    assert store.rename(CLAUDE_ENCODED, session, "New") == "New"
    lines = jsonl.read_text(encoding="utf-8").splitlines()
    # Every line still parses, which is the whole assertion: a fused pair
    # would raise here long before the name was read back.
    assert all(json.loads(line) for line in lines if line)
    assert store.list_sessions()[0]["name"] == "New"


def test_claude_rename_refuses_a_conversation_the_project_does_not_hold(claude):
    store, root = claude
    session = new_uuid()
    write_claude_tree(root, [{"id": session, "cwd": PROJECT_PATH, "title": "Old"}])
    assert store.rename(CLAUDE_ENCODED, new_uuid(), "New") is None
    assert store.rename("../escape", session, "New") is None
    assert store.rename(CLAUDE_ENCODED, "../escape", "New") is None


def test_codex_rename_sends_one_set_name_request(codex, monkeypatch):
    """One ``thread/name/set`` on the app-server, with the exact params.

    The name lands in the ``name`` column ``list_sessions`` reads back, so the
    method and its two params are the whole contract: a different spelling
    lands somewhere neither the CLI nor the panel reads.
    """
    store, root = codex
    thread = new_uuid()
    write_codex_db(root, [{"id": thread, "preview": "hello"}])
    calls = []

    @contextlib.contextmanager
    def server(cli):
        assert cli == "/bin/codex"
        def request(method, params):
            calls.append((method, params))
            return {}
        yield request

    monkeypatch.setattr(codex_provider, "_app_server", server)
    monkeypatch.setattr(codex_provider.shutil, "which", lambda _: "/bin/codex")
    assert codex_provider.DESCRIPTOR.capabilities.can_rename is True
    assert store.rename(PROJECT_PATH, thread, "release prep") == "release prep"
    assert calls == [
        ("thread/name/set", {"threadId": thread, "name": "release prep"})
    ]


def test_codex_rename_refuses_before_any_app_server_is_opened(codex, monkeypatch):
    """A non-thread id, a thread of another project, an empty name and an
    absent CLI all answer None without spawning anything - the store re-gates
    every one of them rather than trusting the route's pre-flight."""
    store, root = codex
    thread, elsewhere = new_uuid(), new_uuid()
    write_codex_db(
        root,
        [
            {"id": thread, "preview": "a"},
            {"id": elsewhere, "cwd": "/srv/other", "preview": "b"},
        ],
    )
    calls = []

    @contextlib.contextmanager
    def server(cli):
        def request(method, params):
            calls.append((method, params))
            return {}
        yield request

    monkeypatch.setattr(codex_provider, "_app_server", server)
    monkeypatch.setattr(codex_provider.shutil, "which", lambda _: "/bin/codex")
    # Not a thread id at all.
    assert store.rename(PROJECT_PATH, "--all", "New") is None
    # A thread this project does not hold, and one of another project.
    assert store.rename(PROJECT_PATH, new_uuid(), "New") is None
    assert store.rename(PROJECT_PATH, elsewhere, "New") is None
    # Nothing to store.
    assert store.rename(PROJECT_PATH, thread, "") is None
    # A CLI that cannot be found.
    monkeypatch.setattr(codex_provider.shutil, "which", lambda _: None)
    assert store.rename(PROJECT_PATH, thread, "New") is None
    assert calls == []


def test_codex_rename_reports_an_app_server_refusal_as_a_failure(
    codex, monkeypatch, caplog
):
    """A refused ``thread/name/set`` (unknown thread, locked store) answers
    None with the reason in the server log, the way a refused fork does."""
    store, root = codex
    thread = new_uuid()
    write_codex_db(root, [{"id": thread, "preview": "hello"}])

    @contextlib.contextmanager
    def server(cli):
        def request(method, params):
            raise RuntimeError("thread/name/set: no rollout found")
        yield request

    monkeypatch.setattr(codex_provider, "_app_server", server)
    monkeypatch.setattr(codex_provider.shutil, "which", lambda _: "/bin/codex")
    with caplog.at_level("WARNING", logger=codex_provider.__name__):
        assert store.rename(PROJECT_PATH, thread, "New") is None
    assert f"could not rename {thread}" in caplog.text


def test_kimi_rename_writes_the_title_and_flags_it_custom(kimi):
    """Without ``isCustomTitle`` the store reads the name straight back as
    auto-derived and shows the folder basename instead - so the flag is the
    half that makes the rename visible at all."""
    store, root = kimi
    session = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": session, "title": "Auto", "messages": 1}])
    state_file = root / "sessions" / KIMI_WD / session / "state.json"
    before = json.loads(state_file.read_text(encoding="utf-8"))
    before["isCustomTitle"] = False
    state_file.write_text(json.dumps(before, indent=2) + "\n", encoding="utf-8")
    assert store.list_sessions()[0]["name_source"] == "basename"

    assert store.rename(KIMI_WD, session, "New") == "New"
    after = json.loads(state_file.read_text(encoding="utf-8"))
    assert (after["title"], after["isCustomTitle"]) == ("New", True)
    # Everything else the CLI put there is still there.
    assert after["workDir"] == before["workDir"]
    row = store.list_sessions()[0]
    assert (row["name"], row["name_source"]) == ("New", "session")
    assert store.rename(KIMI_WD, "session_not-a-uuid", "New") is None
    assert store.rename(KIMI_WD, f"session_{new_uuid()}", "New") is None


def test_gemini_rename_stamps_every_metadata_record(gemini):
    """The summary is re-sent in ``$set`` updates as a conversation grows, so a
    head-only stamp would be undone by the next line down the file."""
    store, root = gemini
    session = new_uuid()
    chats = write_gemini_tree(
        root, GEMINI_SHORT_ID, [{"id": session, "summary": "Old", "messages": 2}]
    )
    chat = next(chats.iterdir())
    with chat.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"$set": {"sessionId": session, "summary": "Old"}}) + "\n")

    assert store.rename(GEMINI_SHORT_ID, session, "New") == "New"
    records = [
        json.loads(line)
        for line in chat.read_text(encoding="utf-8").splitlines()
        if line
    ]
    summaries = [
        (r.get("$set") or r)["summary"] for r in records if "summary" in (r.get("$set") or r)
    ]
    assert summaries == ["New", "New"]
    # The conversation is the same one, under the same id and start time.
    ids = {(r.get("$set") or r)["sessionId"] for r in records if "sessionId" in (r.get("$set") or r)}
    assert ids == {session}
    assert store.list_sessions()[0]["name"] == "New"
    assert store.rename(GEMINI_SHORT_ID, new_uuid(), "New") is None


def test_gemini_rename_leaves_the_file_alone_when_the_rewrite_fails(
    gemini, monkeypatch
):
    """Written through a neighbouring file and renamed into place, so a failed
    write cannot leave a conversation truncated mid-record."""
    store, root = gemini
    session = new_uuid()
    chats = write_gemini_tree(
        root, GEMINI_SHORT_ID, [{"id": session, "summary": "Old", "messages": 2}]
    )
    chat = next(chats.iterdir())
    before = chat.read_bytes()

    # A lone surrogate cannot be encoded back out, which is the one failure
    # that lands mid-write rather than before it.
    monkeypatch.setattr(gemini_provider, "stamp_summary", lambda *_a: "\ud800")
    assert store.rename(GEMINI_SHORT_ID, session, "New") is None
    assert chat.read_bytes() == before
    assert not any(p.name.endswith(".rename") for p in chats.iterdir())


def test_deepseek_rename_rewrites_the_newest_title_event(deepseek):
    store, root = deepseek
    session = _dsh_id()
    project = write_deepseek_tree(
        root, [{"id": session, "title": "Old", "messages": 2}]
    )
    log = next((project / session).iterdir())

    assert store.rename(DEEPSEEK_ENCODED, session, "New") == "New"
    lines = deepseek_provider.read_log(log).rstrip("\n").split("\n")
    titles = [
        json.loads(line)["data"]["title"]
        for line in lines
        if line.startswith('{"type":"session/title"')
    ]
    assert titles == ["New"]
    # Still the harness's own two-frame layout, and still the same conversation.
    first = zstandard.ZstdDecompressor().decompressobj().decompress(log.read_bytes())
    assert first == (lines[0] + "\n").encode()
    assert json.loads(lines[0])["id"] == session
    assert sum(line.startswith('{"type":"user/message"') for line in lines) == 1
    assert store.list_sessions()[0]["name"] == "New"


def test_deepseek_rename_refuses_a_conversation_the_harness_never_titled(deepseek):
    """The harness records a title only as an event, and this store writes no
    events of its own - so an untitled log offers nothing to rewrite and the
    refusal is reported rather than a record shape being invented."""
    store, root = deepseek
    session = _dsh_id()
    project = write_deepseek_tree(root, [{"id": session, "messages": 2}])
    log = next((project / session).iterdir())
    before = log.read_bytes()

    assert store.rename(DEEPSEEK_ENCODED, session, "New") is None
    assert log.read_bytes() == before
    assert store.rename(DEEPSEEK_ENCODED, _dsh_id(), "New") is None


# A rename is not activity. Every store writes the file that carries recency,
# so each one has to put the mtime back - and for the two whose parse is
# memoised on (mtime, size), putting it back is what makes the eviction
# necessary: a name swapped for one of equal length leaves both halves of the
# key identical and the cache would go on serving the old name.


def test_claude_rename_keeps_the_switch_stamp(claude):
    """The stamp is what makes the panel, not recency, decide what `claude -c`
    resumes. An append writes an mtime of now, which spends it - after which a
    sibling's next turn takes the conversation the terminal will open."""
    store, root = claude
    chosen, sibling = new_uuid(), new_uuid()
    write_claude_tree(
        root,
        [
            {"id": chosen, "cwd": PROJECT_PATH},
            {"id": sibling, "cwd": PROJECT_PATH},
        ],
    )
    project_dir = root / claude_provider.PROJECTS_DIRNAME / CLAUDE_ENCODED
    jsonl = project_dir / f"{chosen}.jsonl"
    store.switch(CLAUDE_ENCODED, chosen)
    lead = jsonl.stat().st_mtime - time.time()
    assert lead > claude_provider.SWITCH_MTIME_LEAD_S - 60

    assert store.rename(CLAUDE_ENCODED, chosen, "New name") == "New name"
    assert jsonl.stat().st_mtime - time.time() > claude_provider.SWITCH_MTIME_LEAD_S - 60
    # Which is the whole point: the sibling's next turn still loses to it.
    touch(project_dir / f"{sibling}.jsonl", 0)
    newest = max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    assert newest.stem == chosen


def test_kimi_rename_is_not_activity(kimi):
    store, root = kimi
    session = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": session, "title": "Old", "messages": 1}])
    state_file = root / "sessions" / KIMI_WD / session / "state.json"
    touch(state_file, -7200)
    before = store.list_sessions()[0]["file_mtime"]

    assert store.rename(KIMI_WD, session, "New") == "New"
    row = store.list_sessions()[0]
    assert row["file_mtime"] == before
    assert row["name"] == "New"


def test_gemini_rename_is_not_activity_and_still_shows_the_new_name(gemini):
    """`Old` and `New` are the same length on purpose: with the mtime restored
    the memo's key is byte-identical to the pre-rename one, so only the
    eviction can make the new summary visible."""
    store, root = gemini
    session = new_uuid()
    chats = write_gemini_tree(
        root, GEMINI_SHORT_ID, [{"id": session, "summary": "Old", "messages": 2}]
    )
    chat = next(chats.iterdir())
    touch(chat, -7200)
    before = store.list_sessions()[0]
    assert before["name"] == "Old"
    size_before = chat.stat().st_size

    assert store.rename(GEMINI_SHORT_ID, session, "New") == "New"
    assert chat.stat().st_size == size_before
    row = store.list_sessions()[0]
    assert row["file_mtime"] == before["file_mtime"]
    assert row["name"] == "New"


def test_deepseek_rename_is_not_activity_and_still_shows_the_new_name(deepseek):
    """Same equal-length pair, same reason - see the Gemini case above, and on
    a ``compression: 'none'`` root, which is where the sizes really do match:
    re-compressing the same line count moved this log by three bytes, so a
    Zstandard fixture would have let the eviction be removed with every test
    still green."""
    store, root = deepseek
    session = _dsh_id()
    project = write_deepseek_tree(
        root, [{"id": session, "title": "Old", "messages": 2}], compressed=False
    )
    log = next((project / session).iterdir())
    touch(log, -7200)
    before = store.list_sessions()[0]
    assert before["name"] == "Old"

    assert store.rename(DEEPSEEK_ENCODED, session, "New") == "New"
    row = store.list_sessions()[0]
    assert row["file_mtime"] == before["file_mtime"]
    assert row["name"] == "New"


# ---------------------------- a conversation created after the pin supersedes it


def _switch_as_the_route_does(store, encoded, session_id):
    """The Switch route's sequence: the store's switch, then the pin carrying
    every id the project holds (core/routes.py SwitchHandler)."""
    store.switch(encoded, session_id)
    state.write_pin(
        store.provider_id, encoded, session_id, store.project_session_ids(encoded)
    )


def _claude_c(project_dir) -> str:
    """What `claude -c` resumes: the newest transcript by file mtime."""
    return max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime).stem


@pytest.mark.parametrize("worked_in", [True, False], ids=["clear", "by-hand"])
def test_claude_a_conversation_created_after_the_pin_supersedes_it(claude, worked_in):
    """A row click, then /clear or a conversation started by hand (owner ruling
    2026-10-24): the row, `claude -c` and Clean Up follow the new conversation,
    so Clean Up deletes the clicked one and keeps the one the user is in."""
    store, root = claude
    clicked, other, new = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(root, [{"id": clicked}, {"id": other}])
    touch(project_dir / f"{other}.jsonl", -600)
    _switch_as_the_route_does(store, CLAUDE_ENCODED, clicked)
    if worked_in:
        # /clear: the clicked conversation had a turn first, which spends its
        # stamp.
        touch(project_dir / f"{clicked}.jsonl", -60)
    write_claude_tree(root, [{"id": new}])

    assert store.resolve_current(CLAUDE_ENCODED) == new
    assert store.list_sessions()[0]["session_id"] == new
    assert _claude_c(project_dir) == new
    assert store.delete_branches(CLAUDE_ENCODED, [clicked, new]) == [clicked]


def test_claude_a_click_on_a_conversation_that_already_exists_still_pins_it(claude):
    store, root = claude
    clicked, busier = new_uuid(), new_uuid()
    project_dir = write_claude_tree(root, [{"id": clicked}, {"id": busier}])
    touch(project_dir / f"{clicked}.jsonl", -600)
    _switch_as_the_route_does(store, CLAUDE_ENCODED, clicked)
    # The other conversation existed at the click and keeps being written.
    touch(
        project_dir / f"{busier}.jsonl", claude_provider.SWITCH_MTIME_LEAD_S + 60
    )
    assert store.resolve_current(CLAUDE_ENCODED) == clicked


def test_claude_a_stub_created_after_the_pin_does_not_supersede_it(claude):
    """A killed resume leaves a metadata-only stub, which is no conversation
    (DEF-PANE-320), so it cannot take the row."""
    store, root = claude
    clicked = new_uuid()
    project_dir = write_claude_tree(root, [{"id": clicked}])
    _switch_as_the_route_does(store, CLAUDE_ENCODED, clicked)
    (project_dir / f"{new_uuid()}.jsonl").write_text(
        json.dumps({"type": "last-prompt", "lastPrompt": "hello"}) + "\n",
        encoding="utf-8",
    )
    assert store.resolve_current(CLAUDE_ENCODED) == clicked
    assert _claude_c(project_dir) == clicked


def test_claude_a_pin_from_an_earlier_version_is_honoured(claude, scratch_stores):
    """A state file with no ``pin_snapshots`` keeps its pin over a newer
    conversation."""
    store, root = claude
    pinned, newer = new_uuid(), new_uuid()
    project_dir = write_claude_tree(root, [{"id": pinned}, {"id": newer}])
    touch(project_dir / f"{pinned}.jsonl", -600)
    state_file = scratch_stores / "state" / "claude.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"favourites": [], "pins": {CLAUDE_ENCODED: pinned}}),
        encoding="utf-8",
    )
    assert store.resolve_current(CLAUDE_ENCODED) == pinned


def test_kimi_a_conversation_created_after_the_pin_supersedes_it(kimi):
    """The same rule through the core's ``pick_current``, which the stores of
    Codex, Gemini, Kimi, DeepSeek, Copilot and Antigravity share."""
    store, root = kimi
    clicked = f"session_{new_uuid()}"
    new = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": clicked}])
    _switch_as_the_route_does(store, KIMI_WD, clicked)
    write_kimi_tree(root, KIMI_WD, [{"id": clicked}, {"id": new}])
    # The pin alone would keep the clicked conversation; the new one's turn is
    # the newest.
    touch(root / "sessions" / KIMI_WD / clicked / "state.json", -600)
    touch(root / "sessions" / KIMI_WD / new / "state.json", -60)

    assert store.resolve_current(KIMI_WD) == new
    assert store.list_sessions()[0]["session_id"] == new
    assert store.delete_branches(KIMI_WD, [clicked, new]) == [clicked]


def test_claude_a_return_to_the_clicked_conversation_takes_the_row_back(claude):
    """Click X, a new conversation N gets a turn, then X gets a newer one: a
    superseded pin no longer decides, so recency over every conversation keeps
    X, and Clean Up deletes N, never the conversation in use."""
    store, root = claude
    clicked, new = new_uuid(), new_uuid()
    project_dir = write_claude_tree(root, [{"id": clicked}])
    _switch_as_the_route_does(store, CLAUDE_ENCODED, clicked)
    write_claude_tree(root, [{"id": new}])
    touch(project_dir / f"{new}.jsonl", -60)
    # X's own append spends its stamp.
    touch(project_dir / f"{clicked}.jsonl", -10)

    assert store.resolve_current(CLAUDE_ENCODED) == clicked
    assert store.list_sessions()[0]["session_id"] == clicked
    assert _claude_c(project_dir) == clicked
    assert store.delete_branches(CLAUDE_ENCODED, [clicked, new]) == [new]


def test_kimi_a_return_to_the_clicked_conversation_takes_the_row_back(kimi):
    """The same return through the core's ``pick_current``."""
    store, root = kimi
    clicked = f"session_{new_uuid()}"
    new = f"session_{new_uuid()}"
    write_kimi_tree(root, KIMI_WD, [{"id": clicked}])
    _switch_as_the_route_does(store, KIMI_WD, clicked)
    write_kimi_tree(root, KIMI_WD, [{"id": clicked}, {"id": new}])
    touch(root / "sessions" / KIMI_WD / new / "state.json", -60)
    touch(root / "sessions" / KIMI_WD / clicked / "state.json", -10)

    assert store.resolve_current(KIMI_WD) == clicked
    assert store.list_sessions()[0]["session_id"] == clicked
    assert store.delete_branches(KIMI_WD, [clicked, new]) == [new]


# ------------------------- a running terminal names the row's primary


def _live_terminal_record(
    root, session_id, *, pid=None, cwd=PROJECT_PATH, entrypoint="cli", age_ms=0
):
    """A ``sessions/<pid>.json`` for an interactive terminal on ``session_id``."""
    sessions = root / claude_provider.SESSIONS_DIRNAME
    sessions.mkdir(parents=True, exist_ok=True)
    pid = os.getpid() if pid is None else pid
    (sessions / f"{pid}.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "sessionId": session_id,
                "cwd": cwd,
                "entrypoint": entrypoint,
                "updatedAt": int(time.time() * 1000) - age_ms,
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def claude_pid_identity(monkeypatch):
    """Claim every fixture pid as Claude, the identity a live record needs.

    The fixture's pid is the test process, which is not Claude; the store asks
    ``process_comm`` whether the process at a record's pid is the assistant
    before the record counts as a live terminal (DEF-SERV-359). A test that
    needs a NON-Claude pid omits this fixture.
    """
    monkeypatch.setattr(claude_provider, "process_comm", lambda _pid: "claude")


@pytest.mark.parametrize("snapshot", [False, True], ids=["legacy-pin", "snapshot-pin"])
def test_claude_a_live_terminal_s_conversation_is_the_row_s_primary(
    claude, claude_pid_identity, snapshot
):
    """DEF-SERV-352-CLEAR-PIN-2. ``/clear`` creates the new conversation and
    moves the terminal onto it, and nothing rewrites the pin. A snapshot-less
    pin - the shape every pin in the owner's state file has - used to keep the
    abandoned conversation as the row's primary, and Clean Up kept that one and
    deleted the conversation the terminal was in. The live conversation is
    primary and no branch; the abandoned one is the branch Clean Up may take.
    The new conversation is a metadata-only stub here: it has no message until
    the next turn, and the terminal is already on it."""
    store, root = claude
    abandoned, live = new_uuid(), new_uuid()
    project_dir = write_claude_tree(root, [{"id": abandoned, "turns": 1}])
    touch(project_dir / f"{abandoned}.jsonl", -600)
    state.write_pin(
        "claude", CLAUDE_ENCODED, abandoned, [abandoned] if snapshot else None
    )
    (project_dir / f"{live}.jsonl").write_text(
        json.dumps({"type": "last-prompt", "lastPrompt": "hello"}) + "\n",
        encoding="utf-8",
    )
    touch(project_dir / f"{live}.jsonl", -60)
    _live_terminal_record(root, live)

    assert store.resolve_current(CLAUDE_ENCODED) == live
    row = store.list_sessions()[0]
    assert row["session_id"] == live
    assert row["extra_sessions"] == 1
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == live
    assert [b["session_id"] for b in listing["branches"]] == [abandoned]
    # Clean Up sends the branch ids; the live conversation must survive even a
    # stale list that still names it.
    assert store.delete_branches(CLAUDE_ENCODED, [abandoned, live]) == [abandoned]


def test_claude_a_live_terminal_outranks_a_newer_conversation_stays_a_branch(
    claude, claude_pid_identity
):
    """The live rule outranks the supersede scan and recency, and the branch
    list excludes the live conversation even when it holds messages - the shape
    that makes Clean Up's own list safe."""
    store, root = claude
    abandoned, live, newer = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [
            {"id": abandoned, "turns": 1},
            {"id": live, "turns": 1},
            {"id": newer, "turns": 1},
        ],
    )
    touch(project_dir / f"{abandoned}.jsonl", -900)
    touch(project_dir / f"{live}.jsonl", -300)
    touch(project_dir / f"{newer}.jsonl", -60)
    state.write_pin("claude", CLAUDE_ENCODED, abandoned, [abandoned])
    _live_terminal_record(root, live)

    assert store.resolve_current(CLAUDE_ENCODED) == live
    assert store.list_sessions()[0]["session_id"] == live
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == live
    assert {b["session_id"] for b in listing["branches"]} == {abandoned, newer}
    assert store.delete_branches(CLAUDE_ENCODED, [abandoned, live, newer]) == [
        abandoned,
        newer,
    ]


def test_claude_a_live_conversation_that_is_the_pin_outranks_a_newer_conversation(
    claude,
    claude_pid_identity,
):
    """The terminal runs the pinned conversation and a conversation created
    after the pin holds a message. The live rule outranks the pin's supersede
    snapshot: the row stays on the conversation the terminal is in and Clean Up
    keeps it, instead of deleting it for the newer one."""
    store, root = claude
    live, newer = new_uuid(), new_uuid()
    project_dir = write_claude_tree(root, [{"id": live, "turns": 1}])
    touch(project_dir / f"{live}.jsonl", -600)
    # The pin carries the snapshot a row click writes.
    state.write_pin("claude", CLAUDE_ENCODED, live, [live])
    write_claude_tree(root, [{"id": newer, "turns": 1}])
    touch(project_dir / f"{newer}.jsonl", -30)
    _live_terminal_record(root, live)

    assert store.resolve_current(CLAUDE_ENCODED) == live
    assert store.list_sessions()[0]["session_id"] == live
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == live
    assert [b["session_id"] for b in listing["branches"]] == [newer]
    assert store.delete_branches(CLAUDE_ENCODED, [live, newer]) == [newer]


def test_claude_a_live_conversation_the_pin_snapshot_held_does_not_outrank_it(
    claude, claude_pid_identity
):
    """DEF-PANE-402-BRANCH-CURRENT. A branch pins the fork while the source
    runs in a terminal. The source was in the pin's snapshot, so the pin
    decides the row, and the source stays live: listed as a branch, kept by
    Clean Up. A /clear in that terminal creates a conversation the snapshot
    lacks, and that one takes the row (DEF-SERV-352-CLEAR-PIN-2)."""
    store, root = claude
    source, fork, cleared = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": source, "turns": 1}, {"id": fork, "turns": 1}]
    )
    _live_terminal_record(root, source)
    state.write_pin(
        "claude", CLAUDE_ENCODED, fork, store.project_session_ids(CLAUDE_ENCODED)
    )

    assert store.resolve_current(CLAUDE_ENCODED) == fork
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == fork
    assert [b["session_id"] for b in listing["branches"]] == [source]
    assert store.delete_branches(CLAUDE_ENCODED, [source]) == []

    # /clear: a metadata-only stub until the next turn, the terminal already on it.
    (project_dir / f"{cleared}.jsonl").write_text(
        json.dumps({"type": "last-prompt", "lastPrompt": "hello"}) + "\n",
        encoding="utf-8",
    )
    _live_terminal_record(root, cleared)
    assert store.resolve_current(CLAUDE_ENCODED) == cleared


def test_claude_a_live_stub_that_is_no_branch_is_in_the_pin_snapshot(
    claude, claude_pid_identity
):
    """DEF-PANE-402-BRANCH-CURRENT. Two terminals: one on a /clear stub with no
    message yet, one on the row's current conversation. The stub is no branch,
    so only the store's live ids put it in the snapshot a switch writes;
    without it the stub outranks the chosen conversation and the switch
    answers the stub as current."""
    store, root = claude
    current, chosen, stub = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": current, "turns": 1}, {"id": chosen, "turns": 1}]
    )
    (project_dir / f"{stub}.jsonl").write_text(
        json.dumps({"type": "last-prompt", "lastPrompt": "hello"}) + "\n",
        encoding="utf-8",
    )
    _live_terminal_record(root, stub, pid=os.getpid(), age_ms=5000)
    _live_terminal_record(root, current, pid=os.getppid())
    assert store.resolve_current(CLAUDE_ENCODED) == current

    # The switch route's pin write (core/routes.py make_current).
    state.write_pin(
        "claude", CLAUDE_ENCODED, chosen, store.project_session_ids(CLAUDE_ENCODED)
    )
    assert store.resolve_current(CLAUDE_ENCODED) == chosen


def test_claude_a_live_conversation_started_after_the_pin_takes_its_stamp(
    claude, claude_pid_identity
):
    """DEF-SERV-352-CLEAR-PIN under DEF-SERV-403-SWITCH-STAMP. A switch pins and
    stamps P; a conversation N started after the pin runs in a terminal. The
    listing still gives P's stamp back - it is no newer than the pin - so
    `claude -c` follows N."""
    store, root = claude
    pinned, started = new_uuid(), new_uuid()
    project_dir = write_claude_tree(root, [{"id": pinned, "turns": 1}])
    store.switch(CLAUDE_ENCODED, pinned)
    state.write_pin("claude", CLAUDE_ENCODED, pinned, [pinned])
    write_claude_tree(root, [{"id": started, "turns": 1}])
    _live_terminal_record(root, started)

    store.list_sessions()
    assert (project_dir / f"{pinned}.jsonl").stat().st_mtime <= time.time()
    newest = max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    assert newest.stem == started


def test_claude_a_live_terminal_drops_the_retired_sidecar_pin(
    claude, claude_pid_identity
):
    """DEF-PANE-188 under DEF-SERV-403-SWITCH-STAMP. The retired extension's
    ``.jl-current`` pin carries no time, so the live rule releases no stamp for
    it, but the sidecar still goes: left in place it takes the row back once
    the terminal exits, while `claude -c` resumes the newer conversation."""
    store, root = claude
    pinned, live = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": pinned, "turns": 1}, {"id": live, "turns": 1}]
    )
    sidecar = project_dir / claude_provider.LEGACY_PIN_FILENAME
    sidecar.write_text(pinned, encoding="utf-8")
    _live_terminal_record(root, live)

    assert store.list_sessions()[0]["session_id"] == live
    assert not sidecar.exists()


@pytest.mark.parametrize(
    "record",
    [
        {"pid": 0},
        {"entrypoint": "sdk-cli"},
        {"cwd": "/home/lab/projects/elsewhere"},
    ],
    ids=["dead-pid", "sdk-cli", "other-project"],
)
def test_claude_a_record_that_is_not_a_live_terminal_leaves_resolution_alone(
    claude, claude_pid_identity, record
):
    """Only a live interactive terminal OF THIS PROJECT claims the row. A dead
    pid, a background/SDK record and a terminal in another project leave the
    pin and recency deciding exactly as before."""
    store, root = claude
    pinned, other = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": pinned, "turns": 1}, {"id": other, "turns": 1}]
    )
    touch(project_dir / f"{pinned}.jsonl", -600)
    touch(project_dir / f"{other}.jsonl", -60)
    state.write_pin("claude", CLAUDE_ENCODED, pinned)
    _live_terminal_record(root, other, **record)

    assert store.resolve_current(CLAUDE_ENCODED) == pinned
    state.clear_pin("claude", CLAUDE_ENCODED)
    assert store.resolve_current(CLAUDE_ENCODED) == other


def test_claude_every_live_terminal_s_conversation_is_listed_and_kept(
    claude, claude_pid_identity
):
    """DEF-SERV-358 under the owner ruling of 2026-12-07. Two live terminals on
    different conversations of one project: the newest is the row's primary,
    the older one is listed as a branch and counted as an extra session, as
    the other assistants list theirs, and Clean Up can delete neither. The
    older live conversation used to be removed out from under its terminal."""
    store, root = claude
    older, newer, other = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [
            {"id": older, "turns": 1},
            {"id": newer, "turns": 1},
            {"id": other, "turns": 1},
        ],
    )
    touch(project_dir / f"{older}.jsonl", -900)
    touch(project_dir / f"{newer}.jsonl", -300)
    touch(project_dir / f"{other}.jsonl", -60)
    state.write_pin("claude", CLAUDE_ENCODED, other)
    _live_terminal_record(root, older, pid=os.getpid(), age_ms=5000)
    _live_terminal_record(root, newer, pid=os.getppid())

    assert store.resolve_current(CLAUDE_ENCODED) == newer
    row = store.list_sessions()[0]
    assert row["session_id"] == newer
    assert row["extra_sessions"] == 2
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == newer
    assert {b["session_id"] for b in listing["branches"]} == {older, other}
    # Clean Up sends the branch ids and a stale list may name the current one;
    # both live conversations survive.
    assert store.delete_branches(CLAUDE_ENCODED, [older, newer, other]) == [other]
    assert (project_dir / f"{older}.jsonl").is_file()
    assert (project_dir / f"{newer}.jsonl").is_file()


def test_claude_a_stale_record_on_a_reused_pid_leaves_the_pin_deciding(claude):
    """DEF-SERV-359. Claude never prunes ``sessions/``, so a record left by a
    dead process can name the pid an unrelated live process later gets. Only a
    record whose process is Claude is a live terminal; the reused pid leaves
    the pin, the branch list and Clean Up unchanged."""
    store, root = claude
    pinned, stale = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": pinned, "turns": 1}, {"id": stale, "turns": 1}]
    )
    touch(project_dir / f"{pinned}.jsonl", -600)
    touch(project_dir / f"{stale}.jsonl", -60)
    state.write_pin("claude", CLAUDE_ENCODED, pinned)
    # The test process is alive and is not Claude: the reused-pid shape.
    assert store.owns_pid(os.getpid()) is False
    _live_terminal_record(root, stale)

    assert store.resolve_current(CLAUDE_ENCODED) == pinned
    row = store.list_sessions()[0]
    assert row["session_id"] == pinned
    assert row["extra_sessions"] == 1
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == pinned
    assert [b["session_id"] for b in listing["branches"]] == [stale]
    assert store.delete_branches(CLAUDE_ENCODED, [stale]) == [stale]


def test_claude_off_linux_a_live_pid_alone_names_the_row(claude, monkeypatch):
    """The identity guard is a Linux rule: ``/proc`` is what answers it, and
    ``process_comm`` returns nothing anywhere else. Off Linux the pid-alive
    rule is therefore the whole live rule: a running terminal's conversation
    outranks the newer conversation recency would pick, and Clean Up keeps it
    instead of deleting it."""
    store, root = claude
    live, newer = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": live, "turns": 1}, {"id": newer, "turns": 1}]
    )
    touch(project_dir / f"{live}.jsonl", -600)
    touch(project_dir / f"{newer}.jsonl", -60)
    # The test process is alive; on this host the identity read would answer
    # for it, so the platform is the thing under test here.
    _live_terminal_record(root, live)
    monkeypatch.setattr(sys, "platform", "darwin")

    assert store.resolve_current(CLAUDE_ENCODED) == live
    row = store.list_sessions()[0]
    assert row["session_id"] == live
    listing = store.list_branches(CLAUDE_ENCODED)
    assert listing["current"] == live
    assert [b["session_id"] for b in listing["branches"]] == [newer]
    assert store.delete_branches(CLAUDE_ENCODED, [live, newer]) == [newer]


def test_claude_off_linux_a_live_terminal_s_conversation_is_not_moved(
    claude, monkeypatch, tmp_path
):
    """The move route's live check reads ``/proc`` and finds no process off
    Linux. The store refuses on the live set ``delete_branches`` keeps, so a
    move cannot take the transcript from under its terminal there either."""
    store, root = claude
    live, idle = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": live, "turns": 1}, {"id": idle, "turns": 1}]
    )
    _live_terminal_record(root, live)
    monkeypatch.setattr(sys, "platform", "darwin")
    target = tmp_path / "target"
    target.mkdir()

    with pytest.raises(MoveRefused):
        store.move(CLAUDE_ENCODED, live, str(target))
    assert (project_dir / f"{live}.jsonl").is_file()
    assert store.move(CLAUDE_ENCODED, idle, str(target)) == (
        idle, claude_provider._encode_path(str(target))
    )


# ------------------ pid-record scan cache and cached background roster


def _write_pid_record(root, pid, **fields):
    """Write ``sessions/<pid>.json`` with ``fields`` after ``pid``."""
    sessions = root / claude_provider.SESSIONS_DIRNAME
    sessions.mkdir(parents=True, exist_ok=True)
    path = sessions / f"{pid}.json"
    path.write_text(json.dumps({"pid": pid, **fields}), encoding="utf-8")
    return path


def test_claude_listing_reads_each_pid_record_once_and_none_when_unchanged(
    claude, monkeypatch
):
    """One ``_pid_maps`` scan per listing builds both pid maps, and the
    parsed-record cache stops every unchanged record from being read again;
    touching one record re-reads exactly that one and shows its new value."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    now_ms = int(time.time() * 1000)
    _write_pid_record(
        root, os.getpid(), cwd=PROJECT_PATH, name="First", updatedAt=now_ms
    )
    _write_pid_record(
        root,
        os.getppid(),
        cwd="/home/lab/projects/other",
        name="Other",
        updatedAt=now_ms - 1000,
    )
    _write_pid_record(
        root,
        2**63,
        cwd="/home/lab/projects/third",
        name="Third",
        updatedAt=now_ms - 2000,
    )

    sessions = root / claude_provider.SESSIONS_DIRNAME
    reads: list[str] = []
    real = claude_provider.load_json

    def spy(path):
        if path.parent == sessions:
            reads.append(path.name)
        return real(path)

    monkeypatch.setattr(claude_provider, "load_json", spy)

    scans: list = []
    real_pid_maps = claude_provider._pid_maps

    def pid_maps_spy(path):
        scans.append(path)
        return real_pid_maps(path)

    monkeypatch.setattr(claude_provider, "_pid_maps", pid_maps_spy)

    rows = store.list_sessions()
    assert len(scans) == 1
    assert len(rows) == 1
    assert rows[0]["name"] == "First"
    assert len(reads) == 3
    assert set(reads) == {
        f"{os.getpid()}.json",
        f"{os.getppid()}.json",
        f"{2**63}.json",
    }

    scans.clear()
    reads.clear()
    assert store.list_sessions()[0]["name"] == "First"
    assert len(scans) == 1
    assert reads == []

    _write_pid_record(
        root, os.getpid(), cwd=PROJECT_PATH, name="Second", updatedAt=now_ms
    )
    scans.clear()
    reads.clear()
    assert store.list_sessions()[0]["name"] == "Second"
    assert len(scans) == 1
    assert reads == [f"{os.getpid()}.json"]


def test_claude_pid_record_changes_add_and_delete_reach_the_next_listing(claude):
    """A memoised record is re-read when its mtime or its size changes, an
    added record is picked up, a deleted one is gone and its cache entry
    pruned (a recreated file with the old stat is parsed, not served stale)."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    now_ms = int(time.time() * 1000)
    pid = os.getpid()
    record = _write_pid_record(
        root,
        pid,
        cwd=PROJECT_PATH,
        name="Before",
        bridgeSessionId="bridge-1",
        updatedAt=now_ms,
    )
    row = store.list_sessions()[0]
    assert (row["name"], row["name_source"], row["remote_control"]) == (
        "Before",
        "session",
        True,
    )
    first = record.stat()

    # Same byte size, later mtime: only the mtime can reveal the rewrite.
    mtime2 = first.st_mtime_ns + 1_000_000
    record.write_text(
        json.dumps(
            {
                "pid": pid,
                "cwd": PROJECT_PATH,
                "name": "After1",
                "bridgeSessionId": "bridge-1",
                "updatedAt": now_ms,
            }
        ),
        encoding="utf-8",
    )
    assert record.stat().st_size == first.st_size
    os.utime(record, ns=(first.st_atime_ns, mtime2))
    row = store.list_sessions()[0]
    assert row["name"] == "After1"

    # Different size, the cached mtime restored: only the size reveals it.
    record.write_text(
        json.dumps(
            {
                "pid": pid,
                "cwd": PROJECT_PATH,
                "name": "After2-larger",
                "bridgeSessionId": "",
                "updatedAt": now_ms,
            }
        ),
        encoding="utf-8",
    )
    assert record.stat().st_size != first.st_size
    os.utime(record, ns=(first.st_atime_ns, mtime2))
    row = store.list_sessions()[0]
    assert (row["name"], row["remote_control"]) == ("After2-larger", False)

    # Added record wins on updatedAt and says what it carries.
    added_pid = os.getppid()
    added = _write_pid_record(
        root,
        added_pid,
        cwd=PROJECT_PATH,
        name="Added",
        bridgeSessionId="bridge-2",
        updatedAt=now_ms + 1000,
    )
    row = store.list_sessions()[0]
    assert (row["name"], row["remote_control"]) == ("Added", True)
    added_stat = added.stat()

    # Deleted record is gone: the row falls back to the older record.
    added.unlink()
    row = store.list_sessions()[0]
    assert (row["name"], row["remote_control"]) == ("After2-larger", False)

    # The vanished entry was pruned: a recreated file with the same stat is
    # read again instead of answered from the old entry.
    added.write_text(
        json.dumps(
            {
                "pid": added_pid,
                "cwd": PROJECT_PATH,
                "name": "Again",
                "bridgeSessionId": "bridge-2",
                "updatedAt": now_ms + 1000,
            }
        ),
        encoding="utf-8",
    )
    assert added.stat().st_size == added_stat.st_size
    os.utime(added, ns=(added_stat.st_atime_ns, added_stat.st_mtime_ns))
    assert store.list_sessions()[0]["name"] == "Again"


def test_claude_pid_record_name_labels_the_row_without_a_custom_title(claude):
    """The pid record's ``name`` is Claude's own label and names the row when
    the transcript carries no ``/rename`` custom title; a custom title wins."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    _write_pid_record(
        root,
        os.getpid(),
        cwd=PROJECT_PATH,
        name="Named in pid",
        updatedAt=int(time.time() * 1000),
    )
    row = store.list_sessions()[0]
    assert (row["name"], row["name_source"]) == ("Named in pid", "session")

    write_claude_tree(
        root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1, "title": "Renamed"}]
    )
    row = store.list_sessions()[0]
    assert (row["name"], row["name_source"]) == ("Renamed", "session")


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({}, True),
        ({"pid": 2**63}, False),
        ({"bridgeSessionId": ""}, False),
        ({"bridgeSessionId": None}, False),
        (
            {
                "updatedAt": int(time.time() * 1000)
                - claude_provider.REMOTE_CONTROL_FRESH_MS
                - 60_000
            },
            False,
        ),
    ],
    ids=["bridged-fresh", "dead-pid", "empty-bridge", "no-bridge", "stale-record"],
)
def test_claude_remote_control_needs_live_pid_bridge_and_fresh_record(
    claude, overrides, expected
):
    """``remote_control`` is a live pid AND a non-empty ``bridgeSessionId``
    AND a record fresh within ``REMOTE_CONTROL_FRESH_MS`` - any one missing
    clears it."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    record = {
        "pid": os.getpid(),
        "cwd": PROJECT_PATH,
        "name": "Bridge",
        "bridgeSessionId": "bridge-1",
        "updatedAt": int(time.time() * 1000),
    }
    record.update(overrides)
    pid = record.pop("pid")
    _write_pid_record(root, pid, **record)
    row = store.list_sessions()[0]
    assert row["remote_control"] is expected


def stub_claude_monotonic(monkeypatch, clock_now: list[float]) -> None:
    """Point ``claude_provider.time.monotonic`` at ``clock_now[0]``."""

    class StubTime:
        monotonic = staticmethod(lambda: clock_now[0])
        time = staticmethod(time.time)

    monkeypatch.setattr(claude_provider, "time", StubTime)


def capture_bg_refresh_attempts(
    monkeypatch,
) -> tuple[list[threading.Thread], list[int]]:
    """Record every background refresh attempt and each thread it starts."""
    started: list[threading.Thread] = []
    attempts: list[int] = []

    def start():
        attempts.append(1)
        thread = REAL_BG_AGENTS_START()
        if thread is not None:
            started.append(thread)
        return thread

    monkeypatch.setattr(claude_provider, "_bg_agents_start_refresh", start)
    return started, attempts


def capture_bg_refreshes(monkeypatch) -> list[threading.Thread]:
    """Record every background roster refresh the code under test starts."""
    started, _attempts = capture_bg_refresh_attempts(monkeypatch)
    return started


def join_bg_refreshes(started: list[threading.Thread]) -> None:
    """Wait for every recorded refresh thread; raise rather than leak one."""
    for thread in started:
        thread.join(5)
        if thread.is_alive():
            raise TimeoutError("bg-agents refresh thread did not finish")


def test_claude_listing_reuses_a_fresh_bg_agent_snapshot_and_refreshes_stale(
    claude, monkeypatch
):
    """A fresh snapshot serves the row's background marker with no spawn, no
    refresh attempt and no refresh thread; a stale snapshot is served
    immediately, one background refresh starts, and the next listing sees the
    refreshed roster."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    clock = [100.0]
    calls: list = []
    entered = threading.Event()

    def fake_bg_agents(binary=None):
        calls.append(binary)
        entered.set()
        return {sid: "fresh123"}

    stub_claude_monotonic(monkeypatch, clock)
    monkeypatch.setattr(claude_provider, "bg_agents", fake_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started, attempts = capture_bg_refresh_attempts(monkeypatch)
    monkeypatch.setattr(
        claude_provider, "_bg_agents_cache", (clock[0], {sid: "cached12"})
    )

    try:
        row = store.list_sessions()[0]
        assert started == []
        assert attempts == []
        assert calls == []
        assert row["bg_id"] == "cached12"

        clock[0] += claude_provider.BG_AGENTS_STALE_AFTER_S
        row = store.list_sessions()[0]
        assert started == []
        assert attempts == []
        assert calls == []
        assert row["bg_id"] == "cached12"

        clock[0] += 0.001
        row = store.list_sessions()[0]
        assert row["bg_id"] == "cached12"
        assert len(started) == 1
        assert len(attempts) == 1
        assert entered.wait(5), "background refresh did not start"
        assert calls == [None]
    finally:
        join_bg_refreshes(started)
    stamp, roster = claude_provider._bg_agents_cache
    assert roster == {sid: "fresh123"}
    assert stamp == clock[0]
    try:
        row = store.list_sessions()[0]
        assert row["bg_id"] == "fresh123"
        assert calls == [None]
        assert len(started) == 1
        assert len(attempts) == 1
    finally:
        join_bg_refreshes(started)


def test_claude_listing_and_branches_share_a_roster_snapshot_without_spawning(
    claude, monkeypatch
):
    """The context menu's branches fetch and the listing share one roster
    snapshot: a fresh snapshot is served as is by both without spawning or
    starting a refresh; a stale menu read serves the old markers and still
    starts no refresh or spawn; without ``include_extras`` the branch carries
    no ``bg_id``; an absent snapshot spawns synchronously once for the menu
    reader and the next listing shares the stamped snapshot."""
    store, root = claude
    current, branch = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": current, "cwd": PROJECT_PATH}, {"id": branch, "cwd": PROJECT_PATH}],
    )
    touch(project_dir / f"{current}.jsonl", 0)
    touch(project_dir / f"{branch}.jsonl", -600)
    clock = [100.0]
    calls: list = []

    def fake_bg_agents(binary=None):
        calls.append(binary)
        return {current: "freshcur", branch: "freshbrn"}

    stub_claude_monotonic(monkeypatch, clock)
    monkeypatch.setattr(claude_provider, "bg_agents", fake_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started, attempts = capture_bg_refresh_attempts(monkeypatch)
    monkeypatch.setattr(
        claude_provider,
        "_bg_agents_cache",
        (clock[0], {current: "cachedcur", branch: "cachedbrn"}),
    )

    row = store.list_sessions()[0]
    listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
    assert started == []
    assert attempts == []
    assert calls == []
    assert row["bg_id"] == "cachedcur"
    assert listing["current"] == current
    assert [b["bg_id"] for b in listing["branches"]] == ["cachedbrn"]

    plain = store.list_branches(CLAUDE_ENCODED, include_extras=False)
    assert attempts == []
    assert calls == []
    assert [b["bg_id"] for b in plain["branches"]] == [None]

    clock[0] += claude_provider.BG_AGENTS_STALE_AFTER_S + 1.0
    stale_listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
    assert [b["bg_id"] for b in stale_listing["branches"]] == ["cachedbrn"]
    assert started == []
    assert attempts == []
    assert calls == []
    assert claude_provider._bg_agents_cache == (
        100.0,
        {current: "cachedcur", branch: "cachedbrn"},
    )

    clock[0] += 1.0
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", None)
    listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
    assert calls == [None]
    assert started == []
    assert attempts == []
    assert [b["bg_id"] for b in listing["branches"]] == ["freshbrn"]
    stamp, roster = claude_provider._bg_agents_cache
    assert roster == {current: "freshcur", branch: "freshbrn"}
    assert stamp == clock[0]
    row = store.list_sessions()[0]
    assert row["bg_id"] == "freshcur"
    assert calls == [None]
    assert started == []
    assert attempts == []


def test_claude_listing_refreshes_an_absent_bg_agent_snapshot(claude, monkeypatch):
    """With no roster snapshot at all, the listing spawns once synchronously,
    starts no background thread, stamps the snapshot and marks the row from the
    new roster."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    clock = [100.0]
    calls: list = []

    def fake_bg_agents(binary=None):
        calls.append(binary)
        return {sid: "fresh123"}

    stub_claude_monotonic(monkeypatch, clock)
    monkeypatch.setattr(claude_provider, "bg_agents", fake_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started, attempts = capture_bg_refresh_attempts(monkeypatch)
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", None)

    row = store.list_sessions()[0]
    assert calls == [None]
    assert started == []
    assert attempts == []
    stamp, roster = claude_provider._bg_agents_cache
    assert roster == {sid: "fresh123"}
    assert stamp == clock[0]
    assert row["bg_id"] == "fresh123"


def test_claude_listing_serves_a_stale_snapshot_while_the_refresh_runs(
    claude, monkeypatch
):
    """A stale listing returns the old row marker at once while the background
    refresh is blocked inside ``claude agents --json``; the refresh is one
    named daemon thread and stamps the fresh roster once released."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    calls: list = []
    entered = threading.Event()
    release = threading.Event()

    def blocked_bg_agents(binary=None):
        calls.append(binary)
        entered.set()
        if not release.wait(5):
            raise TimeoutError("bg_agents gate timed out")
        return {sid: "fresh123"}

    monkeypatch.setattr(claude_provider, "bg_agents", blocked_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started = capture_bg_refreshes(monkeypatch)
    monkeypatch.setattr(
        claude_provider,
        "_bg_agents_cache",
        (
            time.monotonic() - claude_provider.BG_AGENTS_STALE_AFTER_S - 1.0,
            {sid: "stale123"},
        ),
    )

    try:
        row = store.list_sessions()[0]
        assert row["bg_id"] == "stale123"
        assert len(started) == 1
        assert started[0].daemon is True
        assert started[0].name == "claude-bg-agents-refresh"
        assert entered.wait(5), "background refresh did not start"
        assert started[0].is_alive()
        assert calls == [None]
        assert claude_provider._bg_agents_cache[1] == {sid: "stale123"}
    finally:
        release.set()
        join_bg_refreshes(started)
    stamp, roster = claude_provider._bg_agents_cache
    assert roster == {sid: "fresh123"}
    assert time.monotonic() - stamp <= claude_provider.BG_AGENTS_CACHE_MAX_AGE_S


def test_claude_second_read_during_an_inflight_bg_agent_refresh_spawns_none(
    claude, monkeypatch
):
    """While one background refresh is blocked, a second listing and a stale
    menu read serve the old snapshot and start no second refresh."""
    store, root = claude
    current, branch = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": current, "cwd": PROJECT_PATH}, {"id": branch, "cwd": PROJECT_PATH}],
    )
    touch(project_dir / f"{current}.jsonl", 0)
    touch(project_dir / f"{branch}.jsonl", -600)
    calls: list = []
    entered = threading.Event()
    release = threading.Event()

    def blocked_bg_agents(binary=None):
        calls.append(binary)
        entered.set()
        if not release.wait(5):
            raise TimeoutError("bg_agents gate timed out")
        return {current: "freshcur", branch: "freshbrn"}

    monkeypatch.setattr(claude_provider, "bg_agents", blocked_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started = capture_bg_refreshes(monkeypatch)
    monkeypatch.setattr(
        claude_provider,
        "_bg_agents_cache",
        (
            time.monotonic() - claude_provider.BG_AGENTS_STALE_AFTER_S - 1.0,
            {current: "stale-cur", branch: "stale-brn"},
        ),
    )

    try:
        row = store.list_sessions()[0]
        assert row["bg_id"] == "stale-cur"
        assert len(started) == 1
        assert entered.wait(5), "background refresh did not start"

        second = store.list_sessions()[0]
        assert second["bg_id"] == "stale-cur"
        listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
        assert [b["bg_id"] for b in listing["branches"]] == ["stale-brn"]
        assert len(started) == 1
        assert calls == [None]
    finally:
        release.set()
        join_bg_refreshes(started)
    assert len(started) == 1
    assert calls == [None]
    stamp, roster = claude_provider._bg_agents_cache
    assert roster == {current: "freshcur", branch: "freshbrn"}
    assert time.monotonic() - stamp <= claude_provider.BG_AGENTS_CACHE_MAX_AGE_S


def test_claude_stale_menu_read_serves_old_markers_without_starting_a_refresh(
    claude, monkeypatch
):
    """A stale context-menu branches fetch returns the old branch markers at
    once, starts no background refresh and spawns nothing; the sessions listing
    is the only path that triggers a background refresh."""
    store, root = claude
    current, branch = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": current, "cwd": PROJECT_PATH}, {"id": branch, "cwd": PROJECT_PATH}],
    )
    touch(project_dir / f"{current}.jsonl", 0)
    touch(project_dir / f"{branch}.jsonl", -600)
    calls: list = []

    def fake_bg_agents(binary=None):
        calls.append(binary)
        return {current: "freshcur", branch: "freshbrn"}

    monkeypatch.setattr(claude_provider, "bg_agents", fake_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started, attempts = capture_bg_refresh_attempts(monkeypatch)
    stale_snapshot = (
        time.monotonic() - claude_provider.BG_AGENTS_STALE_AFTER_S - 1.0,
        {current: "stale-cur", branch: "stale-brn"},
    )
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", stale_snapshot)

    listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
    assert [b["bg_id"] for b in listing["branches"]] == ["stale-brn"]
    assert calls == []
    assert started == []
    assert attempts == []
    assert claude_provider._bg_agents_cache == stale_snapshot

    plain = store.list_branches(CLAUDE_ENCODED, include_extras=False)
    assert [b["bg_id"] for b in plain["branches"]] == [None]
    assert calls == []
    assert started == []
    assert attempts == []


def test_claude_stop_during_an_inflight_bg_agent_refresh_discards_its_roster(
    claude, tmp_path, monkeypatch
):
    """A refresh that began before a successful stop returns its pre-stop
    roster but must not stamp it, so the stopped agent's marker cannot
    reappear."""
    store, root = claude
    session_id = new_uuid()
    write_claude_tree(root, [{"id": session_id, "cwd": PROJECT_PATH, "turns": 1}])
    record = worker_record(root, session_id)
    binary = fake_claude_stop(tmp_path, record)
    calls: list = []
    entered = threading.Event()
    release = threading.Event()

    def blocked_bg_agents(binary=None):
        calls.append(binary)
        entered.set()
        if not release.wait(5):
            raise TimeoutError("bg_agents gate timed out")
        return {session_id: "abcd1234"}

    monkeypatch.setattr(claude_provider, "bg_agents", blocked_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started = capture_bg_refreshes(monkeypatch)
    monkeypatch.setattr(
        claude_provider,
        "_bg_agents_cache",
        (
            time.monotonic() - claude_provider.BG_AGENTS_STALE_AFTER_S - 1.0,
            {session_id: "abcd1234"},
        ),
    )

    try:
        row = store.list_sessions()[0]
        assert row["bg_id"] == "abcd1234"
        assert len(started) == 1
        assert entered.wait(5), "background refresh did not start"
        assert REAL_STOP_BG_AGENT(binary, "abcd1234", session_id) is True
        assert not record.exists()
        assert claude_provider._bg_agents_cache is None
    finally:
        release.set()
        join_bg_refreshes(started)
    assert claude_provider._bg_agents_cache is None


def test_claude_absent_bg_agent_snapshot_refreshes_synchronously_for_both_readers(
    claude, monkeypatch
):
    """With no snapshot, whichever reader asks first spawns ``claude agents
    --json`` synchronously and stamps it; the other reader shares that fresh
    snapshot without spawning or starting a refresh, with the menu reader
    first just as with the listing first."""
    store, root = claude
    current, branch = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": current, "cwd": PROJECT_PATH}, {"id": branch, "cwd": PROJECT_PATH}],
    )
    touch(project_dir / f"{current}.jsonl", 0)
    touch(project_dir / f"{branch}.jsonl", -600)
    clock = [100.0]
    calls: list = []

    def fake_bg_agents(binary=None):
        calls.append(binary)
        return {current: "freshcur", branch: "freshbrn"}

    stub_claude_monotonic(monkeypatch, clock)
    monkeypatch.setattr(claude_provider, "bg_agents", fake_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started, attempts = capture_bg_refresh_attempts(monkeypatch)
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", None)

    row = store.list_sessions()[0]
    assert calls == [None]
    assert started == []
    assert attempts == []
    assert row["bg_id"] == "freshcur"
    stamp, roster = claude_provider._bg_agents_cache
    assert roster == {current: "freshcur", branch: "freshbrn"}
    assert stamp == clock[0]
    listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
    assert calls == [None]
    assert attempts == []
    assert [b["bg_id"] for b in listing["branches"]] == ["freshbrn"]

    clock[0] += 1.0
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", None)
    listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
    assert calls == [None, None]
    assert started == []
    assert attempts == []
    assert [b["bg_id"] for b in listing["branches"]] == ["freshbrn"]
    stamp, roster = claude_provider._bg_agents_cache
    assert roster == {current: "freshcur", branch: "freshbrn"}
    assert stamp == clock[0]
    row = store.list_sessions()[0]
    assert calls == [None, None]
    assert started == []
    assert attempts == []
    assert row["bg_id"] == "freshcur"


@pytest.mark.parametrize(
    "refresh_latency",
    [
        0.0,
        claude_provider.BG_AGENTS_TIMEOUT_S,
        claude_provider.BG_AGENTS_TIMEOUT_S + 0.05,
    ],
)
def test_claude_bg_agent_snapshot_stays_within_the_bound_under_the_panel_poll(
    claude, monkeypatch, refresh_latency
):
    """With a stubbed clock, 30 s polls, menu opens at varied phases including
    during an in-flight refresh and just before a poll, and an off-phase manual
    listing read, every served poll, menu and off-phase age stays within
    BG_AGENTS_CACHE_MAX_AGE_S; menu reads start no refresh and every listing
    read past the stale threshold starts exactly one. ``refresh_latency`` runs
    from zero up to BG_AGENTS_TIMEOUT_S plus the small subprocess overrun the
    comment allows."""
    store, root = claude
    current, branch = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root,
        [{"id": current, "cwd": PROJECT_PATH}, {"id": branch, "cwd": PROJECT_PATH}],
    )
    touch(project_dir / f"{current}.jsonl", 0)
    touch(project_dir / f"{branch}.jsonl", -600)
    clock = [0.0]
    stamps: dict[str, float] = {}
    calls: list = []
    seq = [0]
    entered = threading.Event()
    release = threading.Event()

    def fake_bg_agents(binary=None):
        calls.append(binary)
        entered.set()
        if not release.wait(5):
            raise TimeoutError("bg_agents gate timed out")
        release.clear()
        seq[0] += 1
        marker = f"gen{seq[0]}"
        stamps[marker] = clock[0]
        return {current: marker, branch: marker}

    stub_claude_monotonic(monkeypatch, clock)
    monkeypatch.setattr(claude_provider, "bg_agents", fake_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started, attempts = capture_bg_refresh_attempts(monkeypatch)
    monkeypatch.setattr(claude_provider, "_bg_agents_cache", None)

    poll_ages: list[float] = []
    menu_ages: list[float] = []
    off_phase_ages: list[float] = []

    def menu_age(at: float) -> float:
        clock[0] = at
        before_attempts = len(attempts)
        before_started = len(started)
        listing = store.list_branches(CLAUDE_ENCODED, include_extras=True)
        assert len(attempts) == before_attempts
        assert len(started) == before_started
        marker = next(
            b["bg_id"] for b in listing["branches"] if b["session_id"] == branch
        )
        return at - stamps[marker]

    def listing_age(at: float) -> tuple[float, bool]:
        clock[0] = at
        before_attempts = len(attempts)
        before_started = len(started)
        row = store.list_sessions()[0]
        age = at - stamps[row["bg_id"]]
        progressed = len(attempts) - before_attempts
        if age > claude_provider.BG_AGENTS_STALE_AFTER_S:
            assert progressed == 1
            assert len(started) == before_started + 1
        else:
            assert progressed == 0
            assert len(started) == before_started
        return age, progressed == 1

    def in_flight_and_finish(at: float, phases: tuple[float, ...]) -> None:
        assert entered.wait(5), "background refresh did not start"
        entered.clear()
        for phase in phases:
            menu_ages.append(menu_age(at + phase))
        clock[0] = at + refresh_latency
        release.set()
        join_bg_refreshes(started[-1:])
        assert claude_provider._bg_agents_cache[0] == pytest.approx(
            at + refresh_latency
        )

    def run_sync_listing(at: float) -> dict:
        clock[0] = at
        holder: dict = {}

        def read():
            holder["row"] = store.list_sessions()[0]

        reader = threading.Thread(target=read)
        reader.start()
        try:
            assert entered.wait(5), "synchronous refresh did not start"
            entered.clear()
            clock[0] = at + refresh_latency
            release.set()
            reader.join(5)
            if reader.is_alive():
                raise TimeoutError("synchronous listing read did not finish")
        finally:
            if reader.is_alive():
                release.set()
                reader.join(5)
        return holder["row"]

    try:
        # A snapshot stamped at t=0: the poll at 30 triggers a refresh whose
        # in-flight reads serve up to 30 + refresh_latency.
        monkeypatch.setattr(
            claude_provider,
            "_bg_agents_cache",
            (0.0, {current: "gen0", branch: "gen0"}),
        )
        stamps["gen0"] = 0.0

        age, triggered = listing_age(30.0)
        assert triggered and age == pytest.approx(30.0)
        poll_ages.append(age)
        in_flight_and_finish(30.0, (refresh_latency / 2.0, refresh_latency))

        age, triggered = listing_age(60.0)
        assert triggered and age == pytest.approx(30.0 - refresh_latency)
        poll_ages.append(age)
        in_flight_and_finish(60.0, (refresh_latency / 2.0, refresh_latency))

        menu_ages.append(menu_age(89.9))
        age, triggered = listing_age(90.0)
        assert triggered and age == pytest.approx(30.0 - refresh_latency)
        poll_ages.append(age)
        in_flight_and_finish(90.0, (refresh_latency / 2.0, refresh_latency))

        # An off-phase manual listing read refreshes an absent snapshot at
        # t=10; the poll at 30 then sees that stamp at 30 - (10 + latency).
        monkeypatch.setattr(claude_provider, "_bg_agents_cache", None)
        before_calls = len(calls)
        row = run_sync_listing(10.0)
        assert len(calls) == before_calls + 1
        marker = row["bg_id"]
        assert stamps[marker] == pytest.approx(10.0 + refresh_latency)
        off_phase_ages.append(clock[0] - stamps[marker])

        age, triggered = listing_age(30.0)
        assert age == pytest.approx(20.0 - refresh_latency)
        poll_ages.append(age)
        if triggered:
            in_flight_and_finish(30.0, (refresh_latency / 2.0,))

        age, triggered = listing_age(40.0)
        assert triggered
        off_phase_ages.append(age)
        in_flight_and_finish(40.0, (refresh_latency / 2.0,))

        age, triggered = listing_age(60.0)
        assert age == pytest.approx(20.0 - refresh_latency)
        poll_ages.append(age)
        if triggered:
            in_flight_and_finish(60.0, (refresh_latency / 2.0,))

        menu_ages.append(menu_age(89.9))
        age, triggered = listing_age(90.0)
        assert triggered
        poll_ages.append(age)
        in_flight_and_finish(90.0, (refresh_latency / 2.0, refresh_latency))

        age, triggered = listing_age(120.0)
        assert triggered and age == pytest.approx(30.0 - refresh_latency)
        poll_ages.append(age)
        in_flight_and_finish(120.0, (refresh_latency / 2.0,))
    finally:
        release.set()
        join_bg_refreshes(started)

    allowance = max(0.0, refresh_latency - claude_provider.BG_AGENTS_TIMEOUT_S)
    all_ages = poll_ages + menu_ages + off_phase_ages
    assert all_ages
    assert max(all_ages) <= claude_provider.BG_AGENTS_CACHE_MAX_AGE_S + allowance
    assert min(all_ages) >= 0.0
    assert len(attempts) == len(started) == 8
    assert calls == [None] * 9


def test_claude_bg_agent_refresh_failure_releases_the_single_flight_flag(
    claude, monkeypatch
):
    """A worker whose ``claude agents --json`` raises stamps nothing, lets no
    exception escape and releases the single-flight flag for the next read."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    calls: list = []
    errors: list = []
    entered = threading.Event()

    def failing_bg_agents(binary=None):
        calls.append(binary)
        entered.set()
        raise RuntimeError("claude agents failed")

    monkeypatch.setattr(claude_provider, "bg_agents", failing_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    monkeypatch.setattr(threading, "excepthook", errors.append)
    started = capture_bg_refreshes(monkeypatch)
    monkeypatch.setattr(
        claude_provider,
        "_bg_agents_cache",
        (
            time.monotonic() - claude_provider.BG_AGENTS_STALE_AFTER_S - 1.0,
            {sid: "stale123"},
        ),
    )

    try:
        row = store.list_sessions()[0]
        assert row["bg_id"] == "stale123"
        assert len(started) == 1
        assert entered.wait(5), "background refresh did not start"
        join_bg_refreshes(started)
        assert calls == [None]
        assert errors == []
        assert claude_provider._bg_agents_refreshing is False
        assert claude_provider._bg_agents_cache[1] == {sid: "stale123"}
        second = store.list_sessions()[0]
        assert second["bg_id"] == "stale123"
        assert len(started) == 2
    finally:
        join_bg_refreshes(started)
    assert errors == []
    assert calls == [None, None]


def test_claude_bg_agent_thread_start_failure_releases_the_single_flight_flag(
    claude, monkeypatch
):
    """When starting the refresh thread raises, the single-flight flag is
    released and the next stale read starts the refresh."""
    store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    calls: list = []
    entered = threading.Event()

    def fake_bg_agents(binary=None):
        calls.append(binary)
        entered.set()
        return {sid: "fresh123"}

    monkeypatch.setattr(claude_provider, "bg_agents", fake_bg_agents)
    monkeypatch.setattr(claude_provider, "bg_agents_cached", REAL_BG_AGENTS_CACHED)
    monkeypatch.setattr(claude_provider, "_bg_agents_refresh", REAL_BG_AGENTS_REFRESH)
    started = capture_bg_refreshes(monkeypatch)
    monkeypatch.setattr(
        claude_provider,
        "_bg_agents_cache",
        (
            time.monotonic() - claude_provider.BG_AGENTS_STALE_AFTER_S - 1.0,
            {sid: "stale123"},
        ),
    )
    real_start = threading.Thread.start
    attempts = [0]

    def failing_start(thread):
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("cannot start thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", failing_start)

    try:
        row = store.list_sessions()[0]
        assert row["bg_id"] == "stale123"
        assert attempts[0] == 1
        assert started == []
        assert claude_provider._bg_agents_refreshing is False
        row = store.list_sessions()[0]
        assert row["bg_id"] == "stale123"
        assert attempts[0] == 2
        assert len(started) == 1
        assert entered.wait(5), "background refresh did not start"
        assert calls == [None]
    finally:
        join_bg_refreshes(started)
    assert claude_provider._bg_agents_refreshing is False
    assert calls == [None]


def test_claude_live_terminal_scan_reads_pid_records_once_across_calls(
    claude, claude_pid_identity, monkeypatch
):
    """Two live-terminal scans of an unchanged directory share the parsed
    records: the first reads each pid file once, the second reads none, and
    both return the identical map."""
    _store, root = claude
    sid = new_uuid()
    _live_terminal_record(root, sid, pid=os.getpid())
    _write_pid_record(
        root, os.getppid(), cwd=PROJECT_PATH, name="Other", updatedAt=1
    )

    sessions = root / claude_provider.SESSIONS_DIRNAME
    reads: list[str] = []
    real = claude_provider.load_json

    def spy(path):
        if path.parent == sessions:
            reads.append(path.name)
        return real(path)

    monkeypatch.setattr(claude_provider, "load_json", spy)

    first = claude_provider._live_terminal_by_cwd(root)
    assert len(reads) == 2
    reads.clear()
    second = claude_provider._live_terminal_by_cwd(root)
    assert reads == []
    assert second == first
    assert list(first) == [PROJECT_PATH]
    assert len(first[PROJECT_PATH]) == 1
    assert first[PROJECT_PATH][0]["session_id"] == sid


def test_claude_pid_record_cache_is_scoped_to_its_root(claude, scratch_stores):
    """The same pid filename under two roots never serves one root's parsed
    record for the other, even when both files share an identical stat; a
    scratch tree cannot leak into the next."""
    _store, root = claude
    other = scratch_stores / "other-claude"
    first = _write_pid_record(
        root, os.getpid(), cwd=PROJECT_PATH, name="Root A", updatedAt=1
    )
    second = _write_pid_record(
        other, os.getpid(), cwd=PROJECT_PATH, name="Root B", updatedAt=2
    )
    first_stat = first.stat()
    os.utime(second, ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns))
    assert second.stat().st_size == first_stat.st_size
    assert second.stat().st_mtime_ns == first_stat.st_mtime_ns
    assert (
        claude_provider._session_state_by_cwd(root)[PROJECT_PATH]["name"]
        == "Root A"
    )
    assert (
        claude_provider._session_state_by_cwd(other)[PROJECT_PATH]["name"]
        == "Root B"
    )
    assert (
        claude_provider._session_state_by_cwd(root)[PROJECT_PATH]["name"]
        == "Root A"
    )


def test_claude_live_terminal_liveness_is_recomputed_per_scan(
    claude, claude_pid_identity, monkeypatch
):
    """An unchanged pid record is never re-parsed, but its pid liveness is
    recomputed on every scan: once the process is gone the terminal drops with
    no read of the file."""
    _store, root = claude
    sid = new_uuid()
    _live_terminal_record(root, sid, pid=os.getpid())

    sessions = root / claude_provider.SESSIONS_DIRNAME
    reads: list[str] = []
    real = claude_provider.load_json

    def spy(path):
        if path.parent == sessions:
            reads.append(path.name)
        return real(path)

    monkeypatch.setattr(claude_provider, "load_json", spy)

    first = claude_provider._live_terminal_by_cwd(root)
    assert [r["session_id"] for r in first[PROJECT_PATH]] == [sid]
    assert reads == [f"{os.getpid()}.json"]

    reads.clear()
    monkeypatch.setattr(claude_provider, "pid_alive", lambda _pid: False)
    assert claude_provider._live_terminal_by_cwd(root) == {}
    assert reads == []


def test_claude_remote_control_freshness_is_recomputed_per_scan(claude, monkeypatch):
    """An unchanged bridged record's freshness is recomputed from the clock on
    every scan: past ``REMOTE_CONTROL_FRESH_MS`` the flag clears with no read
    of the file."""
    _store, root = claude
    sid = new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])

    class Clock:
        def __init__(self):
            self.now = time.time()

        def time(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr(claude_provider, "time", clock)
    _write_pid_record(
        root,
        os.getpid(),
        cwd=PROJECT_PATH,
        name="Bridge",
        bridgeSessionId="bridge-1",
        updatedAt=int(clock.now * 1000),
    )

    sessions = root / claude_provider.SESSIONS_DIRNAME
    reads: list[str] = []
    real = claude_provider.load_json

    def spy(path):
        if path.parent == sessions:
            reads.append(path.name)
        return real(path)

    monkeypatch.setattr(claude_provider, "load_json", spy)

    states = claude_provider._session_state_by_cwd(root)
    assert states[PROJECT_PATH]["remote_control"] is True
    assert reads == [f"{os.getpid()}.json"]

    reads.clear()
    clock.now += claude_provider.REMOTE_CONTROL_FRESH_MS / 1000 + 60
    states = claude_provider._session_state_by_cwd(root)
    assert states[PROJECT_PATH]["remote_control"] is False
    assert reads == []


def test_claude_concurrent_pid_record_scans_parse_each_file_once(
    claude, claude_pid_identity, monkeypatch
):
    """Two overlapping ``_pid_maps`` scans serialise on the record lock: the
    first parses each file once while the second waits behind it, and both
    return the same maps with no second parse."""
    _store, root = claude
    sid = new_uuid()
    now_ms = int(time.time() * 1000)
    _write_pid_record(
        root,
        os.getpid(),
        cwd=PROJECT_PATH,
        name="Live",
        sessionId=sid,
        entrypoint="cli",
        updatedAt=now_ms,
    )
    _write_pid_record(
        root,
        os.getppid(),
        cwd="/home/lab/projects/other",
        name="Other",
        updatedAt=now_ms - 1000,
    )

    sessions = root / claude_provider.SESSIONS_DIRNAME
    parsed: list[str] = []
    first_parse = threading.Event()
    release = threading.Event()
    real = claude_provider.load_json

    def gated(path):
        if path.parent == sessions:
            parsed.append(path.name)
            if not first_parse.is_set():
                first_parse.set()
                if not release.wait(5):
                    raise TimeoutError("pid record parse gate timed out")
        return real(path)

    monkeypatch.setattr(claude_provider, "load_json", gated)

    results: list = []

    def scan():
        results.append(claude_provider._pid_maps(root))

    first = threading.Thread(target=scan)
    first.start()
    try:
        assert first_parse.wait(5), "first scan did not reach the parser"
        second = threading.Thread(target=scan)
        second.start()
        assert claude_provider._pid_record_lock.locked()
    finally:
        release.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert len(parsed) == 2
    assert set(parsed) == {f"{os.getpid()}.json", f"{os.getppid()}.json"}
    assert len(results) == 2
    assert results[0] == results[1]


# ------------------- conversation liveness shares the pid-record cache


def test_claude_conversation_liveness_needs_matching_session_and_alive_pid(claude):
    """True only for a record whose sessionId matches and whose pid is an int
    that is alive right now; another conversation, a dead pid, malformed
    records and a missing sessions directory all answer False."""
    _store, root = claude
    sid, dead_sid = new_uuid(), new_uuid()
    # No sessions directory at all.
    assert claude_provider._conversation_is_live(sid) is False

    sessions = root / claude_provider.SESSIONS_DIRNAME
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": sid}), encoding="utf-8"
    )
    (sessions / f"{2**63}.json").write_text(
        json.dumps({"pid": 2**63, "sessionId": dead_sid}), encoding="utf-8"
    )
    # Malformed, non-dict and non-.json files are skipped, not fatal.
    (sessions / "bad.json").write_text("{not json", encoding="utf-8")
    (sessions / "list.json").write_text("[]", encoding="utf-8")
    notes_sid = new_uuid()
    (sessions / "notes.txt").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": notes_sid}), encoding="utf-8"
    )

    assert claude_provider._conversation_is_live(sid) is True
    assert claude_provider._conversation_is_live(dead_sid) is False
    assert claude_provider._conversation_is_live(new_uuid()) is False
    assert claude_provider._conversation_is_live(notes_sid) is False


def test_claude_conversation_liveness_counts_records_the_pid_maps_skip(
    claude, monkeypatch
):
    """Liveness is wider than the pid maps: any entrypoint, cwd and session-id
    shape counts, so an SDK or background run is still a live conversation even
    though no map would keep it."""
    _store, root = claude
    monkeypatch.setattr(claude_provider, "pid_alive", lambda _pid: True)
    sdk_sid = new_uuid()
    no_cwd_sid = new_uuid()
    empty_cwd_sid = new_uuid()
    odd_id = "not/a-safe/id"
    _write_pid_record(
        root, 11, sessionId=sdk_sid, entrypoint="sdk-cli", cwd=PROJECT_PATH
    )
    _write_pid_record(root, 12, sessionId=no_cwd_sid, entrypoint="cli", cwd=None)
    _write_pid_record(root, 13, sessionId=empty_cwd_sid, entrypoint="cli", cwd="")
    _write_pid_record(root, 14, sessionId=odd_id, entrypoint="sdk-cli", cwd=None)

    assert claude_provider._conversation_is_live(sdk_sid) is True
    assert claude_provider._conversation_is_live(no_cwd_sid) is True
    assert claude_provider._conversation_is_live(empty_cwd_sid) is True
    assert claude_provider._conversation_is_live(odd_id) is True
    # None of them is a live terminal the pid maps would report.
    assert claude_provider._pid_maps(root)[1] == {}


def test_claude_conversation_liveness_shares_the_listing_pid_record_cache(
    claude, monkeypatch
):
    """The first scan parses every record once and every later scan - another
    liveness check, a pid-map scan, or a listing followed by a liveness check -
    parses none of the unchanged files."""
    store, root = claude
    sid, other = new_uuid(), new_uuid()
    write_claude_tree(root, [{"id": sid, "cwd": PROJECT_PATH, "turns": 1}])
    monkeypatch.setattr(claude_provider, "pid_alive", lambda _pid: True)
    _write_pid_record(
        root,
        os.getpid(),
        sessionId=sid,
        cwd=PROJECT_PATH,
        entrypoint="cli",
        updatedAt=int(time.time() * 1000),
    )
    _write_pid_record(
        root,
        os.getppid(),
        sessionId=other,
        cwd=PROJECT_PATH,
        entrypoint="cli",
        updatedAt=1,
    )

    sessions = root / claude_provider.SESSIONS_DIRNAME
    reads: list[str] = []
    real = claude_provider.load_json

    def spy(path):
        if path.parent == sessions:
            reads.append(path.name)
        return real(path)

    monkeypatch.setattr(claude_provider, "load_json", spy)
    names = {f"{os.getpid()}.json", f"{os.getppid()}.json"}

    assert claude_provider._conversation_is_live(sid) is True
    assert len(reads) == 2 and set(reads) == names

    reads.clear()
    assert claude_provider._conversation_is_live(sid) is True
    assert reads == []

    reads.clear()
    claude_provider._pid_maps(root)
    assert reads == []

    # A rewritten record whose (mtime_ns, size) is unchanged stays cached.
    other_path = sessions / f"{os.getppid()}.json"
    before = other_path.stat()
    moved_sid = new_uuid()
    other_path.write_text(
        json.dumps(
            {
                "pid": os.getppid(),
                "sessionId": moved_sid,
                "cwd": PROJECT_PATH,
                "entrypoint": "cli",
                "updatedAt": 1,
            }
        ),
        encoding="utf-8",
    )
    assert other_path.stat().st_size == before.st_size
    os.utime(other_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    reads.clear()
    assert claude_provider._conversation_is_live(moved_sid) is False
    assert claude_provider._conversation_is_live(other) is True
    assert reads == []

    # Listing first, then a liveness check, reads nothing extra.
    claude_provider._pid_record_cache.pop(str(root), None)
    reads.clear()
    assert len(store.list_sessions()) == 1
    assert len(reads) == 2 and set(reads) == names
    reads.clear()
    assert claude_provider._conversation_is_live(sid) is True
    assert reads == []


def test_claude_conversation_liveness_reflects_pid_record_edit_add_and_delete(claude):
    """A changed, added or removed pid record reaches the next liveness check:
    the cached fields are invalidated on stat change, a new file is parsed, a
    vanished file stops matching and its stale entry is pruned."""
    _store, root = claude
    sid_a, sid_b, sid_c = new_uuid(), new_uuid(), new_uuid()
    record = _write_pid_record(
        root, os.getpid(), sessionId=sid_a, cwd=PROJECT_PATH, entrypoint="cli"
    )
    assert claude_provider._conversation_is_live(sid_a) is True
    assert claude_provider._conversation_is_live(sid_b) is False

    # Edited to a new sessionId, same byte size, later mtime.
    before = record.stat()
    record.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "sessionId": sid_b,
                "cwd": PROJECT_PATH,
                "entrypoint": "cli",
            }
        ),
        encoding="utf-8",
    )
    assert record.stat().st_size == before.st_size
    mtime2 = before.st_mtime_ns + 1_000_000
    os.utime(record, ns=(before.st_atime_ns, mtime2))
    assert claude_provider._conversation_is_live(sid_a) is False
    assert claude_provider._conversation_is_live(sid_b) is True

    # Added record is picked up.
    added = _write_pid_record(
        root, os.getppid(), sessionId=sid_c, cwd=PROJECT_PATH, entrypoint="cli"
    )
    added_stat = added.stat()
    assert claude_provider._conversation_is_live(sid_c) is True

    # Removed record no longer matches.
    added.unlink()
    assert claude_provider._conversation_is_live(sid_c) is False

    # Recreated with the vanished entry's own stat, the old fields must not be
    # served: the prune dropped them, so the new file is parsed.
    added.write_text(
        json.dumps(
            {
                "pid": os.getppid(),
                "sessionId": sid_a,
                "cwd": PROJECT_PATH,
                "entrypoint": "cli",
            }
        ),
        encoding="utf-8",
    )
    assert added.stat().st_size == added_stat.st_size
    os.utime(added, ns=(added_stat.st_atime_ns, added_stat.st_mtime_ns))
    assert claude_provider._conversation_is_live(sid_c) is False
    assert claude_provider._conversation_is_live(sid_a) is True


def test_claude_conversation_liveness_recomputes_pid_liveness_without_reparsing(
    claude, monkeypatch
):
    """The parsed fields are cached; the pid's liveness is not. Flipping
    pid_alive flips the answer with no read of the unchanged record."""
    _store, root = claude
    sid = new_uuid()
    _write_pid_record(root, 424242, sessionId=sid, cwd=PROJECT_PATH, entrypoint="cli")
    alive = {"value": True}
    monkeypatch.setattr(claude_provider, "pid_alive", lambda _pid: alive["value"])

    sessions = root / claude_provider.SESSIONS_DIRNAME
    reads: list[str] = []
    real = claude_provider.load_json

    def spy(path):
        if path.parent == sessions:
            reads.append(path.name)
        return real(path)

    monkeypatch.setattr(claude_provider, "load_json", spy)

    assert claude_provider._conversation_is_live(sid) is True
    assert reads == ["424242.json"]

    reads.clear()
    alive["value"] = False
    assert claude_provider._conversation_is_live(sid) is False
    assert reads == []

    alive["value"] = True
    assert claude_provider._conversation_is_live(sid) is True
    assert reads == []


def test_claude_conversation_liveness_counts_a_hidden_dotfile_record(claude):
    """pathlib's ``glob("*.json")`` matched dotfiles and the shared scandir
    scan matches the same names: a record saved as ``.<pid>.json`` counts."""
    _store, root = claude
    sid = new_uuid()
    sessions = root / claude_provider.SESSIONS_DIRNAME
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f".{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": sid}), encoding="utf-8"
    )
    assert claude_provider._conversation_is_live(sid) is True
