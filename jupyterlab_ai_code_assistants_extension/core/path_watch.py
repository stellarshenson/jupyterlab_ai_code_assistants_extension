"""Watch the server's PATH directories for assistant binaries coming and going.

ACC-PROV-267-INSTALL-WATCH: installing or uninstalling an assistant CLI while
JupyterLab runs must add or drop that assistant's panel at once, with no page
reload and no timer. This module watches every directory on the server's PATH
with Linux inotify and reports one burst of filesystem changes as one call.

The callback runs on the watcher thread. The caller owns handing work back to
the IOLoop: the inotify reads and the debounce never touch the loop every
other extension in the lab shares.

Linux only. Everywhere else ``watch`` returns a no-op watcher, so the server
still starts and the panels work exactly as before.

shortcut: a PATH directory that is missing is watched through its nearest
existing ancestor, so one created later is seen one level at a time; an
existing directory that refuses a watch is not seen inside. Some network
filesystems (NFS, SMB) do not emit local inotify events at all. Upgrade if
assistants are installed into a network filesystem, or below a directory
that refuses a watch.
"""
from __future__ import annotations

import ctypes
import os
import select
import sys
import threading

#: The name the one watch thread carries; a test reads it to prove the
#: callback runs off the main thread.
THREAD_NAME = "jupyterlab-ai-code-assistants-path-watch"

#: How long the watched set must stay quiet after an event before the whole
#: burst is reported once, in seconds. Installers write several files.
DEBOUNCE_S = 0.2

# Linux inotify masks (inotify.h). A binary appearing is a create, a move in
# or a chmod; disappearing is a delete or a move out.
IN_ATTRIB = 0x00000004
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
MASK = IN_CREATE | IN_ATTRIB | IN_DELETE | IN_MOVED_TO | IN_MOVED_FROM

#: An ancestor of a missing PATH directory needs only the two events that can
#: bring that directory into existence.
ANCESTOR_MASK = IN_CREATE | IN_MOVED_TO

_libc = None


def _functions():
    """``(inotify_init1, inotify_add_watch)`` with their signatures set.

    ``ctypes`` truncates a pointer-sized return to ``int`` without ``restype``,
    so the signatures are set before either call.
    """
    global _libc
    if _libc is None:
        # The process's own symbols: libc's inotify calls without a library
        # lookup, which can spawn ldconfig on the server's startup path.
        _libc = ctypes.CDLL(None, use_errno=True)
        init1 = _libc.inotify_init1
        init1.argtypes = [ctypes.c_int]
        init1.restype = ctypes.c_int
        add_watch = _libc.inotify_add_watch
        add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        add_watch.restype = ctypes.c_int
    return _libc.inotify_init1, _libc.inotify_add_watch


class _NoopWatcher:
    """A watcher that does nothing: not Linux, or no inotify behind ctypes."""


def _drain(fd: int) -> None:
    """Consume the burst: return once ``DEBOUNCE_S`` passes with nothing new.

    The select timeout is the quiet interval, not a poll: between bursts the
    main loop blocks in select with no timeout and wakes only on an event.
    """
    while select.select([fd], [], [], DEBOUNCE_S)[0]:
        os.read(fd, 65536)


def _run(fd: int, rescan, callback) -> None:
    """Block on the inotify fd, report one call per burst; watcher thread.

    ``rescan`` runs after every burst: the watch set is not fixed, because a
    PATH directory can be created after the watcher starts.
    """
    try:
        while True:
            select.select([fd], [], [])
            _drain(fd)
            rescan()
            callback()
    finally:
        os.close(fd)


def watch(directories, callback):
    """Watch every directory in ``directories``, and the nearest existing
    ancestor of one that is missing; call ``callback`` once per burst of
    creates, deletes and moves.

    Returns a handle, or a no-op watcher when inotify is unavailable. The
    callback is called on one daemon thread named ``THREAD_NAME``.
    """
    if not sys.platform.startswith("linux"):
        return _NoopWatcher()
    try:
        init1, add_watch = _functions()
    except (OSError, AttributeError):
        return _NoopWatcher()
    fd = init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        return _NoopWatcher()
    directories = list(dict.fromkeys(directories))

    def add_pass() -> int:
        """Watch each existing entry with the full mask and the nearest
        existing ancestor of each missing entry with ``ANCESTOR_MASK``;
        answer how many watches this pass added.

        Run after every burst as well as at start, so a directory created
        later is watched one level at a time: its creation adds a direct
        watch, and a still-missing entry moves its ancestor watch down.
        """
        existing = {d for d in directories if d and os.path.isdir(d)}
        added = 0
        for directory in existing:
            if add_watch(fd, os.fsencode(directory), MASK) >= 0:
                added += 1
        for directory in directories:
            if not directory or directory in existing:
                continue
            ancestor = os.path.dirname(directory)
            while ancestor and not os.path.isdir(ancestor):
                ancestor = os.path.dirname(ancestor)
            # A directly watched directory keeps its wider mask: adding the
            # same path again with the narrower one would replace the mask.
            if ancestor and ancestor not in existing:
                if add_watch(fd, os.fsencode(ancestor), ANCESTOR_MASK) >= 0:
                    added += 1
        return added

    if not add_pass():
        os.close(fd)
        return _NoopWatcher()
    thread = threading.Thread(
        target=_run, args=(fd, add_pass, callback), name=THREAD_NAME, daemon=True
    )
    thread.start()
    return thread
