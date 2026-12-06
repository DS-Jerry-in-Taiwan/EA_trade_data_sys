import argparse
import json
import os
import stat
from types import SimpleNamespace

import pytest

from service.config.time import BrokerTimeSettings
from service.entrypoints import replay_export as cli
from service.replay_export import ReplayExportError

from .test_replay_export import END, START, FakeClient, bar, deal, order


class ReadyClient(FakeClient):
    def session_status(self, refresh=False):
        status = super().session_status(refresh)
        status["state"] = "ready"
        return status


SETTINGS = SimpleNamespace(
    connection=SimpleNamespace(mode="terminal"),
    symbol_aliases={},
    broker_time=BrokerTimeSettings(source="mt5-server-time"),
)


@pytest.fixture
def private_root(tmp_path):
    root = tmp_path / "private"
    root.mkdir()
    os.chmod(root, 0o700)
    identity = root / "identities.json"
    identity.write_text(json.dumps({"profiles": {"demo": "acct-a"}}), encoding="utf-8")
    os.chmod(identity, 0o600)
    return root, identity


def _args(identity, output_dir):
    return argparse.Namespace(
        config=None, identity_file=identity, profile="demo", symbol="XAUUSD",
        start=START, end=END, timeframe="M5", output_dir=output_dir,
    )


def _run(args, **client_kwargs):
    return cli.run_export(
        args,
        client_factory=lambda **_: ReadyClient(**client_kwargs),
        settings_loader=lambda _path: SETTINGS,
    )


def test_publishes_owner_only_bundle_without_identity(private_root):
    root, identity = private_root
    destination, state = _run(
        _args(identity, root / "export"),
        deals=[deal(ticket=1)], orders={20: [order()]}, bars=[bar()],
    )

    assert state == "partial"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o700
    names = sorted(path.name for path in destination.iterdir())
    assert names == ["bars.csv", "deals.csv", "manifest.json", "orders.csv"]
    for path in destination.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert "acct-a" not in path.read_text(encoding="utf-8")
    manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["deal_count"] == 1
    assert manifest["missing_referenced_orders"] == 0


def test_existing_destination_is_refused_and_no_staging_is_left(private_root):
    root, identity = private_root
    existing = root / "export"
    existing.mkdir(mode=0o700)

    with pytest.raises(FileExistsError):
        _run(_args(identity, existing), deals=[], orders={}, bars=[])

    assert list(existing.iterdir()) == []
    assert not [path for path in root.iterdir() if path.name.startswith(".replay-staging-")]


def test_identity_file_readable_by_others_is_refused(private_root):
    root, identity = private_root
    os.chmod(identity, 0o644)

    with pytest.raises(ValueError, match="group or others"):
        _run(_args(identity, root / "export"), deals=[], orders={}, bars=[])

    assert not (root / "export").exists()


def test_output_parent_open_to_others_is_refused(private_root, tmp_path):
    _root, identity = private_root
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o755)

    with pytest.raises(ValueError, match="owner-only"):
        _run(_args(identity, shared / "export"), deals=[], orders={}, bars=[])

    assert list(shared.iterdir()) == []


@pytest.mark.parametrize(
    ("outcome", "expected_exit"),
    [("empty", 0), ("complete", 0), ("partial", 1), (ReplayExportError("session_mismatch"), 2),
     (ConnectionError("MT5 session is not ready"), 2)],
)
def test_main_exit_codes(monkeypatch, capsys, tmp_path, outcome, expected_exit):
    def fake_run_export(_args):
        if isinstance(outcome, Exception):
            raise outcome
        return tmp_path / "export", outcome

    monkeypatch.setattr(cli, "run_export", fake_run_export)
    argv = [
        "--profile", "demo", "--identity-file", str(tmp_path / "id.json"),
        "--symbol", "XAUUSD", "--start", "2024-01-02T12:00:00Z",
        "--end", "2024-01-02T12:05:00Z", "--timeframe", "M5",
        "--output-dir", str(tmp_path / "export"),
    ]

    assert cli.main(argv) == expected_exit
    captured = capsys.readouterr()
    if expected_exit == 2:
        assert json.loads(captured.err)["status"] == "failed"
    else:
        assert json.loads(captured.out)["status"] == outcome
