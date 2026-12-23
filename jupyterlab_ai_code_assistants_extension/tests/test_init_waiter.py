"""The terminal-init waiter, driven against a real pty.

``_INIT_WAITER`` is a bash one-liner whose whole job is that the assistant
starts in a window a person can read. Nothing but a real pty can answer whether
it does: the grammar is testable by eye and was wrong anyway - both timeout
paths exec'd at 1x1 (DEF-47). The pty is spawned through ptyprocess's
``PtyProcessUnicode.spawn``, which is how terminado 0.18.1's ``PtyWithClients``
spawns it for ``LaunchHandler``, and how terminado 0.19.0 does with
``PTYPROCESS_USE_FORK=1``: ptyprocess sizes the pty 24x80 in the child before
the exec and once more from the parent after it. Otherwise terminado 0.19.0
uses its own posix_spawn helper where it can, which sizes the pty before the
spawn and resizes nothing after it. Each test then does what ``LaunchHandler``
does once the spawn has returned: it marks the pty 1x1, writes one newline,
which the waiter reads before its poll, and arms the 5 s restore. The argv the
waiter wraps reports the size the assistant would have been handed.
"""
from __future__ import annotations

import re
import threading
import time

import pytest

from jupyterlab_ai_code_assistants_extension.core.routes import _unmark, _wrap_with_init


ptyprocess = pytest.importorskip("ptyprocess")

# What the exec'd assistant sees as its window, printed on the pty.
PROBE = ["/bin/sh", "-c", "stty size"]
SIZE_RE = re.compile(r"(\d+)\s+(\d+)")
# A browser attach, in rows and columns. Deliberately unlike the 24x80 the pty
# is born with, so a client's size is told apart from the spawn size.
CLIENT_ROWS, CLIENT_COLS = 30, 120
# Seconds between the newline and a late client's resize: long after a waiter
# that stopped waiting has exec'd, well inside the 5 s poll.
LATE = 2.0
# Seconds from the spawn to a late server resize: long after a waiter that did
# not wait for the newline has polled its pty.
SERVER_LATE = 1.0
# The waiter's read of the newline, and the seconds a stalled waiter sleeps
# after it.
LINE_READ = "read -r -t 5 _ 2>/dev/null; "
STALL = 0.5


def _spawn_waiter(argv: list[str] | None = None):
    """Spawn the waiter and drain its pty on a thread."""
    proc = ptyprocess.PtyProcessUnicode.spawn(
        argv or _wrap_with_init(PROBE), cwd="/tmp"
    )
    out: list[str] = []

    def drain() -> None:
        while True:
            try:
                out.append(proc.read(1024))
            except EOFError:
                return

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    return proc, reader, out


def _start(proc) -> None:
    """What ``LaunchHandler`` does to the pty once the spawn has returned."""
    proc.setwinsize(1, 1)
    proc.write("\n")
    restore = threading.Timer(5, _unmark, (proc,))
    restore.daemon = True
    restore.start()


def _size_printed(reader: threading.Thread, out: list[str]) -> str:
    """Wait for the probe to exit and answer the size it printed."""
    reader.join(timeout=60)
    # ``clear`` precedes the exec, so the last two numbers on the pty are the
    # probe's own answer rather than anything the escape sequences carry.
    found = SIZE_RE.findall("".join(out).replace("\x1b", " "))
    assert found, f"probe printed no size: {''.join(out)!r}"
    return "x".join(found[-1])


def test_init_waiter_never_execs_into_a_one_by_one_window():
    """With no client the timeout hands the assistant a usable window (DEF-47).

    Nothing resizes the pty after the mark, so at 5 s the route's restore
    gives the pty terminado's 24x80 spawn size back, which ends the poll.
    """
    proc, reader, out = _spawn_waiter()
    _start(proc)
    assert _size_printed(reader, out) == "24x80"


def test_init_waiter_still_waits_for_a_client():
    """A client that resizes ``LATE`` seconds after the newline wins the window."""
    proc, reader, out = _spawn_waiter()
    _start(proc)
    time.sleep(LATE)
    proc.setwinsize(CLIENT_ROWS, CLIENT_COLS)
    assert _size_printed(reader, out) == f"{CLIENT_ROWS}x{CLIENT_COLS}"


def test_init_waiter_waits_for_the_newline_past_the_servers_late_resize():
    """The poll starts only after the newline and the mark (DEF-SERV-416).

    terminado 0.18.1 spawns through ptyprocess, which sets the 24x80 spawn size
    once more from the parent after the exec, in no order with the waiter.
    Here it lands ``SERVER_LATE`` seconds after the spawn, and the mark and the
    newline follow it, as ``LaunchHandler`` writes them once the spawn has
    returned. A waiter that did not wait for the newline has polled the
    unmarked 24x80 long before, taken it for a client and exec'd at it; this
    one gives the window to the client that resizes after the newline.
    """
    proc, reader, out = _spawn_waiter()
    time.sleep(SERVER_LATE)
    proc.setwinsize(24, 80)
    _start(proc)
    proc.setwinsize(CLIENT_ROWS, CLIENT_COLS)
    assert _size_printed(reader, out) == f"{CLIENT_ROWS}x{CLIENT_COLS}"


def test_init_waiter_starts_a_client_of_the_spawn_size_at_once():
    """A client of exactly the 24x80 spawn size ends the poll when it resizes.

    The size alone cannot tell this attach from the 5 s timeout, which gives
    the pty the same 24x80, so the time from the resize to the probe's exit is
    asserted as well, against a bound well under the 5 s.
    """
    proc, reader, out = _spawn_waiter()
    _start(proc)
    resized = time.monotonic()
    proc.setwinsize(24, 80)
    assert _size_printed(reader, out) == "24x80"
    assert time.monotonic() - resized < 2.0


def test_init_waiter_starts_at_a_size_set_while_it_stalls_after_the_newline():
    """A client resize during a stall after the newline is kept (DEF-SERV-417).

    The waiter sleeps ``STALL`` seconds once it has read the newline, as a
    waiter starved of CPU would, and the client resizes ``STALL / 2`` seconds
    after the newline, inside that sleep. The mark came before the newline, so
    that resize is the last size change and the poll's first read ends on it. A
    waiter that marked its own pty after the newline overwrote the client's
    size with the mark, waited out the 5 s and started at the size it then
    restored.
    """
    argv = _wrap_with_init(PROBE)
    assert LINE_READ in argv[2]
    argv[2] = argv[2].replace(LINE_READ, f"{LINE_READ}sleep {STALL}; ", 1)
    proc, reader, out = _spawn_waiter(argv)
    _start(proc)
    time.sleep(STALL / 2)
    resized = time.monotonic()
    proc.setwinsize(CLIENT_ROWS, CLIENT_COLS)
    assert _size_printed(reader, out) == f"{CLIENT_ROWS}x{CLIENT_COLS}"
    assert time.monotonic() - resized < 2.0
