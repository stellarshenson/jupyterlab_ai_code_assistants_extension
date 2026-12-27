"""The Claude Code provider: ``~/.claude`` as a session store.

Ported from ``jupyterlab_claude_code_extension`` v1.2.73, the architectural
base. Everything Claude-specific lives here and nowhere else:

* the lossy dash encoding of a project path into a store directory name, and
  the three-step recovery chain that gets a real path back out of it
* the transcript grammar - one ``<session id>.jsonl`` per conversation, whose
  tail carries the working directory, the ``/rename`` title and the ``/color``
  colour
* the pid-file protocol under ``~/.claude/sessions/`` that says which
  conversation a running process is on and whether a remote bridge is driving it
* the background-agent roster from ``claude agents --json``, and the
  stop-before-resume decision it drives at launch time (attach only when the
  stop fails)
* the argv grammar, in both directions - what is spawned, and what a ``/proc``
  cmdline is read back as

The core never sees any of it: it holds a descriptor with capability flags and
a store implementing ``SessionStore``.
"""
from __future__ import annotations

import contextlib
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from ..core import colour_store, state
from ..core.registry import Capabilities, LegacySource, ProviderDescriptor
from ..core.store import (
    NODE_COMMS,
    FileMemo,
    MoveRefused,
    SessionStore,
    cmdline_args,
    dispose_path,
    flag_value,
    is_safe_segment,
    iso_ms,
    load_json,
    pid_alive,
    process_cmdline,
    process_comm,
)


# A refused deletion is otherwise invisible: the count simply comes back short
# and the server log is empty, which is where an admin looks first.
_log = logging.getLogger(__name__)

CLI_BINARY = "claude"
# Claude's own override for its config root, honoured so the store and the CLI
# always read the same directory - which is also what lets the UI suite point
# the provider at a scratch tree instead of a developer's real history.
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
PROJECTS_DIRNAME = "projects"
SESSIONS_DIRNAME = "sessions"
INDEX_FILENAME = "sessions-index.json"
# Sidecar the RETIRED standalone extension wrote into a project dir to pin that
# project's current conversation. Read as a fallback so an upgrading user keeps
# the conversation they had switched to, and UNLINKED by ``release_switch``
# when the pin stops naming that conversation (DEF-PANE-188). Never written -
# pins live in the core's own state now (see ``core.state``).
LEGACY_PIN_FILENAME = ".jl-current"

# ``claude -c`` resolves a project to its newest transcript BY FILE MTIME, so the
# only lever the panel has over what a terminal resumes is that mtime - and a
# plain touch loses the lead within seconds to any sibling conversation still
# being written to, which is exactly the case where the panel and the terminal
# were seen to disagree. The switch therefore stamps its target this far AHEAD of
# now: an append can only ever set an mtime of "now", so no SIBLING overtakes
# it. An append to the stamped transcript itself spends the lead, which ends
# it at the user's next turn in the conversation they chose rather than at
# thirty days (docs/defects.md DEF-PANE-190). ``_activity_ms`` corrects the
# stamp back to real activity for everything the panel shows, so the lie
# never reaches the UI.
SWITCH_MTIME_LEAD_S = 30 * 86400

# The launch mode, in Claude's own terminology. The core rejects anything else
# with 400 ``mode_unsupported`` before ``launch_argv`` is reached.
MODE_SKIP_PERMISSIONS = "dangerouslySkipPermissions"

# A bridged session counts as remote-controlled only if it was active within
# this window. Claude leaves ``bridgeSessionId`` set in the pid file after the
# bridge disconnects and the interactive process keeps running, so a live pid
# with a bridge id is not enough. There is no idle heartbeat - the pid file is
# rewritten only on a busy/idle status transition, which fires on every turn
# whether local or remote - so ``updatedAt`` freshness is the only signal that
# the bridge is actually being driven now.
REMOTE_CONTROL_FRESH_MS = 3_600_000  # 1 hour

# Ceiling on the ``claude agents --json`` call (typically ~0.4s). A sessions
# poll must never hang on a wedged CLI - on timeout the panel degrades to "no
# background agents", which is the safe direction: a plain ``--resume``.
BG_AGENTS_TIMEOUT_S = 5.0
# Policy: only the sessions listing (polled every 30s by the panel) starts a
# background refresh; the context menu serves an existing snapshot as is and
# refreshes synchronously only when none exists. A snapshot at most this old is
# fresh, served as is and starts nothing; a stale one is served immediately
# while ONE background refresh starts; only an absent snapshot refreshes
# synchronously. This threshold is the largest that keeps every served
# snapshot within BG_AGENTS_CACHE_MAX_AGE_S: a poll finding the snapshot fresh
# at age a starts no refresh, the next poll 30s later serves age a + 30 and
# starts a refresh that may take up to BG_AGENTS_TIMEOUT_S (5s), so reads
# during that refresh serve up to a + 30 + 5 = a + 35. Only a = 0 stays within
# 35s, so the threshold is 0.0s: every snapshot older than the read's instant
# is stale, and every such listing read starts the background refresh
# (single-flight coalesces concurrent reads). The bound assumes the 30s poll
# keeps running and a refresh completes within BG_AGENTS_TIMEOUT_S plus small
# scheduling slack (a subprocess timeout can return a few milliseconds past
# the ceiling); after a long idle the first listing read serves the stale
# snapshot once and starts the refresh for the next listing poll.
BG_AGENTS_STALE_AFTER_S = 0.0
# Oldest snapshot a read serves while the 30s poll keeps running and each
# refresh completes within BG_AGENTS_TIMEOUT_S: one 30s poll interval plus the
# 5s refresh ceiling (35s), for a read that lands while a refresh started at
# the poll is still running; a refresh that overruns the ceiling by scheduling
# slack extends that read's age by the overrun. With
# BG_AGENTS_STALE_AFTER_S = 0, a stale listing read that starts a refresh is
# the first one after the stamp (the 30s poll guarantees one within 30s), so
# the old snapshot it serves is at most 30s old.
BG_AGENTS_CACHE_MAX_AGE_S = 35.0
# Ceiling on ``claude stop <short>`` (measured 0.55s). A stop that has not
# answered by then is treated as failed, and the launch attaches instead.
BG_STOP_TIMEOUT_S = 10.0

# 128 KiB is enough to hold the last ``cwd``, ``custom-title``,
# ``agent-color`` and ``timestamp`` records: measured across live transcripts the newest of each
# sits within ~14 KiB of EOF, so a tens-of-MB transcript is never read whole.
_TAIL_BYTES = 131072
# What an interactive ``/color`` run leaves in a transcript: two ``system``
# records of subtype ``local_command``, the command - its ``content`` names
# the command in this tag - then the command's stdout, whose ``parentUuid`` is
# the command record's ``uuid``. The command record is written whether or not
# Claude accepted the colour, so the stdout is the evidence of acceptance:
# ``Session color set to: <colour>`` or ``Session color reset to default``
# when accepted, ``Invalid color "<arg>". Available colors: ...`` when
# rejected - and only an accepted run appends an ``agent-color`` record.
# Measured with Claude 2.1.301 against a scratch config dir, and matched by
# every ``/color`` pair in the live transcripts. A print-mode run
# (``claude -p``) records the command as a ``user`` record instead, so its
# stdout follows no local_command record and is not counted. The tag is
# matched whole, closing bracket included, so a command that merely starts
# with ``/color`` is not one; the stdout prefix is matched as a prefix, so an
# output Claude words differently in a later release reads as no evidence and
# keeps a stored pick rather than releasing it.
_COLOUR_COMMAND_TAG = "<command-name>/color</command-name>"
_COLOUR_ACCEPTED_PREFIX = "<local-command-stdout>Session color "
# Lines read from the FRONT of a transcript when its tail carries no cwd at all.
_HEAD_SCAN_LIMIT = 50
_READ_CHUNK_BYTES = 65536
_DECODE_MAX_DEPTH = 20

# Charset gate for a background-agent id as ``claude attach`` takes it (the
# 8-char short form, or a full session uuid). Its only job is to keep anything
# that is not an id out of the glob in ``_expand_short_session_id``, on the
# ``/proc`` read-back path.
_ATTACH_ID_RE = re.compile(r"[0-9a-f-]{4,64}")

# Claude's per-conversation colour (``/color``, or auto-assigned) mapped onto
# the six-id vocabulary of ``jupyterlab_colourful_tab_extension``. That
# extension owns the tab CSS and the ids; the store only feeds it one of them,
# and an unrecognised name resolves to no tint rather than to a guess. Claude
# accepts eight colours (its own ``Invalid color`` message lists red, blue,
# green, yellow, purple, orange, pink, cyan, and ``default`` to reset), so two
# share a palette id with their nearest neighbour: pink as rose, cyan as sky.
# They come LAST because ``fork`` maps a tab id back to a Claude colour by the
# first key that carries it, and rose and sky must go back as red and blue.
_TAB_COLOUR_ID = {
    "red": "rose",
    "orange": "peach",
    "yellow": "lemon",
    "green": "mint",
    "blue": "sky",
    "purple": "lavender",
    "pink": "rose",
    "cyan": "sky",
}


def claude_dir() -> Path:
    """The user's Claude config root."""
    override = os.environ.get(CONFIG_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude"


# --------------------------------------------------------------- transcripts


# One memo entry per transcript. A transcript is append-only, so an unchanged
# (mtime, size) pair means an unchanged tail - and the panel asks for the same
# handful of files every 30s, for the row title, the row colour and every
# branch label.
_tail_memo = FileMemo()


def _tail_records(path: Path) -> dict:
    """Memoised :func:`_read_tail` of one transcript; empty when unreadable."""
    return _tail_memo.get(path, _read_tail) or {}


def _read_tail(path: Path, stat: os.stat_result) -> dict:
    """``{"cwd", "custom_title", "agent_colour", "colour_command",
    "last_timestamp"}`` from a tail.

    One pass over the last ``_TAIL_BYTES`` for all five, because all five are
    "the last record of this type wins" and the panel needs them together:

    * ``cwd`` - the directory the conversation last ran in, which differs from
      the front of the file when the project folder was renamed and Claude
      re-homed the conversation under the new directory
    * ``custom_title`` - ``/rename`` appends ``{"type": "custom-title", ...}``
      and Claude re-appends it on every resume, so the newest sits near the
      end. The pid files do NOT carry the rename, so this is its only durable
      store
    * ``agent_colour`` - ``/color`` appends ``{"type": "agent-color", ...}``;
      auto-assigned multi-session colours land there too, so a conversation
      that never ran ``/color`` still carries one
    * ``colour_command`` - the ``timestamp`` of the newest ``/color`` run
      Claude ACCEPTED: the stdout record that answers a
      ``_COLOUR_COMMAND_TAG`` record with ``_COLOUR_ACCEPTED_PREFIX``, which
      is when the user last chose a colour through Claude. A rejected run
      (``/color sky``) changes no colour, so it is no choice. NOT the
      ``agent-color`` record: Claude re-appends that one with no timestamp on
      every resume, so it says what the colour is, never when it was chosen
    * ``last_timestamp`` - the newest record's own clock, which is what
      ``_activity_ms`` reports rather than the file mtime, since the mtime is
      not only the assistant's to write
    """
    try:
        with path.open("rb") as fh:
            if stat.st_size > _TAIL_BYTES:
                fh.seek(-_TAIL_BYTES, os.SEEK_END)
                fh.readline()  # discard the partial line at the seek point
            chunk = fh.read()
    except OSError:
        return {}

    records: dict = {}
    # The ``uuid`` of the last ``/color`` command record, which its stdout
    # record names as ``parentUuid``.
    colour_run = None
    for raw_line in chunk.splitlines():
        try:
            record = json.loads(raw_line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        cwd = record.get("cwd")
        if isinstance(cwd, str) and cwd:
            records["cwd"] = cwd
        kind = record.get("type")
        if kind == "custom-title":
            title = record.get("customTitle")
            if isinstance(title, str) and title.strip():
                records["custom_title"] = title
        elif kind == "agent-color":
            colour = record.get("agentColor")
            if isinstance(colour, str) and colour.strip():
                records["agent_colour"] = colour.strip().lower()
        elif kind == "system" and record.get("subtype") == "local_command":
            content = record.get("content")
            stamp = record.get("timestamp")
            if isinstance(content, str) and _COLOUR_COMMAND_TAG in content:
                colour_run = record.get("uuid")
            elif (
                isinstance(content, str)
                and content.startswith(_COLOUR_ACCEPTED_PREFIX)
                and isinstance(colour_run, str)
                and record.get("parentUuid") == colour_run
                and isinstance(stamp, str)
                and stamp
            ):
                records["colour_command"] = stamp
        # Same "last one wins" pass: the newest record's own clock, which is
        # what ``_activity_ms`` answers with for a transcript whose mtime the
        # switch deliberately put in the future.
        stamp = record.get("timestamp")
        if isinstance(stamp, str) and stamp:
            records["last_timestamp"] = stamp

    return records


def _mtime(path: Path) -> float:
    """A transcript's mtime, or 0 when it vanished under us.

    Transcripts are deleted concurrently - by a second browser tab, or by
    Claude's own housekeeping - between a ``glob`` and the ``stat`` that sorts
    its result. An unguarded stat turns that race into a 500 on the whole
    sessions poll; a file that is gone simply sorts last.
    """
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _activity_ms(path: Path) -> int:
    """When a conversation was last written, in epoch ms.

    The last record's own timestamp, because the file mtime is not only the
    assistant's: ``switch`` stamps it ``SWITCH_MTIME_LEAD_S`` into the future so
    ``claude -c`` resolves to that transcript, and a repair rewrites the file
    without adding a turn. Neither is activity, and neither is distinguishable
    from a real mtime once the lead has aged into the past - which is why the
    record is preferred whenever it parses rather than only while the stamp is
    still ahead of now.

    A tail carrying no timestamp falls back to the mtime, and to the mtime minus
    the lead while it is still in the future, so a switched transcript is
    ordered and labelled by the moment of the switch rather than by a time that
    has not happened yet - a future value would make the row's age negative and
    latch the panel's under-a-minute "recently active" blue on for good.

    A RECORD ahead of now is rejected for that same reason and not for the
    stamp's: a transcript written by a clock ahead of this host's - a home
    directory shared with another machine, a backward time step - carries one,
    and returning it verbatim latches the same blue and sorts the row first for
    as long as the file exists (DEF-PANE-189).
    """
    now = time.time()
    from_record = iso_ms(_tail_records(path).get("last_timestamp"))
    if from_record is not None and from_record <= now * 1000:
        return from_record
    raw = _mtime(path)
    if raw > now:
        return int((raw - SWITCH_MTIME_LEAD_S) * 1000)
    return int(raw * 1000)


def _head_cwd(path: Path) -> str | None:
    """First ``cwd`` near the top of a transcript, or None.

    Only reached when the tail carries none at all - a conversation whose last
    128 KiB is one enormous record.
    """
    try:
        with path.open("r", encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i >= _HEAD_SCAN_LIMIT:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                cwd = record.get("cwd") if isinstance(record, dict) else None
                if isinstance(cwd, str) and cwd:
                    return cwd
    except (OSError, ValueError):
        return None
    return None


def _jsonl_cwd(path: Path) -> str | None:
    """Best-effort cwd for a transcript: its most recent one, else its first."""
    return _tail_records(path).get("cwd") or _head_cwd(path)


def _has_conversation(path: Path) -> bool:
    """Whether a transcript holds at least one ``user`` or ``assistant`` record.

    Claude writes the metadata-only shape - ``last-prompt``, ``custom-title``,
    ``agent-name``, ``mode``, ``bridge-session`` and ``cost-state`` records and
    no turn - while a fork or bridge session is being created, and a killed
    resume flushes the same stub on exit. The file is not a conversation until
    a message lands, so listing it as a branch or counting it as an extra
    session offers an empty conversation the user cannot open (DEF-PANE-320).

    Reads in chunks and stops at the first record that names a turn: an
    ordinary transcript answers inside its first chunk, and the cost of a
    metadata-only stub is bounded by its metadata prefix, read to EOF. A marker
    can straddle a chunk boundary, so the last ``len(marker) - 1`` bytes are
    carried into the next read. An unreadable file is no conversation. JSON
    whitespace is not significant, so the compact form the CLI writes and the
    spaced form a fixture writes are both recognised.
    """
    markers = (
        b'"type":"user"',
        b'"type": "user"',
        b'"type":"assistant"',
        b'"type": "assistant"',
    )
    carry = b""
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(_READ_CHUNK_BYTES)
                if not chunk:
                    return False
                data = carry + chunk
                if any(marker in data for marker in markers):
                    return True
                carry = data[-(max(len(marker) for marker in markers) - 1) :]
    except OSError:
        return False


def _append_record(jsonl: Path, record: dict) -> None:
    """Append one record as a line, after a newline when the last write was
    cut short - appending straight onto a torn line would fuse the two and
    lose both. Raises ``OSError``."""
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
    with jsonl.open("r+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell():
            handle.seek(-1, os.SEEK_END)
            needs_newline = handle.read(1) != b"\n"
            handle.seek(0, os.SEEK_END)
            if needs_newline:
                handle.write(b"\n")
        handle.write(line.encode("utf-8") + b"\n")


# ------------------------------------------------------------ path encoding


def _encode_path(path: str) -> str:
    """Claude Code's own project directory name for ``path`` (``SL`` in 2.1.312).

    Each UTF-16 code unit outside ``[a-zA-Z0-9]`` becomes ``-``, so an emoji
    gives two. A name over 200 characters is cut to 200 and suffixed with ``-``
    and ``path``'s 31-multiplier int32 hash, absolute, in base 36.
    """
    name = re.sub(r"[^a-zA-Z0-9]", lambda m: "-" * (1 + (ord(m[0]) > 0xFFFF)), path)
    if len(name) <= 200:
        return name
    units = path.encode("utf-16-le", "surrogatepass")
    h = 0
    for i in range(0, len(units), 2):
        h = (h * 31 + int.from_bytes(units[i : i + 2], "little")) & 0xFFFFFFFF
    h = h if h < 1 << 31 else (1 << 32) - h
    digits = ""
    while h or not digits:
        h, rem = divmod(h, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[rem] + digits
    return f"{name[:200]}-{digits}"


def _project_path_for_cwd(cwd: str, dirname: str) -> str | None:
    """The project path when ``cwd`` is the project dir or inside it.

    The project path is ``cwd`` or a prefix of it that ends before a ``/``, so
    a sibling like ``/x/foo-bar`` does not match project ``/x/foo``; the one
    whose encoding is ``dirname`` is the answer - no lossy decode needed.
    Subdirectory cwds are legitimate: Claude records a cwd per message, so
    working in a subfolder moves the tail cwd while the conversation still
    belongs to the project. None when the cwd is foreign.
    """
    ends = [len(cwd)] + [i for i, ch in enumerate(cwd) if ch == "/" and i]
    return next((cwd[:end] for end in ends if _encode_path(cwd[:end]) == dirname), None)


def _newest_matching(
    jsonls: list[Path], dirname: str
) -> tuple[Path | None, str | None]:
    """The newest transcript whose recorded cwd encodes to ``dirname``, and that
    cwd. ``jsonls`` is newest first; ``(None, None)`` when none of them does.

    This is the DIRECTORY's own answer to where the project lives, which is why
    it is asked independently of which conversation is current.
    """
    for jsonl in jsonls:
        cwd = _jsonl_cwd(jsonl)
        project_path = _project_path_for_cwd(cwd, dirname) if cwd else None
        if project_path:
            return jsonl, project_path
    return None, None


def _find_path_matching_encoded(encoded_dir_name: str, root: str = "/") -> str | None:
    """Walk the filesystem for a real directory that encodes to ``encoded_dir_name``.

    Recovers a real cwd when the user renamed a project folder on disk AND the
    corresponding ``projects/<encoded>`` directory to match - none of the
    transcripts inside carry the new path, because they pre-date the rename.
    The encoded name uses ``-`` as the separator AND as the replacement for
    ``_``, ``.`` and a literal ``-``, so one segment can split many ways: the
    longest split is tried first at each step, and the first existing match
    wins.
    """
    parts = encoded_dir_name.lstrip("-").split("-")
    if not parts or not all(parts):
        return None
    return _walk_decode(Path(root), parts, 0)


def _walk_decode(current: Path, remaining: list[str], depth: int) -> str | None:
    if not remaining:
        return str(current)
    if depth >= _DECODE_MAX_DEPTH:
        return None
    try:
        children = list(current.iterdir())
    except OSError:
        return None
    for k in range(len(remaining), 0, -1):
        target = "-".join(remaining[:k])
        for child in children:
            try:
                if not child.is_dir() or _encode_path(child.name) != target:
                    continue
            except OSError:
                continue
            result = _walk_decode(child, remaining[k:], depth + 1)
            if result is not None:
                return result
    return None


def _decode_dirname(name: str) -> str:
    """Last-resort decode of ``-home-lab-foo`` to ``/home/lab/foo``.

    Lossy - Claude replaces ``/``, ``_`` and ``.`` all with ``-`` - so it is
    used only when neither a transcript's own cwd nor the filesystem walk
    produced a path.
    """
    if not name.startswith("-"):
        return name
    return "/" + name[1:].replace("-", "/")


# ------------------------------------------------------------ pid files, bg


# Parsed ``sessions/<pid>.json`` fields: ``root -> path -> (mtime_ns, size,
# fields)``. The directory holds tens of thousands of records that rarely
# move, so the shared scan in ``_pid_record_fields_cached`` stats each file and
# parses only the ones whose (mtime, size) changed. The pid maps and the
# conversation-liveness check both read these fields instead of parsing again;
# their liveness and freshness decisions are still recomputed from the cached
# fields on every call, because either can change while the file stands still.
# Entries are dropped on every scan for files that no longer exist.
_pid_record_cache: dict[str, dict[str, tuple[int, int, object]]] = {}
# Serialises scans across executor threads: a concurrent listing or liveness
# check then shares the cache instead of parsing the same records again, and a
# prune cannot drop entries a sibling scan just read.
_pid_record_lock = threading.Lock()


def _pid_record_fields(data: dict) -> tuple:
    """The fields the pid maps and conversation liveness read, normalised once
    when the file is parsed.

    Caching this tuple rather than the whole JSON record keeps tens of
    thousands of dead pid records from holding their full payload in memory
    and spares every caller the same dictionary lookups; (mtime, size)
    invalidation re-extracts it whenever the file changes.
    """
    # Type-checked like every neighbouring field, and for a blunter reason:
    # this one is COMPARED and SUBTRACTED by the state map, so a string here -
    # an ISO timestamp from a future or older CLI, in a directory Claude never
    # prunes - raises out of the executor and 500s the whole listing, for
    # every project, on every poll, until the file is found by hand. A value
    # that is not a number is no timestamp at all.
    updated_at = data.get("updatedAt") or data.get("startedAt") or 0
    if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
        updated_at = 0
    name = data.get("name")
    return (
        data.get("cwd"),
        updated_at,
        data.get("pid"),
        name if isinstance(name, str) else None,
        data.get("bridgeSessionId"),
        data.get("entrypoint"),
        data.get("sessionId"),
    )


def _pid_record_fields_cached(root: Path) -> list[tuple] | None:
    """Every parsed ``sessions/*.json`` record's cached fields, under one lock.

    The shared scan behind :func:`_pid_maps` and :func:`_conversation_is_live`:
    each directory entry ending in ``.json`` - dotfiles included, the same set
    ``glob("*.json")`` selected - is stat'ed, served from the memo under
    ``root`` when ``(st_mtime_ns, st_size)`` still match, parsed and memoised
    when new or changed, and dropped when its file vanished. Malformed or
    non-dict records are memoised as ``None`` and left out of the result.
    Returns ``None`` and clears the memo for ``root`` when the sessions
    directory is missing or cannot be scanned.
    """
    root_key = str(root)
    sessions_dir = root / SESSIONS_DIRNAME
    with _pid_record_lock:
        if not sessions_dir.is_dir():
            _pid_record_cache.pop(root_key, None)
            return None
        cache = _pid_record_cache.setdefault(root_key, {})
        seen: set[str] = set()
        try:
            with os.scandir(sessions_dir) as iterator:
                entries = [e for e in iterator if e.name.endswith(".json")]
        except OSError:
            _pid_record_cache.pop(root_key, None)
            return None
        records: list[tuple] = []
        for entry in entries:
            path_key = entry.path
            seen.add(path_key)
            try:
                st = entry.stat()
            except OSError:
                cache.pop(path_key, None)
                continue
            cached = cache.get(path_key)
            if (
                cached is not None
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
            ):
                fields = cached[2]
            else:
                data = load_json(Path(path_key))
                fields = _pid_record_fields(data) if isinstance(data, dict) else None
                cache[path_key] = (st.st_mtime_ns, st.st_size, fields)
            if fields is not None:
                records.append(fields)
        for gone in cache.keys() - seen:
            del cache[gone]
    return records


def _pid_maps(
    root: Path,
) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """Build the session-state and live-terminal maps in one pass.

    :func:`_pid_record_fields_cached` owns the scan and the parsed-record
    memo under ``root``: a changed, added or vanished file is re-read, picked
    up or dropped, and an unchanged one is never parsed again. Both maps apply
    the same field checks as before, and their derived decisions (pid liveness,
    Linux process identity, bridge freshness) are taken per call from the
    cached fields.
    """
    states: dict[str, dict] = {}
    live_by_cwd: dict[str, list[dict]] = {}
    records = _pid_record_fields_cached(root)
    if records is None:
        return states, live_by_cwd
    now_ms = int(time.time() * 1000)
    for fields in records:
        cwd, updated_at, pid, name, bridge, entrypoint, session_id = fields
        alive: bool | None = None

        if isinstance(cwd, str):
            previous = states.get(cwd)
            if previous is None or previous["updated_at"] < updated_at:
                if alive is None:
                    alive = isinstance(pid, int) and pid_alive(pid)
                # A live pid alone is NOT remote control - Claude writes a
                # pid file for every interactive session. The bridge link
                # is the non-null ``bridgeSessionId``, and it outlives the
                # bridge itself, so the record has to be fresh as well.
                fresh = (now_ms - updated_at) <= REMOTE_CONTROL_FRESH_MS
                states[cwd] = {
                    "updated_at": updated_at,
                    "name": name,
                    "remote_control": bool(
                        alive and isinstance(bridge, str) and bridge and fresh
                    ),
                }

        # The cheap fields first: most records in this directory are agent
        # runs, and ``pid_alive`` and the identity read are syscalls per
        # record.
        if entrypoint not in (None, "cli"):
            continue
        if not is_safe_segment(session_id):
            continue
        if not isinstance(cwd, str) or not cwd:
            continue
        if not isinstance(pid, int) or isinstance(pid, bool):
            continue
        if alive is None:
            alive = pid_alive(pid)
        if not alive:
            continue
        # Where the identity read cannot answer, pid-alive is the only
        # signal.
        if sys.platform == "linux" and not _is_claude_process(pid):
            continue
        live_by_cwd.setdefault(cwd, []).append(
            {"session_id": session_id, "updated_at": updated_at}
        )
    return states, live_by_cwd


def _session_state_by_cwd(root: Path) -> dict[str, dict]:
    """Map ``cwd`` to the newest ``sessions/<pid>.json`` record for it.

    The pid file's ``name`` is the label Claude itself shows for a session, and
    its ``bridgeSessionId`` is how remote control announces itself. When several
    pid files name one cwd the highest ``updatedAt`` wins, so the row reflects
    the most recently active session of that project.
    """
    return _pid_maps(root)[0]


def _is_claude_process(pid: int) -> bool:
    """Whether the process at ``pid`` is Claude Code, whichever distribution.

    The native installer ships a binary whose comm is ``claude``, so the base
    rule's comm match is exact for it and is checked first. The npm
    distribution (``@anthropic-ai/claude-code``) runs ``cli.js`` under node,
    whose comm is the runtime's, never ``claude`` - a comm match alone would
    leave such a terminal unrecognised forever: no reuse after a reload, no
    tab tint. For a node comm the argv decides, and the match is an argv
    ELEMENT whose last path segment is ``claude`` - the bin symlink as invoked
    - or that ends with the package's ``cli.js`` when node is called directly.
    A script started inside a folder named ``claude`` is not claimed, because
    the folder is only a prefix of the script's path; a bare argument that is
    such a folder's path would be.

    ``sessions/<pid>.json`` is keyed by whatever process held the pid when it
    was written, and Claude never prunes the directory, so this is also the
    guard that rejects a stale record whose pid an unrelated process reused
    (DEF-SERV-359).
    """
    comm = process_comm(pid)
    if comm == CLI_BINARY:
        return True
    if comm not in NODE_COMMS:
        return False
    cmdline = process_cmdline(pid)
    if cmdline is None:
        return False
    return any(
        arg.rsplit("/", 1)[-1] == CLI_BINARY
        or arg.endswith("@anthropic-ai/claude-code/cli.js")
        for arg in cmdline_args(cmdline)
    )


def _live_terminal_by_cwd(root: Path) -> dict[str, list[dict]]:
    """Map ``cwd`` to every conversation a running terminal of it is on.

    ``sessions/<pid>.json`` is written for every session Claude runs, but only
    an interactive one is a terminal the user works in: an ``entrypoint`` of
    ``cli``, or absent because the field postdates older records. ``sdk-cli``
    is a background agent or an SDK run and must never take a row. A live pid,
    a conversation id and a cwd are required - the caller decides whether that
    cwd belongs to its project - and the process at the pid must be Claude:
    the pid file outlives its process, so a stale record can name the pid an
    unrelated process later gets (DEF-SERV-359). Every record is kept, because
    one project can have several live terminals and every conversation they
    run has to stay out of Clean Up (DEF-SERV-358).
    """
    return _pid_maps(root)[1]


def _live_conversations(
    live_by_cwd: dict[str, list[dict]],
    project_dir: Path,
    not_primary: frozenset[str] = frozenset(),
) -> tuple[str | None, set[str]]:
    """The conversations live terminals of ``project_dir`` run, and the newest.

    A cwd at the project path or inside it belongs to the project, like every
    other cwd test in this module; a terminal of a different project is
    excluded twice over, by the cwd and by its transcript being filed under
    that project's own directory. Several terminals for one project - the root
    and a subfolder, or two windows on different conversations - are all
    returned: the newest ``updatedAt`` is the row's primary, and every one of
    them must stay out of Clean Up, because deleting the conversation a
    terminal is in loses the work it holds (DEF-SERV-358). An id in
    ``not_primary`` is live but never the primary.

    A metadata-only stub counts: after ``/clear`` the new conversation has no
    message until the next turn, and the terminal is already on it.
    """
    dirname = project_dir.name
    best: tuple[float, str] | None = None
    live: set[str] = set()
    for cwd, records in live_by_cwd.items():
        if _project_path_for_cwd(cwd, dirname) is None:
            continue
        for record in records:
            session_id = record["session_id"]
            if not (project_dir / f"{session_id}.jsonl").is_file():
                continue
            live.add(session_id)
            if session_id in not_primary:
                continue
            updated_at = record["updated_at"]
            if best is None or updated_at > best[0]:
                best = (updated_at, session_id)
    return (best[1] if best else None), live


def _session_id_from_pidfile(pid: int) -> str | None:
    """The conversation Claude records for its own process at ``pid``.

    Claude writes ``sessions/<pid>.json`` for EVERY interactive session and
    stamps the running conversation into it whatever the launch flags were - a
    bare ``claude``, ``-c``, ``--resume`` and a fork all record it. argv only
    carries an id for launches that were handed one, so this is what makes a
    terminal the extension did not launch identifiable.
    """
    data = load_json(claude_dir() / SESSIONS_DIRNAME / f"{pid}.json")
    if not isinstance(data, dict):
        return None
    sid = data.get("sessionId")
    return sid if isinstance(sid, str) and sid else None


def bg_agents(binary: str | None = None) -> dict[str, str]:
    """Map conversation id to short agent id for every LIVE background agent.

    A background agent owns its conversation only while its worker process
    lives: that is exactly when ``claude --resume <id>`` is refused, so a
    launch has to stop the agent first (``stop_bg_agent``).

    ``claude agents --json`` is Claude's own scripting surface, but it is NOT a
    live-worker roster - it is derived from the on-disk job records, so it keeps
    listing a job whose worker is long gone. Membership therefore does not mean
    a resume would be refused; liveness does. The listing publishes ``pid`` only
    for a worker it has verified alive and start-time-matched, which is the same
    set Claude's own refusal consults, so that field - not ``kind`` - is the
    honest predicate. ``pid_alive`` re-checks it only to close the gap between
    Claude's check and ours. Returns ``{}`` when the CLI is missing or the call
    fails, times out or answers garbage: the panel then degrades to "no
    background agents", which is the safe direction.
    """
    binary = binary or shutil.which(CLI_BINARY)
    if not binary:
        return {}
    try:
        proc = subprocess.run(
            [binary, "agents", "--json"],
            capture_output=True,
            timeout=BG_AGENTS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        entries = json.loads(proc.stdout or b"[]")
    except ValueError:
        return {}
    if not isinstance(entries, list):
        return {}
    owned: dict[str, str] = {}
    for entry in entries:
        # Interactive sessions are listed too; only a background worker holds
        # its conversation against a resume.
        if not isinstance(entry, dict) or entry.get("kind") != "background":
            continue
        pid = entry.get("pid")
        if not isinstance(pid, int) or not pid_alive(pid):
            continue
        session_id = entry.get("sessionId")
        short = entry.get("id")
        if (
            isinstance(session_id, str)
            and session_id
            and isinstance(short, str)
            and short
        ):
            owned[session_id] = short
    return owned


# Last ``bg_agents()`` snapshot: (monotonic stamp, roster). A successful stop
# bumps ``_bg_agents_epoch``: a refresh reads it before spawning and stamps only
# when it still matches, so a pre-stop roster cannot reappear. The lock guards
# the epoch, snapshot writes and the single-flight flag.
_bg_agents_cache: tuple[float, dict[str, str]] | None = None
_bg_agents_epoch = 0
_bg_agents_refreshing = False
_bg_agents_lock = threading.Lock()


def _bg_agents_refresh(binary: str | None = None) -> dict[str, str]:
    """Spawn ``bg_agents()`` synchronously and stamp the snapshot.

    Called for an absent snapshot by either reader and by the background
    worker. The epoch is read before the spawn; a successful stop bumps it, so
    a refresh that straddles a stop returns its roster to this caller without
    stamping it.
    """
    global _bg_agents_cache
    with _bg_agents_lock:
        epoch = _bg_agents_epoch
    result = bg_agents(binary)
    with _bg_agents_lock:
        if epoch == _bg_agents_epoch:
            _bg_agents_cache = (time.monotonic(), result)
    return result


def _bg_agents_worker() -> None:
    """Run one background refresh and always release the single-flight flag."""
    global _bg_agents_refreshing
    try:
        _bg_agents_refresh()
    except Exception:
        pass
    finally:
        with _bg_agents_lock:
            _bg_agents_refreshing = False


def _bg_agents_start_refresh() -> threading.Thread | None:
    """Start one daemon refresh thread unless one is already in flight.

    Only ``bg_agents_cached()`` - the sessions listing path - calls this.
    Returns the thread it started, or None when a refresh is already running.
    Tests capture the return value to join it.
    """
    global _bg_agents_refreshing
    with _bg_agents_lock:
        if _bg_agents_refreshing:
            return None
        _bg_agents_refreshing = True
    thread = threading.Thread(
        target=_bg_agents_worker,
        name="claude-bg-agents-refresh",
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        with _bg_agents_lock:
            _bg_agents_refreshing = False
        return None
    return thread


def bg_agents_cached() -> dict[str, str]:
    """``bg_agents()`` for the sessions listing, served from the shared snapshot.

    Only the sessions listing - polled every 30s by the panel - calls this, so
    it alone triggers a background refresh. A fresh snapshot (age at most
    BG_AGENTS_STALE_AFTER_S = 0s: stamped at the read's own instant) is served
    as is and starts nothing; a stale one is served immediately while ONE
    background refresh starts; only an absent snapshot refreshes synchronously.
    While the 30s poll keeps running and each refresh completes within
    BG_AGENTS_TIMEOUT_S plus small scheduling slack, this keeps every served
    snapshot within BG_AGENTS_CACHE_MAX_AGE_S (35s): the stale read that starts
    a refresh is the first listing read after the stamp, at most 30s later,
    and a read landing while its refresh runs serves at most 30 + 5 = 35s.
    After a long idle the first
    listing read serves the stale snapshot once and starts the refresh for the
    next listing poll. The context menu reads ``_bg_agents_cache`` directly
    and never calls this, so it starts no background refresh.
    """
    snapshot = _bg_agents_cache
    if snapshot is None:
        return _bg_agents_refresh()
    if time.monotonic() - snapshot[0] > BG_AGENTS_STALE_AFTER_S:
        _bg_agents_start_refresh()
    return snapshot[1]


def stop_bg_agent(binary: str, short: str, session_id: str) -> bool:
    """Stop the background agent ``short``; True on a zero exit and no live record.

    ``claude stop`` is Claude's own surface for this: it ends the worker and
    its pty host and removes the worker's record, and the conversation is kept.
    It runs on a pseudo-terminal because, measured on CLI 2.1.283, ``claude
    stop <id>`` without a TTY is not treated as the subcommand at all: the CLI
    starts a new print-mode conversation with the prompt "stop" and leaves the
    agent running. The result needs a zero exit and is also read from the
    records, because a zero exit is not enough: a record that still names a
    live process is exactly what makes ``--resume`` refuse the conversation.

    The roster snapshot is dropped and the generation bumped on success, so a
    refresh that began before the stop cannot stamp a pre-stop roster and the
    next read refreshes synchronously.
    """
    global _bg_agents_cache, _bg_agents_epoch
    try:
        import pty

        leader, follower = pty.openpty()
    except (ImportError, OSError):
        return False
    try:
        proc = subprocess.run(
            [binary, "stop", short],
            stdin=follower,
            stdout=follower,
            stderr=follower,
            timeout=BG_STOP_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        os.close(follower)
        os.close(leader)
    if proc.returncode != 0 or _conversation_is_live(session_id):
        return False
    with _bg_agents_lock:
        _bg_agents_epoch += 1
        _bg_agents_cache = None
    return True


def _parse_attach_id(cmdline: bytes) -> str | None:
    """The background-agent id a ``claude attach <id>`` cmdline is showing.

    An attach client is the only Claude launch that identifies its conversation
    NOWHERE else: it carries no ``--session-id``/``--resume`` and writes no pid
    file, because the conversation lives in the daemon's worker rather than in
    this process. Its argv is the only handle on it - without this parse every
    click on a background-agent row spawns yet another attach terminal instead
    of focusing the open one. ``attach`` must be the FIRST positional and the id
    must look like an id, so a prompt that merely contains the word cannot be
    mistaken for one.
    """
    args = [p.decode("utf-8", "replace") for p in cmdline.split(b"\x00") if p]
    if len(args) < 3 or args[1] != "attach":
        return None
    return args[2] if _ATTACH_ID_RE.fullmatch(args[2]) else None


def _expand_short_session_id(short: str) -> str | None:
    """Full conversation id behind a background agent's short id, or None.

    ``claude attach`` takes the 8-char short form, but the panel identifies
    terminals by full conversation id. The short id is that id's own prefix, so
    the transcript filename resolves it. Matches are compared by conversation
    id, not by path: a renamed project leaves the SAME conversation under two
    encoded dirs, and treating that as ambiguous would cost reuse for every
    project that was ever renamed. Genuine ambiguity - two conversations sharing
    a prefix - yields None rather than a guess, so the cost is a duplicate
    terminal, never a terminal claimed for the wrong conversation.
    """
    if not _ATTACH_ID_RE.fullmatch(short):
        return None
    try:
        stems = {
            p.stem
            for p in (claude_dir() / PROJECTS_DIRNAME).glob(
                f"*/{glob.escape(short)}*.jsonl"
            )
        }
    except OSError:
        return None
    return stems.pop() if len(stems) == 1 else None


def _read_legacy_pin(project_dir: Path) -> str | None:
    """The pin the retired standalone extension left in a project dir.

    Read-only, and charset-gated before it can reach a path join: a corrupt or
    tampered sidecar is ignored and recency resumes.
    """
    try:
        sid = (project_dir / LEGACY_PIN_FILENAME).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if not sid or not all(c.isalnum() or c == "-" for c in sid):
        return None
    return sid


# --------------------------------------------- ``claude -c`` continuability

COMPACT_BOUNDARY_SUBTYPE = "compact_boundary"
CONTINUE_ROOT_TEXT = "[conversation continued after compaction]"


def _conversation_is_live(session_id: str) -> bool:
    """True while a running process records itself as serving ``session_id``.

    Gates REWRITING a transcript, never reading one. Transcripts are
    append-only, so a rewrite that races an append drops the appended turns.
    ``ensure_continuable`` re-checks size and mtime immediately before it swaps
    the file in; this is the cheaper first line of the same defence, and the
    two together are why a launch of a conversation held elsewhere is a no-op
    rather than a corruption.

    Shares :func:`_pid_record_fields_cached` with the pid maps, so an unchanged
    record is parsed at most once across both and a warm call parses nothing;
    pid liveness is still checked per call. Every record counts whatever its
    entrypoint, cwd or session-id shape, wider than the maps' filters.
    """
    records = _pid_record_fields_cached(claude_dir())
    if records is None:
        return False
    for _cwd, _updated_at, pid, _name, _bridge, _entrypoint, recorded_id in records:
        if recorded_id != session_id:
            continue
        if isinstance(pid, int) and pid_alive(pid):
            return True
    return False


def ensure_continuable(transcript: Path) -> bool:
    """Give a compacted transcript a root ``claude -c`` will select. True if rewritten.

    ``claude -c`` walks a conversation back to its chain root and refuses one
    whose root is a ``system``/``compact_boundary`` record - the shape every
    conversation takes once it has been compacted. It then falls back to the
    next-newest transcript, so in a project whose only conversation is
    compacted it answers "No conversation found to continue" against a
    transcript that is intact and resumable by id. That asymmetry is why the
    panel opens such a conversation while the user's terminal cannot.

    Measured on this CLI (2.1.246), in both directions: removing the boundary
    from a refused transcript makes it accepted, and splicing one into an
    accepted transcript makes it refused. Claude's own fork does not help - the
    fork inherits the boundary root and is refused too - so rewriting is the
    only lever the panel has.

    The repair ADDS a record and removes none: a synthetic ``isMeta`` user turn
    becomes the root and the boundary is re-pointed at it, so the boundary's
    ``compactMetadata`` and ``logicalParentUuid`` survive. Every other line is
    written back byte-identical - compact separators, no ASCII escaping - so a
    repaired transcript differs from the original only in the two records it
    touches. It is idempotent, it declines any transcript it cannot parse whole
    or re-encode, and it aborts if the file changed while it worked.
    """
    # ``before`` is taken BEFORE the read, not after. An append that lands
    # while the file is being read is otherwise already inside the baseline,
    # so the size/mtime check below agrees with itself and publishes a record
    # list that never held the turn the user just typed.
    try:
        before = transcript.stat()
        records: list[dict] = []
        root: dict | None = None
        # Iterated rather than slurped, and decided at the root record: the
        # common case is a transcript that is already continuable, and reading
        # a multi-hundred-MB conversation whole only to decline it costs the
        # server the whole file in memory on a panel click. Text-mode iteration
        # also breaks on `\n`/`\r\n`/`\r` alone, where ``str.splitlines``
        # additionally splits on a raw U+2028 - which Claude Code writes
        # unescaped, and which shredded such a transcript into unparseable
        # fragments.
        with transcript.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    # Not ours to rewrite: a file we cannot read whole is one we
                    # cannot write back whole either, and half a transcript is
                    # worse than an unhelpful `-c`.
                    return False
                if not isinstance(record, dict):
                    return False
                records.append(record)
                if (
                    root is None
                    and record.get("parentUuid") is None
                    and record.get("uuid")
                ):
                    root = record
                    if (
                        root.get("type") != "system"
                        or root.get("subtype") != COMPACT_BOUNDARY_SUBTYPE
                    ):
                        # Already continuable, which is the common case and the
                        # idempotent one.
                        return False
    except (OSError, ValueError):
        return False

    if root is None:
        return False

    root_uuid = str(uuid.uuid4())
    synthetic = {
        "parentUuid": None,
        "isSidechain": False,
        "userType": "external",
        "type": "user",
        "isMeta": True,
        "message": {"role": "user", "content": CONTINUE_ROOT_TEXT},
        "uuid": root_uuid,
    }
    # Carried from the boundary rather than invented, so the new root agrees
    # with the conversation it heads on every field the CLI reads.
    for field in ("timestamp", "cwd", "sessionId", "version", "gitBranch"):
        if field in root:
            synthetic[field] = root[field]

    rebuilt: list[dict] = []
    for record in records:
        if record is root:
            rebuilt.append(synthetic)
            rebuilt.append({**record, "parentUuid": root_uuid})
        else:
            rebuilt.append(record)

    # Unique per write. A single shared name makes the rename atomic only
    # against itself - the hazard ``write_json_atomic`` records in core.
    tmp = transcript.with_name(f"{transcript.name}.{uuid.uuid4().hex}.continuable")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            for record in rebuilt:
                handle.write(
                    json.dumps(record, separators=(",", ":"), ensure_ascii=False)
                    + "\n"
                )
            handle.flush()
            os.fsync(handle.fileno())
        after = transcript.stat()
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            # Someone appended while we worked; theirs is the live copy.
            tmp.unlink(missing_ok=True)
            return False
        os.chmod(tmp, before.st_mode & 0o777)
        # The mtime is carried across for the same reason as the mode: this is
        # a repair, not a turn. It also keeps a switch's stamp (``switch``),
        # which a fresh mtime would silently spend.
        os.utime(tmp, (before.st_atime, before.st_mtime))
        os.replace(tmp, transcript)
    except (OSError, UnicodeEncodeError) as err:
        # ``UnicodeEncodeError`` is a ``ValueError``, not an ``OSError``: a lone
        # surrogate re-encodes fine and only fails at the write, and without
        # this clause it would escape a store method the route awaits bare.
        # ``unlink`` is suppressed for the same reason - the handler running on
        # an unwritable directory must not itself be the thing that raises.
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        _log.warning("claude could not make %s continuable: %s", transcript.name, err)
        return False

    _log.info("claude gave %s a root `claude -c` accepts", transcript.name)
    return True


def make_continuable(session_id: str) -> int:
    """Repair every transcript of ``session_id``. Returns how many were rewritten.

    A conversation can sit under two encoded directories at once - a renamed
    project leaves the same id in both - and ``-c`` resolves through whichever
    matches the cwd, so both are repaired.

    Total by construction: every failure inside answers False rather than
    raising, because the callers are a switch and a launch, and neither may
    fail over the shape of a transcript.
    """
    if not is_safe_segment(session_id):
        return 0
    if _conversation_is_live(session_id):
        return 0
    try:
        matches = sorted(
            (claude_dir() / PROJECTS_DIRNAME).glob(
                f"*/{glob.escape(session_id)}.jsonl"
            )
        )
    except OSError:
        return 0
    return sum(1 for match in matches if ensure_continuable(match))


class ClaudeStore(SessionStore):
    """``~/.claude/projects`` as a session store."""

    comm_name = CLI_BINARY

    # -- paths -----------------------------------------------------------

    def _projects_root(self) -> Path:
        return claude_dir() / PROJECTS_DIRNAME

    def _project_dir(self, encoded_path: str) -> Path | None:
        """``projects/<encoded_path>`` when it is a real dir under the root.

        Path-traversal gate for every endpoint that takes an ``encoded_path``:
        a single safe segment, and the resolved directory must still sit under
        the projects root after symlinks.
        """
        if not is_safe_segment(encoded_path):
            return None
        base = self._projects_root().resolve()
        project_dir = (self._projects_root() / encoded_path).resolve()
        try:
            project_dir.relative_to(base)
        except ValueError:
            return None
        return project_dir if project_dir.is_dir() else None

    def _pin(self, encoded_path: str, project_dir: Path) -> str | None:
        """The conversation pinned as this project's current one.

        The core's state file is authoritative. The retired standalone
        extension's ``.jl-current`` sidecar is read as a fallback so an
        upgrading user keeps the conversation they had switched to. It is never
        written, because pins are the core's to keep now - only removed, by
        ``release_switch`` when the pin stops naming it (DEF-PANE-188).
        """
        return state.read_pin(self.provider_id, encoded_path) or _read_legacy_pin(
            project_dir
        )

    # -- resolution ------------------------------------------------------

    def _resolve_latest(
        self,
        project_dir: Path,
        index: dict | None,
        pinned: str | None,
        live_by_cwd: dict[str, dict] | None = None,
    ) -> dict | None:
        """Pick a project's representative conversation, trusting the filesystem.

        Claude's own ``sessions-index.json`` drifts - an interrupted write or a
        crash leaves it naming only an older conversation while newer
        transcripts sit on disk - so the transcripts are scanned directly and
        the index is used for enrichment only.

        Among them the preferred one is the most recent whose recorded cwd is
        consistent with how Claude named this directory. That matters after a
        folder rename: Claude re-homes the old transcripts under the new
        directory but their records still carry the old cwd, so the newest file
        on disk can point at a path that no longer exists. A pin wins over
        recency while it still names a file; a dangling one is ignored and the
        recency scan resumes. Once a conversation created after the pin holds a
        message, the pin is superseded and the recency scan ranks every
        transcript, the clicked one included (``state.pick_current``).

        A conversation a running terminal of this project is on wins over both
        (DEF-SERV-352-CLEAR-PIN-2). ``/clear`` creates the new conversation and
        moves the terminal onto it, but nothing rewrites the pin, so pin and
        recency both still answered the old one - and Clean Up, which keeps
        this function's answer, deleted the conversation the user was working
        in. The terminal's pid file is the only record that knows, so when it
        names a conversation of this project that conversation is chosen, any
        switch stamp no newer than the pin is released, and the pin resumes
        deciding once no terminal runs another conversation. A conversation the
        pin's snapshot already held is the exception: it existed when the user
        chose the pin, so it does not outrank that choice, also when a terminal
        resumes it later (DEF-PANE-402-BRANCH-CURRENT).

        A pin whose transcript records a cwd that does not encode to this
        directory is HONOURED. The cwd check below ranks unpinned transcripts,
        where it is the only evidence of which conversation belongs here; a pin
        is the user saying so outright, and a heuristic does not overrule that.
        It used to, silently, and the cost was not a mis-ranked row: ``switch``
        stamps the transcript and drops the retired extension's sidecar before
        anything consults this function, so the panel reported the switch as
        failed while the stamp it had already written kept ``claude -c`` on
        that conversation for thirty days (docs/defects.md DEF-PANE-192).

        The scan ranks on the raw mtime, not on ``_activity_ms``, and that is
        deliberate: this sort CHOOSES the conversation, and the choice has to
        agree with the one ``claude -c`` makes, which is by mtime and nothing
        else. Ranking on real activity made the panel truthful and the terminal
        disagree with it, which is the reverse of the point - a transcript's
        mtime runs ahead of its last turn whenever anything touched the file
        without adding one. ``_activity_ms`` still answers everywhere a time is
        REPORTED, so the row's label stays honest while its identity stays in
        step with the CLI (docs/defects.md DEF-PANE-184).
        """
        jsonls = list(project_dir.glob("*.jsonl"))
        if not jsonls:
            return None
        jsonls.sort(key=_mtime, reverse=True)
        dirname = project_dir.name

        # The terminal's conversation outranks the pin and recency - also when
        # it IS the pin: a plain id drops the pin's ``known`` snapshot, so a
        # newer conversation cannot supersede the terminal. Release the stamp
        # only when the terminal has left the pinned one; it is thirty days
        # ahead and would keep `claude -c` on the conversation it left. Only
        # stamps at or before the pin's own time: a read that holds an older
        # pin, or none, runs after a newer switch's stamp and before its pin
        # (the switch route's snapshot read, a poll) and must not take that
        # stamp (DEF-SERV-403-SWITCH-STAMP).
        # A live one the snapshot held existed when the user chose the pin - a
        # switch, a click, a branch - and does not outrank it; one created after
        # it (/clear) still does; a dangling pin keeps the old rule
        # (DEF-PANE-402-BRANCH-CURRENT).
        known = getattr(pinned, "known", None)
        chosen_over = (
            known - {pinned}
            if known and (project_dir / f"{pinned}.jsonl").is_file()
            else frozenset()
        )
        live, _ = _live_conversations(live_by_cwd or {}, project_dir, chosen_over)
        if live:
            # A pin without a time releases no stamp, but the retired .jl-current
            # sidecar still goes (DEF-PANE-188, DEF-SERV-403-SWITCH-STAMP).
            if live != pinned:
                self.release_switch(dirname, before=getattr(pinned, "at", None) or 0.0)
            pinned = live

        # A conversation created after the pin supersedes it: the pin stops
        # deciding and the unpinned ranking below runs over every transcript
        # (state.pick_current), so a return to the clicked one takes the row
        # back. The pin's stamp goes too, so `claude -c` follows; a stamp a
        # later switch wrote is kept. The re-sort reads the released mtimes.
        known = getattr(pinned, "known", None)
        fresh = [
            p
            for p in jsonls
            if known is not None and p.stem not in known and _has_conversation(p)
        ]
        if fresh:
            self.release_switch(dirname, before=pinned.at)
            jsonls.sort(key=_mtime, reverse=True)
            pinned = None

        chosen: Path | None = None
        chosen_cwd: str | None = None

        if pinned:
            pin_jsonl = project_dir / f"{pinned}.jsonl"
            if is_safe_segment(pinned) and pin_jsonl.is_file():
                cwd = _jsonl_cwd(pin_jsonl)
                project_path = _project_path_for_cwd(cwd, dirname) if cwd else None
                chosen = pin_jsonl
                # The path is a property of the DIRECTORY, not of whichever
                # conversation is current. A pinned transcript re-homed from
                # another project records a cwd belonging to THAT tree, and
                # adopting it renames the row, launches the terminal in the
                # wrong directory, and points `claude -c` at a different store
                # than the switch just stamped (DEF-PANE-197). The walk does not
                # save it either: it refuses any encoded name with two adjacent
                # dashes, which is every path holding a `.`, `_` or `-` beside a
                # separator. So ask the siblings, which answer for the
                # directory - the same ladder, and the same last resort, as the
                # no-pin branch below.
                chosen_cwd = (
                    project_path
                    or _newest_matching(jsonls, dirname)[1]
                    or _find_path_matching_encoded(dirname)
                    or cwd
                )

        if chosen is None:
            chosen, chosen_cwd = _newest_matching(jsonls, dirname)
        if chosen is None:
            # No transcript records a cwd that encodes to this directory name -
            # the user renamed both the project folder and the encoded dir after
            # the transcripts were written. Walk the filesystem for a real
            # directory that encodes to the name; only if even that fails is the
            # stale cwd accepted.
            chosen = jsonls[0]
            chosen_cwd = _find_path_matching_encoded(dirname) or _jsonl_cwd(chosen)

        sid = chosen.stem
        fs_mtime = _activity_ms(chosen)
        records = _tail_records(chosen)

        indexed: dict | None = None
        if isinstance(index, dict):
            for entry in index.get("entries") or []:
                if isinstance(entry, dict) and entry.get("sessionId") == sid:
                    indexed = entry
                    break

        latest = dict(indexed) if indexed is not None else {
            "sessionId": sid,
            "messageCount": 0,
            "gitBranch": None,
        }
        # The index is distrusted on exactly the two fields it is known to get
        # wrong: an mtime it never refreshed, and an ``originalPath`` that a
        # folder rename left stale.
        #
        # The index's own ``fileMtime`` is discarded outright rather than taken
        # as an upper bound. It is a FILE mtime, and ``_activity_ms`` answers a
        # different question - when the conversation was last written to - whose
        # answer is at or before it. Keeping the larger of the two therefore
        # handed every maintained index entry the raw mtime, which is the one
        # value this row exists to keep off the wire: a switched transcript
        # would report a time 30 days ahead, and the panel's under-a-minute
        # "recently active" blue never turns off for a row whose age is
        # negative (DEF-PANE-180).
        latest["fileMtime"] = fs_mtime
        if chosen_cwd:
            latest["projectPath"] = chosen_cwd
        latest["customTitle"] = records.get("custom_title")
        latest["agentColor"] = records.get("agent_colour")
        return latest

    # -- listing ---------------------------------------------------------

    def list_sessions(self, root_dir: str | None = None) -> list[dict]:
        """One row per project folder, newest first.

        ``root_dir`` is ignored: Claude's store is global, and a conversation
        held outside the directory Jupyter serves is still worth resuming - the
        panel only loses the ability to reveal it in the file browser.
        """
        projects_dir = self._projects_root()
        if not projects_dir.is_dir():
            return []

        pins = state.load_state(self.provider_id)["pins"]
        # One pid-record scan per poll builds both maps, shared by every row.
        states, live_by_cwd = _pid_maps(claude_dir())
        # The shared roster snapshot: served at once, with one background
        # refresh started when stale and a synchronous one only when absent.
        # This is the only path that starts a background refresh, so the
        # panel's 30s poll sets the refresh phase; the context menu reads the
        # snapshot without triggering. The launch path reads ``bg_agents()``
        # live, so this only feeds the row's display marker.
        bg_owned = bg_agents_cached()

        rows: list[dict] = []
        for project_dir in sorted(projects_dir.iterdir()):
            if not project_dir.is_dir():
                continue
            index = load_json(project_dir / INDEX_FILENAME)
            pinned = pins.get(project_dir.name) or _read_legacy_pin(project_dir)
            latest = self._resolve_latest(project_dir, index, pinned, live_by_cwd)
            if latest is None:
                continue

            # ``_resolve_latest`` already picked the cwd consistent with this
            # directory's name when one exists, so its ``projectPath`` is
            # trusted first; the index's ``originalPath`` is the value most
            # likely to be stale after a rename, and the lossy decode is last.
            original_path = (
                index.get("originalPath")
                if isinstance(index, dict)
                and isinstance(index.get("originalPath"), str)
                else None
            )
            project_path: str | None = None
            for candidate in (latest.get("projectPath"), original_path):
                if isinstance(candidate, str) and candidate:
                    project_path = candidate
                    if _encode_path(candidate) == project_dir.name:
                        break
            if not project_path:
                project_path = _decode_dirname(project_dir.name)

            # Honour the conversation's own name: ``/rename`` persists as a
            # ``custom-title`` record, so the chosen transcript's title is
            # authoritative. The pid record's ``name`` (older Claude versions
            # wrote the rename there) is the fallback, then the folder basename.
            session_state = states.get(project_path) or {}
            custom_title = latest.get("customTitle")
            session_name = (
                custom_title
                if isinstance(custom_title, str) and custom_title.strip()
                else session_state.get("name")
            )
            if isinstance(session_name, str) and session_name.strip():
                name, name_source = session_name, "session"
            else:
                name = os.path.basename(project_path) or project_dir.name
                name_source = "basename"

            session_id = latest.get("sessionId") or ""
            rows.append({
                "project_path": project_path,
                "encoded_path": project_dir.name,
                "session_id": session_id,
                "name": name,
                "name_source": name_source,
                "message_count": latest.get("messageCount") or 0,
                "file_mtime": latest.get("fileMtime") or 0,
                "git_branch": latest.get("gitBranch"),
                "extra_sessions": sum(
                    1
                    for p in project_dir.glob("*.jsonl")
                    if p.stem != session_id and _has_conversation(p)
                ),
                "remote_control": bool(session_state.get("remote_control")),
                # The conversation's own ``/color``, already read from the tail
                # scan above - British on the wire and here alike, so the core
                # never re-derives per row what the store has in hand.
                "colour": _TAB_COLOUR_ID.get(latest.get("agentColor") or ""),
                # Set means a live agent holds it, so an open stops that agent
                # before resuming - a resume is refused while it runs. Display
                # only: the launch endpoint decides itself, where it cannot be
                # stale.
                "bg_id": bg_owned.get(session_id),
            })

        # Two encoded folders can resolve to the same cwd - a conversation
        # started before a rename keeps its old folder. The canonical row is the
        # one whose folder name matches the encoding of the path; failing that,
        # the more recent one.
        by_path: dict[str, dict] = {}
        for row in rows:
            path = row["project_path"]
            previous = by_path.get(path)
            if previous is None:
                by_path[path] = row
                continue
            canonical = _encode_path(path)
            is_canonical = row["encoded_path"] == canonical
            was_canonical = previous["encoded_path"] == canonical
            if is_canonical and not was_canonical:
                by_path[path] = row
            elif is_canonical == was_canonical and (
                row["file_mtime"] > previous["file_mtime"]
            ):
                by_path[path] = row

        deduped = list(by_path.values())
        deduped.sort(key=lambda r: r["file_mtime"], reverse=True)
        return deduped

    def list_branches(
        self, encoded_path: str, include_extras: bool = False
    ) -> dict | None:
        """A project's other conversations, newest first.

        The label prefers the branch's own ``custom-title`` record, then the
        index summary, then the first 8 characters of its id. ``bg_id`` is
        filled only when ``include_extras`` is set, and then from the shared
        roster snapshot: a snapshot present (fresh or stale) is served as is
        without spawning or starting a background refresh, so the context-menu
        open never waits on the CLI, never shifts the refresh phase and its
        markers match the row chips; only an absent snapshot refreshes
        synchronously.
        """
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return None
        index = load_json(project_dir / INDEX_FILENAME)
        live_by_cwd = _live_terminal_by_cwd(claude_dir())
        latest = self._resolve_latest(
            project_dir,
            index,
            self._pin(encoded_path, project_dir),
            live_by_cwd,
        )
        if latest is None:
            return None
        current = latest.get("sessionId")

        summaries: dict[str, str] = {}
        if isinstance(index, dict):
            for entry in index.get("entries") or []:
                if isinstance(entry, dict) and isinstance(entry.get("sessionId"), str):
                    summary = entry.get("summary")
                    if isinstance(summary, str) and summary.strip():
                        summaries[entry["sessionId"]] = summary

        # Metadata-only transcripts are the shape Claude writes while a fork
        # or bridge session is being created, not conversations, so they are no
        # branches. The current conversation is exempt whatever its shape: the
        # row already names it, and this path must not second-guess that. A
        # conversation a live terminal runs is listed like any other;
        # ``delete_branches`` keeps every live one, so Clean Up cannot take it
        # (DEF-SERV-358, ACC-SESS-57).
        jsonls = [
            p
            for p in project_dir.glob("*.jsonl")
            if p.stem != current and _has_conversation(p)
        ]
        jsonls.sort(key=_activity_ms, reverse=True)
        # The menu reads the shared snapshot as is: only the sessions listing
        # starts a background refresh, so a menu open never spawns while a
        # snapshot exists and never shifts the refresh phase.
        bg_owned = {}
        if include_extras:
            snapshot = _bg_agents_cache
            bg_owned = (
                snapshot[1] if snapshot is not None else _bg_agents_refresh()
            )
        branches = [
            {
                "session_id": jsonl.stem,
                "file_mtime": _activity_ms(jsonl),
                "label": (
                    _tail_records(jsonl).get("custom_title")
                    or summaries.get(jsonl.stem)
                    or jsonl.stem[:8]
                ),
                "bg_id": bg_owned.get(jsonl.stem),
            }
            for jsonl in jsonls
        ]
        return {
            "current": current,
            "total": len(jsonls) + 1,
            "branches": branches,
        }

    def _current(
        self, encoded_path: str, project_dir: Path, live_by_cwd: dict[str, list[dict]]
    ) -> str | None:
        """The project's current conversation, from one terminal scan."""
        latest = self._resolve_latest(
            project_dir,
            load_json(project_dir / INDEX_FILENAME),
            self._pin(encoded_path, project_dir),
            live_by_cwd,
        )
        return latest.get("sessionId") if latest else None

    def project_session_ids(self, encoded_path: str) -> list[str]:
        """The core's ids plus every conversation a live terminal runs: a /clear
        stub with no message yet is no branch, and a pin snapshot without it
        lets it outrank the pin (DEF-PANE-402-BRANCH-CURRENT)."""
        ids = super().project_session_ids(encoded_path)
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return ids
        _live, live_ids = _live_conversations(
            _live_terminal_by_cwd(claude_dir()), project_dir
        )
        return ids + sorted(live_ids - set(ids))

    def resolve_current(self, encoded_path: str) -> str | None:
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return None
        return self._current(
            encoded_path, project_dir, _live_terminal_by_cwd(claude_dir())
        )

    def switch(self, encoded_path: str, session_id: str) -> dict | None:
        """Make ``session_id`` the project's current conversation.

        On disk: any earlier switch's stamp and the retired
        extension's sidecar are released, the transcript is made selectable,
        and its mtime is stamped ``SWITCH_MTIME_LEAD_S`` into the future -
        which is what makes the panel, not recency, decide what a terminal's
        ``claude -c`` resumes. A plain touch only aligned the
        two until the next append anywhere else in the project, and a sibling
        conversation open in a panel terminal appends constantly, so the panel's
        choice was overtaken within seconds (docs/defects.md DEF-PANE-176). An
        append can only ever write an mtime of "now", so nothing overtakes a
        stamp that is ahead of now. The PIN is the route's job,
        written on the IOLoop thread after this returns - state writes are
        loop-serialised (docs/defects.md DEF-99/DEF-101), and this store used
        to be the one of four whose switch also pinned, from the executor. Its
        old cwd-eligibility condition went with the write: the route pinned
        unconditionally right after, so the condition was unreachable through
        the wire since the port (DEF-101 records the intent it once carried).

        The lead holds until the chosen transcript is itself next written
        to: an append to the chosen file spends its own lead, after which a
        sibling can overtake it. Holding it past that would mean re-stamping on
        a timer, and this extension runs no timers (docs/defects.md
        DEF-PANE-190).
        """
        if not is_safe_segment(session_id):
            return None
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return None
        jsonl = project_dir / f"{session_id}.jsonl"
        if not jsonl.is_file():
            return {"error": "branch_not_found"}
        # One project, one lead. A stamp left on whatever was chosen before
        # outranks every real append for thirty days, so a second switch that
        # only stamped its own target would leave the CLI resolving to the
        # conversation the user just moved off while this row shows the new one
        # (DEF-PANE-186). Released before the stamp below, never after: the two
        # touch the same directory.
        self.release_switch(encoded_path)
        # Making this transcript newest is only half of making `claude -c` land
        # on it; being selectable at all is the other half, and a compacted
        # conversation is not (``make_continuable``).
        make_continuable(session_id)
        try:
            stamp = time.time() + SWITCH_MTIME_LEAD_S
            os.utime(jsonl, (stamp, stamp))
        except OSError as err:
            # Not fatal - the pin still moves the row - but it is the whole of
            # what makes the terminal agree with the row, so a silent failure
            # would read as a working switch. Warned like every other
            # best-effort write in this module.
            _log.warning("claude could not stamp %s: %s", jsonl.name, err)
        return {"requested": session_id}

    def release_switch(self, encoded_path: str, before: float | None = None) -> None:
        """Give the mtime lead back, and with it the claim on ``claude -c``.

        ``before`` (epoch seconds) gives back only the stamps of switches made
        at or before it: a pin read from disk before a newer switch landed must
        not take that switch's stamp.

        The stamp ``switch`` writes is only ever justified by the pin: it says
        "the panel chose this one". Once the pin stops naming that conversation
        the stamp is a second, stale answer to the same question, and because a
        stamp is 30 days ahead it outranks every real append for a month - so a
        terminal kept resuming the conversation the user had already moved on
        from, silently, while the panel showed the right one (DEF-PANE-184).

        Every future-stamped transcript gives back exactly the lead the switch
        added - its mtime minus ``SWITCH_MTIME_LEAD_S``, which is the moment
        the switch happened. That is a subtraction, not a reconstruction: the
        pre-switch mtime is not recorded anywhere, and the file's last recorded
        turn is NOT it. The two routinely disagree, because a repair, a sync or
        this module's own touch moves the mtime without adding a turn; measured
        across the author's own store the gap is 52 minutes at the median and
        85.7 days at the worst. Restoring the turn time would therefore move
        the file backwards to somewhere it has never been, behind conversations
        the user never chose and, at the tail, past the CLI's own retention
        window (DEF-PANE-187).

        A transcript whose mtime is in the future for some OTHER reason - a
        clock ahead of this host's, a home directory shared with a machine that
        has one - is sent back a full lead it never received. That input has
        not been observed here and a guard for it would be a guess at the
        threshold; it is the same assumption the reporting fallback already
        makes, and it is recorded with it under DEF-PANE-182.

        The retired standalone extension's ``.jl-current`` sidecar goes with the
        stamp. ``_pin`` reads it whenever the core holds no pin of its own,
        which is precisely the state a release leaves behind, so a sidecar left
        in place would name the abandoned conversation and the release would
        have moved only half of what says "current" (DEF-PANE-188).
        """
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return
        legacy = project_dir / LEGACY_PIN_FILENAME
        try:
            legacy.unlink(missing_ok=True)
        except OSError as err:
            _log.warning("claude could not drop %s: %s", legacy, err)
        for jsonl in project_dir.glob("*.jsonl"):
            raw = _mtime(jsonl)
            if raw <= time.time():
                continue
            real = raw - SWITCH_MTIME_LEAD_S
            if before is not None and real > before:
                continue
            try:
                os.utime(jsonl, (real, real))
            except OSError as err:
                _log.warning("claude could not release %s: %s", jsonl.name, err)

    # -- mutation --------------------------------------------------------

    def remove(self, encoded_path: str, to_trash: bool = False) -> list[str] | None:
        """Drop a project's whole history.

        One directory disposal, so it is all or nothing: every id the project
        held on success, none of them on failure. The ids are read BEFORE the
        disposal - afterwards there is nothing left to enumerate.
        """
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return None
        known = self.project_session_ids(encoded_path)
        try:
            dispose_path(project_dir, to_trash)
        except OSError:
            return None
        return known

    def delete_branches(
        self, encoded_path: str, session_ids: list, to_trash: bool = False
    ) -> list[str] | None:
        """Drop the named conversations, never the current or a live one.

        Per item, so one unwritable transcript costs its own conversation and
        not the rest of the selection - and the id is left out of the answer,
        which is what keeps the survivor's stored colour. One terminal scan
        keeps the row's primary AND every other live conversation of the
        project, whatever a stale branch list names (DEF-SERV-358).
        """
        if not isinstance(session_ids, list) or not session_ids:
            return None
        if not all(is_safe_segment(sid) for sid in session_ids):
            return None
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return None
        live_by_cwd = _live_terminal_by_cwd(claude_dir())
        keep = self._current(encoded_path, project_dir, live_by_cwd)
        _live, live_ids = _live_conversations(live_by_cwd, project_dir)
        removed: list[str] = []
        for sid in session_ids:
            # Already gone was removed by someone else, silently.
            if (
                sid == keep
                or sid in live_ids
                or not (project_dir / f"{sid}.jsonl").is_file()
            ):
                continue
            try:
                self._dispose_conversation(project_dir, sid, to_trash)
            except OSError as err:
                _log.warning("claude could not dispose of %s: %s", sid, err)
                continue
            removed.append(sid)
        return removed

    def _dispose_conversation(
        self, project_dir: Path, session_id: str, to_trash: bool
    ) -> None:
        """Drop one conversation: its transcript and its subagent directory.

        Anything else in the folder - ``sessions-index.json``, ``memory/`` - is
        left alone.
        """
        dispose_path(project_dir / f"{session_id}.jsonl", to_trash)
        side_dir = project_dir / session_id
        if side_dir.is_dir():
            dispose_path(side_dir, to_trash)

    def fork(
        self, encoded_path: str, session_id: str, name: str | None = None
    ) -> str | None:
        """Create the branch through Claude's native local commands.

        Print mode executes /rename and /color without a model turn. Complete
        both before opening the interactive CLI, which then reads their state.
        """
        project_dir = self._project_dir(encoded_path)
        if project_dir is None or not is_safe_segment(session_id):
            return None
        parent = project_dir / f"{session_id}.jsonl"
        cli = shutil.which(CLI_BINARY)
        if not parent.is_file() or not cli or not name:
            return None
        cwd = (self._resolve_latest(project_dir, None, session_id) or {}).get("projectPath")
        if not isinstance(cwd, str) or not os.path.isdir(cwd):
            return None
        # The colour the parent SHOWS, so judged like every other read: a pick
        # the parent's own later ``/color`` overtook is not copied into the
        # branch, where the ``/color`` below would make it the branch's own
        # colour for good. Read only - this runs pooled, and colour WRITES are
        # loop-serialised (DEF-99); the next listing releases the entry.
        default = self.default_colour(session_id)
        live, _stale = colour_store.judge(
            self.provider_id,
            [session_id],
            self.colour_choice_ms,
            {session_id: default},
        )
        colour = live.get(session_id) or default
        native_colour = next(
            (key for key, value in _TAB_COLOUR_ID.items() if value == colour),
            "default",
        )
        child_id = str(uuid.uuid4())
        commands = [
            [cli, "-p", "--resume", session_id, "--fork-session",
             "--session-id", child_id, f"/rename {name}"],
            [cli, "-p", "--resume", child_id, f"/color {native_colour}"],
        ]
        try:
            for argv in commands:
                result = subprocess.run(
                    argv, cwd=cwd, stdin=subprocess.DEVNULL,
                    capture_output=True, timeout=30,
                )
                if result.returncode != 0:
                    _log.warning("claude branch command failed: %s", argv[-1].split()[0])
                    return None
        except (OSError, subprocess.TimeoutExpired) as err:
            _log.warning("claude could not branch %s: %s", session_id, err)
            return None
        # Dated here, not by the CLI: a --fork-session that copies the parent
        # with its mtime would hand the child a switched parent's future stamp,
        # and release_switch would take back a lead the child never received
        # (DEF-PANE-195).
        try:
            os.utime(project_dir / f"{child_id}.jsonl")
        except OSError as err:
            _log.warning("claude could not date %s: %s", child_id, err)
        return child_id

    def rename(self, encoded_path: str, session_id: str, name: str) -> str | None:
        """Append the ``custom-title`` record the CLI's own ``/rename`` writes.

        The transcript is append-only and the tail reader takes the LAST
        ``custom-title`` it finds, so naming a conversation is one line at the
        end: no rewrite of a file the CLI may be appending to at the same
        moment, and no record shape the CLI does not already write itself.

        The newline before the record is not decoration - a transcript whose
        last write was cut short has no trailing newline, and appending
        straight onto it would fuse this record into that one and lose both.

        The mtime is put back afterwards, for the reason ``ensure_continuable``
        carries it across: naming a conversation is not a turn in it, and an
        append writes an mtime of "now", which SPENDS the thirty-day stamp
        ``switch`` left - after which ``claude -c`` resumes whichever sibling
        was written to next while the panel still shows this one.
        """
        if not is_safe_segment(session_id):
            return None
        project_dir = self._project_dir(encoded_path)
        if project_dir is None:
            return None
        jsonl = project_dir / f"{session_id}.jsonl"
        if not jsonl.is_file():
            return None
        try:
            before = jsonl.stat()
        except OSError as err:
            _log.warning("claude could not rename %s: %s", jsonl.name, err)
            return None
        record = {
            "type": "custom-title",
            "customTitle": name,
            "sessionId": session_id,
        }
        try:
            _append_record(jsonl, record)
        except OSError as err:
            _log.warning("claude could not rename %s: %s", jsonl.name, err)
            return None
        try:
            os.utime(jsonl, (before.st_atime, before.st_mtime))
        except OSError as err:
            # Best-effort, exactly as ``switch`` treats its own stamp: the name
            # is already on disk by now, and answering "rename failed" for a
            # name that WAS written is a worse answer than a spent stamp.
            _log.warning("claude could not restore %s mtime: %s", jsonl.name, err)
        return name

    def move(
        self,
        encoded_path: str,
        session_id: str,
        target_path: str,
        to_trash: bool = False,
    ) -> tuple[str, str] | None:
        """Rename the transcript and its side directory into the target's
        encoded directory, then append ``{"cwd": <target>}``.

        The appended record is the move the shipped skill documents: the tail
        ``cwd`` is what ``_resolve_latest`` reads first, so the target row
        takes the target path directly - without it a target whose path holds
        a ``.``, ``_`` or ``-`` beside a separator falls back to the recorded
        source path, and the row deduplication hides it under the source row.
        ``~/.claude.json``, ``sessions-index.json``, ``tasks/<id>`` and
        ``file-history/<id>`` are left alone: this store trusts the
        transcripts, and the id-keyed directories stay valid. The mtime is
        put back - a move is not activity. Same id, so ``to_trash`` is unused.
        """
        if not is_safe_segment(session_id):
            return None
        src_dir = self._project_dir(encoded_path)
        if src_dir is None:
            return None
        src = src_dir / f"{session_id}.jsonl"
        if not src.is_file():
            return None
        # The route's live check reads /proc; this is the live set delete_branches keeps everywhere.
        if session_id in _live_conversations(_live_terminal_by_cwd(claude_dir()), src_dir)[1]:
            raise MoveRefused("a running terminal is on this conversation; close it first")
        target_encoded = _encode_path(target_path)
        dst_dir = self._projects_root() / target_encoded
        dst = dst_dir / src.name
        if dst.exists() or (dst_dir / session_id).exists():
            raise MoveRefused("the target project already holds this conversation")
        renames = [(src, dst)]
        if (src_dir / session_id).is_dir():
            renames.append((src_dir / session_id, dst_dir / session_id))
        done: list[tuple[Path, Path]] = []
        try:
            before = src.stat()
            dst_dir.mkdir(parents=True, exist_ok=True)
            for old, new in renames:
                os.rename(old, new)
                done.append((old, new))
            _append_record(dst, {"cwd": target_path})
        except OSError as err:
            _log.warning("claude could not move %s: %s", session_id, err)
            for old, new in reversed(done):
                try:
                    os.rename(new, old)
                except OSError as undo:
                    _log.warning("claude could not put back %s: %s", old, undo)
            return None
        try:
            os.utime(dst, (before.st_atime, before.st_mtime))
        except OSError as err:
            # Best-effort, as ``rename`` treats its own: the move is done.
            _log.warning("claude could not restore %s mtime: %s", dst.name, err)
        return session_id, target_encoded

    # -- launch ----------------------------------------------------------

    def launch_argv(
        self,
        cli_path: str,
        *,
        session_id: str | None = None,
        new_session_id: str | None = None,
        mode: str | None = None,
        project_path: str | None = None,
    ) -> list[str]:
        """The argv that opens a conversation.

        The store forks through Claude's own non-interactive commands and mints
        the child id itself (``fork_strategy: server-native``), so a branch
        arrives as ``session_id``.

        Whether a live background agent holds the conversation is decided
        HERE rather than by the caller: an agent can start or finish inside the
        panel's 30s poll window, so an answer read in the browser can be wrong
        by the time the launch lands. A held conversation refuses ``--resume``,
        so the agent is stopped first, mid-turn included, and the conversation
        is resumed in the user's terminal under the same id. Attaching to the
        agent would leave the conversation with it however long the user works
        in that terminal (DEF-PROV-272). ``claude attach`` remains the answer
        only when the stop fails, because the conversation is then still
        reachable through the agent and through nothing else. Only an open
        stops an agent - a new conversation has no agent yet.
        """
        attach_id: str | None = None
        if session_id:
            attach_id = bg_agents(cli_path).get(session_id)
            if attach_id and stop_bg_agent(cli_path, attach_id, session_id):
                attach_id = None

        if session_id and not attach_id:
            # Makes the conversation SELECTABLE by `claude -c`, which a
            # compacted one is not. It no longer makes it selected: the repair
            # carries the old mtime across (see ``ensure_continuable``), so
            # opening a conversation does not move it to the top of the CLI's
            # order - only ``switch`` does that, and only until the pin that
            # justifies it moves. Called off the IOLoop with the rest of this
            # method, and total by construction - a launch may not fail over a
            # transcript's shape. An attach resumes through the agent, never
            # through `-c`, so that path is excluded here rather than left to
            # the liveness check inside.
            make_continuable(session_id)

        if attach_id:
            argv = [cli_path, "attach", attach_id]
        elif session_id:
            argv = [cli_path, "--resume", session_id]
        elif new_session_id:
            argv = [cli_path, "--session-id", new_session_id]
        else:
            argv = [cli_path]
        # ``attach`` takes no options - it answers an extra argument with
        # "warning: extra arguments ignored". The running agent already owns its
        # permission mode, so passing it would print that warning into the
        # user's terminal and promise something it never did.
        if attach_id:
            return argv
        if mode == MODE_SKIP_PERMISSIONS:
            argv.append("--dangerously-skip-permissions")
        return argv

    # -- terminal identity ----------------------------------------------

    def owns_pid(self, pid: int) -> bool:
        """Whether the process at ``pid`` is Claude Code, whichever distribution.

        One identity guards both the terminal probe and the pid-file scan:
        ``sessions/<pid>.json`` can outlive its process, so a live record and
        an opened terminal must answer it the same way.
        """
        return _is_claude_process(pid)

    def parse_session_id(self, cmdline: bytes) -> str | None:
        """The conversation a Claude cmdline is running, from its flags.

        A cmdline carrying both ``--resume <a>`` and ``--session-id <b>``
        runs ``<b>`` (``--fork-session`` forks ``<a>`` into it), so
        ``--session-id`` wins over ``--resume`` when both are present. Both the
        ``--flag <value>`` and ``--flag=<value>`` forms are understood; a
        cmdline with neither flag is a brand-new conversation (None).
        """
        args = cmdline_args(cmdline)
        return flag_value(args, "--session-id") or flag_value(args, "--resume")

    def session_id_for_pid(self, pid: int) -> str | None:
        """The conversation the Claude process at ``pid`` is on.

        An attach client is checked FIRST, and only it. Claude never prunes
        ``sessions/``, so a pid file left by a long-dead process can name the
        pid an attach client later gets. Every other launch flavour overwrites
        such a leftover with its own pid file; an attach client writes none, so
        the stale id would win permanently - focusing this terminal for an
        unrelated row and tinting it with that conversation's colour. Its argv
        is self-identifying and mutually exclusive with the flags below, so
        checking it first changes no other path.
        """
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmdline = fh.read()
        except OSError:
            return None
        short = _parse_attach_id(cmdline)
        attached = _expand_short_session_id(short) if short else None
        return (
            attached
            or _session_id_from_pidfile(pid)
            or self.parse_session_id(cmdline)
        )

    # -- colour ----------------------------------------------------------

    def default_colour(self, session_id: str) -> str | None:
        """The conversation's own ``/color`` colour, as a tab colour id.

        For the TERMINAL probe only - once per probed terminal, never per row.
        A row carries its own colour from the tail scan ``list_sessions``
        already performs; a probed terminal may be running any conversation of
        a project, including one no row represents, and resolving that by row
        would clear the tint of every such terminal.
        """
        path = self._transcript(session_id)
        if path is None:
            return None
        return _TAB_COLOUR_ID.get(_tail_records(path).get("agent_colour") or "")

    def colour_choice_ms(self, session_id: str) -> int | None:
        """When ``/color`` last ran in this conversation, in epoch ms.

        Read from the same memoised tail scan as ``default_colour``, so a
        ``/color`` that has scrolled out of the last ``_TAIL_BYTES`` reads as
        None - no evidence, which keeps a stored pick rather than releasing it.
        A Claude fork writes no colour-store entry for the branch: the branch
        route copies a parent's entry only for a provider whose colour source
        is not native, and ``fork`` writes none. ``fork`` runs ``/color`` in
        the branch with the colour the parent shows, which sets the branch's
        ``agent-color``; that run is print mode, so it is no choice time here
        (``_COLOUR_COMMAND_TAG``). The branch's choice time is the newest
        ``/color`` that ``--fork-session`` copied from the parent, with its
        original time - with no entry to release it changes nothing, and a pick
        made on the branch's tab afterwards is newer than it.
        """
        path = self._transcript(session_id)
        if path is None:
            return None
        return iso_ms(_tail_records(path).get("colour_command"))

    def _transcript(self, session_id: str) -> Path | None:
        """The transcript of one conversation in any project, or None. The id
        is a file NAME, never a glob pattern, so it is escaped before it
        reaches the glob."""
        if not is_safe_segment(session_id):
            return None
        try:
            for path in self._projects_root().glob(
                f"*/{glob.escape(session_id)}.jsonl"
            ):
                return path
        except OSError:
            return None
        return None


DESCRIPTOR = ProviderDescriptor(
    id="claude",
    label="Claude Code",
    cli_binary=CLI_BINARY,
    capabilities=Capabilities(
        # Native local commands finish the fork before its terminal opens.
        fork_strategy="server-native",
        # Claude supplies a conversation's DEFAULT colour through ``/color``;
        # a colour the user sets on the tab overrides it and is remembered,
        # until a later ``/color`` takes over (``colour_choice_ms``).
        colour_source="native",
        launch_modes=(MODE_SKIP_PERMISSIONS,),
        # A name is a ``custom-title`` record appended to the transcript,
        # which is what the CLI's own ``/rename`` writes.
        can_rename=True,
        # The transcript moves between encoded directories under its own id.
        can_move=True,
    ),
    legacy=LegacySource(
        plugin_id="jupyterlab_claude_code_extension",
        state_file="~/.claude/jupyterlab_claude_code_extension.json",
        settings_map={
            "dangerouslySkipPermissions": (
                f"providers.claude.{MODE_SKIP_PERMISSIONS}"
            ),
        },
    ),
)

STORE = ClaudeStore()
