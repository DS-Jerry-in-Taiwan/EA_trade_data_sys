from service.runtime import supervisor


def test_session_owner_starts_before_readers_and_stops_last():
    names = [name for name, _module, _log in supervisor.CHILD_ENTRYPOINTS]
    assert names[0] == "session-owner"
    assert names[1:] == ["tick-worker", "history-worker", "api-gateway"]
    assert list(reversed(names))[0] == "api-gateway"
    assert list(reversed(names))[-1] == "session-owner"


def test_owner_entrypoint_is_explicit():
    assert supervisor.SESSION_OWNER_ENTRYPOINT[1] == "service.entrypoints.session_owner"


def test_wait_for_owner_socket_ignores_a_stale_socket(tmp_path, monkeypatch):
    import socket
    from pathlib import Path

    import pytest

    path = tmp_path / "mt5-owner.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()  # left behind by an owner that was killed
    monkeypatch.setenv("MT5_OWNER_SOCKET", str(path))

    class Running:
        def poll(self):
            return None

    runner = supervisor.Supervisor(Path(tmp_path), shutdown_timeout=0.3)
    with pytest.raises(RuntimeError, match="did not bind"):
        runner._wait_for_owner_socket(Running())


def test_wait_for_owner_socket_returns_when_owner_listens(tmp_path, monkeypatch):
    import socket
    from pathlib import Path

    path = tmp_path / "mt5-owner.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    monkeypatch.setenv("MT5_OWNER_SOCKET", str(path))

    class Running:
        def poll(self):
            return None

    try:
        supervisor.Supervisor(Path(tmp_path), shutdown_timeout=0.3)._wait_for_owner_socket(Running())
    finally:
        server.close()
