from __future__ import annotations

import itertools
import socket
import threading
import time
from typing import Iterator

import pytest

from app import watchdog
from app.watchdog import ListenerWatchdog


class FakeServer:
    """Stands in for uvicorn.Server: three flags are all the watchdog touches."""

    def __init__(self, started: bool = True) -> None:
        self.started = started
        self.should_exit = False
        self.force_exit = False


class Scripted(ListenerWatchdog):
    """Reads probe answers off a script instead of dialling a socket."""

    def __init__(self, *args, answers: Iterator[bool], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.answers = answers
        self.calls = 0

    def reachable(self) -> bool:
        self.calls += 1
        return next(self.answers)


def scripted(server: FakeServer, answers: Iterator[bool], **kwargs) -> Scripted:
    opts = {"interval": 0.01, "strikes": 3, "shutdown_grace": 0.0, **kwargs}
    return Scripted(server, "0.0.0.0", 1, answers=answers, **opts)


@pytest.mark.parametrize(
    "host,expected",
    [
        ("0.0.0.0", "127.0.0.1"),
        ("::", "127.0.0.1"),
        ("[::]", "127.0.0.1"),
        ("*", "127.0.0.1"),
        ("", "127.0.0.1"),
        ("127.0.0.1", "127.0.0.1"),
        ("10.0.0.5", "10.0.0.5"),
    ],
)
def test_a_wildcard_bind_is_probed_over_loopback(host: str, expected: str) -> None:
    assert watchdog.probe_target(host) == expected


def test_reachable_follows_a_real_listener() -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    dog = ListenerWatchdog(FakeServer(), "0.0.0.0", port, timeout=1.0)
    try:
        assert dog.reachable()
    finally:
        listener.close()
    # Exactly the shape of the outage this guards against: the port is gone
    # while the process that owned it is still here.
    assert not dog.reachable()


def test_a_run_of_misses_ends_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    codes: list[int] = []
    exited = threading.Event()

    def record(code: int) -> None:
        codes.append(code)
        exited.set()

    monkeypatch.setattr(watchdog, "_hard_exit", record)
    server = FakeServer()
    dog = scripted(server, itertools.repeat(False))
    dog.start()

    assert exited.wait(5), "the watchdog never gave up on a dead listener"
    assert codes == [watchdog.EXIT_CODE]
    # uvicorn gets asked to wind down first; the hard exit is the fallback.
    assert server.should_exit is True
    assert dog.calls == 3, "it acted on a different number of misses than asked"
    dog.join(timeout=5)


def test_a_recovered_probe_clears_the_strikes(monkeypatch: pytest.MonkeyPatch) -> None:
    exited = threading.Event()
    monkeypatch.setattr(watchdog, "_hard_exit", lambda code: exited.set())
    server = FakeServer()
    dog = scripted(server, itertools.cycle([False, False, True]))
    dog.start()
    try:
        assert not exited.wait(0.5), "two misses out of three were treated as death"
        assert dog.calls > 3, "the watchdog stopped probing"
    finally:
        server.should_exit = True
        dog.join(timeout=5)


def test_startup_cannot_draw_a_strike(monkeypatch: pytest.MonkeyPatch) -> None:
    exited = threading.Event()
    monkeypatch.setattr(watchdog, "_hard_exit", lambda code: exited.set())
    server = FakeServer(started=False)
    dog = scripted(server, itertools.repeat(False), strikes=1)
    dog.start()
    try:
        time.sleep(0.3)
        assert dog.calls == 0, "it probed a port uvicorn had not bound yet"
        assert not exited.is_set()
    finally:
        server.should_exit = True
        dog.join(timeout=5)


def test_a_requested_stop_is_not_mistaken_for_death(monkeypatch: pytest.MonkeyPatch) -> None:
    exited = threading.Event()
    monkeypatch.setattr(watchdog, "_hard_exit", lambda code: exited.set())
    server = FakeServer()
    server.should_exit = True
    dog = scripted(server, itertools.repeat(False))
    dog.start()
    dog.join(timeout=5)

    assert not dog.is_alive()
    assert dog.calls == 0
    assert not exited.is_set()
