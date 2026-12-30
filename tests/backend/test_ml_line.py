"""The line of calls to Mercado Libre: who goes next, and how fast."""

import socket
import threading
import time

import pytest

from ml_line import ClientGone, MlLine


def _wait_for(condition):
    limit = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < limit, "it never happened"
        time.sleep(0.002)


def _served(line, asks):
    """The order in which `asks` (kind, background) are served when all of them wait behind a first call."""
    order, threads = [], []
    line.wait_turn("first")  # the next turn comes up one interval later: time enough for all to be in line

    def ask(name, kind, background):
        line.wait_turn(kind, background=background)
        order.append(name)

    for n, (kind, background) in enumerate(asks):
        thread = threading.Thread(target=ask, args=(f"{kind}{n}", kind, background), daemon=True)
        thread.start()
        threads.append(thread)
        _wait_for(lambda n=n: sum(line.status()[key] for key in ("waiting", "background_waiting")) == n + 1)
    for thread in threads:
        thread.join(10)
    return order


def test_background_waits_for_whoever_is_waiting():
    assert _served(MlLine(interval=0.2), [("notice", True), ("order", False)]) == ["order1", "notice0"]


def test_background_gets_one_of_every_five():
    order = _served(MlLine(interval=0.2), [("notice", True)] + [("order", False)] * 6)

    assert order.index("notice0") <= 4


def test_many_of_a_kind_take_turns_with_the_rest():
    order = _served(MlLine(interval=0.2), [("shipment", False)] * 5 + [("order", False)])

    assert order.index("order5") == 1


def test_one_call_per_interval():
    line, turns = MlLine(interval=0.05), []
    for _ in range(4):
        line.wait_turn("order")
        turns.append(time.monotonic())

    assert min(b - a for a, b in zip(turns, turns[1:])) >= 0.045


def test_a_read_whose_client_hung_up_spends_no_turn():
    line = MlLine(interval=1)

    with pytest.raises(ClientGone):
        line.wait_turn("order", alive=lambda: False)
    started = time.monotonic()
    line.wait_turn("order", alive=lambda: True)

    assert time.monotonic() - started < 0.5
    assert line.status()["dropped_client_gone"] == 1


def test_whether_the_client_hung_up_is_read_from_its_socket():
    app_module = pytest.importorskip("app")
    ours, theirs = socket.socketpair()
    with app_module.app.test_request_context(environ_overrides={"werkzeug.socket": ours}):
        alive = app_module._client_still_there()

    assert alive()
    theirs.close()
    assert not alive()
    ours.close()
    assert not alive()


def test_many_open_connections_do_not_look_like_a_client_that_hung_up():
    """select() refuses descriptors from 1024 on: under load every read would have been dropped."""
    import fcntl
    import resource

    app_module = pytest.importorskip("app")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1100:
        pytest.skip("this machine allows too few open files")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1100), hard))
    ours, theirs = socket.socketpair()
    high = socket.socket(fileno=fcntl.fcntl(ours, fcntl.F_DUPFD, 1050))
    try:
        with app_module.app.test_request_context(environ_overrides={"werkzeug.socket": high}):
            assert app_module._client_still_there()()
    finally:
        for sock in (ours, theirs, high):
            sock.close()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
