"""Ends the process when the HTTP listener is gone but the process lives on.

Windows' ProactorEventLoop closes its listening socket for good when AcceptEx
fails: asyncio logs "Accept failed on a socket", calls ``sock.close()`` and
never rebinds. A client aborting a connection mid-handshake is enough to
trigger it, arriving as ``[WinError 64]``. uvicorn is never told, so the event
loop keeps spinning and the worker thread keeps draining the queue while
nothing can reach the port. On 2026-11-25 that left the server unreachable for
19 hours behind a log that looked healthy throughout.

Dying that way is worse than crashing, because Task Scheduler still sees a
live instance: with MultipleInstances=IgnoreNew it refuses to start a
replacement (0x800710E0), so Uptime Kuma's auto-restart swings every five
minutes and never connects. Ending the process is the whole fix - the task
returns to Ready and the restart that already exists takes hold.

app/serve.py now runs the SelectorEventLoop, which treats a client-side abort
as the false alarm it is. So this is the backstop for the next way a listener
can go missing, not the fix for that bug.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from typing import Protocol

log = logging.getLogger("stt.watchdog")

# Distinct from a clean stop (0) and from uvicorn's startup failure (3), so
# agent.log and Task Scheduler's LastTaskResult say which path ended the run.
EXIT_CODE = 70

# Addresses that mean "every interface"; none of them can be dialled back.
WILDCARDS = frozenset({"", "*", "0.0.0.0", "::", "[::]"})


class Serving(Protocol):
    """The part of ``uvicorn.Server`` the watchdog reads and writes."""

    started: bool
    should_exit: bool
    force_exit: bool


def probe_target(host: str) -> str:
    """The address to dial for a server bound to ``host``."""
    return "127.0.0.1" if host in WILDCARDS else host


def _hard_exit(code: int) -> None:  # pragma: no cover - replaced in tests
    logging.shutdown()
    os._exit(code)


class ListenerWatchdog(threading.Thread):
    def __init__(
        self,
        server: Serving,
        host: str,
        port: int,
        *,
        interval: float = 30.0,
        timeout: float = 5.0,
        strikes: int = 3,
        shutdown_grace: float = 45.0,
    ) -> None:
        super().__init__(name="stt-watchdog", daemon=True)
        self.server = server
        self.host = probe_target(host)
        self.port = port
        self.interval = interval
        self.timeout = timeout
        # One refused connection is not a dead server: under load Windows
        # answers a full accept backlog with a reset. Only a run of them is.
        self.strikes = strikes
        self.shutdown_grace = shutdown_grace

    def run(self) -> None:
        if not self._wait_until_serving():
            return
        log.info("watching %s:%d every %.0fs", self.host, self.port, self.interval)
        strikes = 0
        while not self._stopping():
            time.sleep(self.interval)
            if self._stopping():
                return
            if self.reachable():
                strikes = 0
                continue
            strikes += 1
            log.warning(
                "listener %s:%d did not answer (%d/%d)",
                self.host,
                self.port,
                strikes,
                self.strikes,
            )
            if strikes >= self.strikes:
                self.bail_out()
                return

    def reachable(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), self.timeout):
                return True
        except OSError:
            return False

    def bail_out(self) -> None:
        log.critical(
            "listener %s:%d is gone while the process is alive; stopping so a "
            "restart can take hold",
            self.host,
            self.port,
        )
        # Ask uvicorn first: its shutdown closes the store and frees VRAM, and
        # a job left running is requeued by the next start either way. A wedged
        # loop would never read the flag, which is why the wait is bounded.
        self.server.should_exit = True
        time.sleep(self.shutdown_grace)
        log.critical("still running %.0fs later; exiting hard", self.shutdown_grace)
        _hard_exit(EXIT_CODE)

    # --- plumbing ----------------------------------------------------------
    def _wait_until_serving(self) -> bool:
        """Hold off until uvicorn is up, so startup cannot draw a strike."""
        while not self.server.started:
            if self._stopping():
                return False
            time.sleep(0.1)
        return True

    def _stopping(self) -> bool:
        return self.server.should_exit or self.server.force_exit
