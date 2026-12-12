from service.runtime import supervisor


def test_session_owner_starts_before_readers_and_stops_last():
    names = [name for name, _module, _log in supervisor.CHILD_ENTRYPOINTS]
    assert names[0] == "session-owner"
    assert names[1:] == ["tick-worker", "history-worker", "api-gateway"]
    assert list(reversed(names))[0] == "api-gateway"
    assert list(reversed(names))[-1] == "session-owner"


def test_owner_entrypoint_is_explicit():
    assert supervisor.SESSION_OWNER_ENTRYPOINT[1] == "service.entrypoints.session_owner"
