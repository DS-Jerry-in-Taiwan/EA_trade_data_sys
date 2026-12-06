"""Private, read-only command line exporter for replay evidence.

The operator identity file is intentionally separate from service settings and
contains expected session fingerprints.  Neither those fingerprints nor MT5
account details are written to the export or printed to the console.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any

from service.config import load_settings
from service.replay_export import CSV_FIELDS, ReplayExportError, build_bundle


_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _timestamp(value: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("expected an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset")
    return parsed.astimezone(dt.timezone.utc)


def _private_expected_fingerprint(path: Path, profile: str) -> str:
    if not _PROFILE.fullmatch(profile):
        raise ValueError("invalid profile alias")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("identity file must be a regular file owned by this user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("identity file must not be accessible by group or others")
    data = json.loads(path.read_text(encoding="utf-8"))
    profiles = data.get("profiles") if isinstance(data, dict) else None
    fingerprint = profiles.get(profile) if isinstance(profiles, dict) else None
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise ValueError("profile alias is not configured")
    return fingerprint.strip()


def _write_bundle_atomically(bundle: dict[str, Any], output_root: Path) -> Path:
    """Write into a private staging directory then atomically publish it.

    Each run has a private staging directory. Linux's
    renameat2(RENAME_NOREPLACE) enforces no-clobber at publication time.
    """
    output_root = output_root.absolute()
    if output_root.exists():
        raise FileExistsError("output destination already exists")
    parent = output_root.parent
    parent_info = parent.stat()
    if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.getuid()
            or stat.S_IMODE(parent_info.st_mode) & 0o077):
        raise ValueError("output parent must be an owner-only directory owned by this user")
    staging = Path(tempfile.mkdtemp(prefix=".replay-staging-", dir=parent))
    os.chmod(staging, 0o700)
    try:
        files = bundle.get("files") if isinstance(bundle, dict) else None
        if not isinstance(files, dict) or set(files) != {
            "manifest.json", "deals.csv", "orders.csv", "bars.csv"
        }:
            raise ValueError("bundle file set is invalid")
        for name, content in files.items():
            if not isinstance(name, str) or Path(name).name != name or not _SAFE_COMPONENT.fullmatch(name):
                raise ValueError("bundle contains an invalid filename")
            payload = content.encode("utf-8") if isinstance(content, str) else content
            if not isinstance(payload, bytes):
                raise ValueError("bundle contains invalid file content")
            target = staging / name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())

        _rename_noreplace(staging, output_root)
        return output_root
    except Exception:
        # The staging path is private and never published on a failed write.
        import shutil

        shutil.rmtree(staging, ignore_errors=True)
        raise


def _bundle_files(bundle: dict[str, Any], expected_fingerprint: str) -> dict[str, bytes | str]:
    """Serialize the stable replay payload into its four contracted files."""
    if not isinstance(bundle, dict):
        raise ValueError("bundle is invalid")
    manifest = bundle.get("manifest.json")
    if not isinstance(manifest, dict):
        raise ValueError("bundle manifest is invalid")
    import csv
    import io

    def check_redacted(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key).lower() in {
                    "fingerprint", "session_fingerprint", "login", "login_hash",
                    "account_id", "account_number",
                }:
                    raise ValueError("bundle contains a prohibited identity field")
                check_redacted(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                check_redacted(item)
        elif isinstance(value, str) and (value == expected_fingerprint or expected_fingerprint in value):
            raise ValueError("bundle contains private session identity material")

    check_redacted(manifest)

    serialized: dict[str, bytes | str] = {
        "manifest.json": json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    }
    for name in ("deals", "orders", "bars"):
        rows = bundle.get(f"{name}.csv")
        if not isinstance(rows, list):
            raise ValueError(f"bundle {name} rows are invalid")
        output = io.StringIO(newline="")
        fields = CSV_FIELDS[f"{name}.csv"]
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="raise", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"bundle {name} row is invalid")
            check_redacted(row)
            writer.writerow(row)
        serialized[f"{name}.csv"] = output.getvalue()
    return serialized


def _rename_noreplace(source: Path, target: Path) -> None:
    """Atomically rename a directory without replacing an existing target."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError("atomic no-replace directory publish is unavailable")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    at_fdcwd = -100
    result = renameat2(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), 1)
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def run_export(args, *, client_factory=None, settings_loader=load_settings,
               bundle_builder=build_bundle, publisher=_write_bundle_atomically) -> tuple[Path, str]:
    """Run one export. Dependencies are injectable for offline acceptance."""
    settings = settings_loader(args.config)
    if settings.connection.mode != "terminal":
        raise ValueError("replay export requires terminal connection mode")
    expected = _private_expected_fingerprint(args.identity_file, args.profile)
    if client_factory is None:
        from service.infrastructure.mt5.client import MT5Client
        client_factory = MT5Client
    client = client_factory(symbol_aliases=settings.symbol_aliases, settings=settings)
    if not client.ensure_connected():
        raise ConnectionError("MT5 session is not ready")
    status = client.session_status()
    identity = status.get("fingerprint") if isinstance(status, dict) else None
    observed = identity.get("id") if isinstance(identity, dict) else identity
    if status.get("state") != "ready" or not status.get("ready") or not isinstance(observed, str):
        raise ConnectionError("MT5 session identity is unavailable")
    # The actual fingerprint remains in process memory and is never serialized.
    if observed != expected:
        raise ConnectionError("MT5 session does not match the selected profile")
    bundle = bundle_builder(
        client,
        expected_fingerprint=expected,
        symbol=args.symbol,
        start=args.start,
        end=args.end,
        timeframe=args.timeframe,
        broker_time=settings.broker_time,
    )
    if not client.ensure_connected():
        raise ReplayExportError("session_changed_during_export")
    latest = client.session_status()
    latest_identity = latest.get("fingerprint") if isinstance(latest, dict) else None
    latest_observed = latest_identity.get("id") if isinstance(latest_identity, dict) else latest_identity
    if (latest.get("state") != "ready" or not latest.get("ready")
            or latest_observed != expected
            or latest.get("generation") != status.get("generation")):
        raise ConnectionError("MT5 session changed during export")
    diagnostics = bundle.get("diagnostics") if isinstance(bundle, dict) else None
    state = diagnostics.get("status") if isinstance(diagnostics, dict) else None
    if state not in {"complete", "partial", "failed", "empty"}:
        raise ValueError("bundle diagnostics status is invalid")
    # Validate and serialize before attempting publication so malformed core
    # output can never leave a visible directory behind.
    files = _bundle_files(bundle, expected)
    publication_bundle = {"files": files}
    return publisher(publication_bundle, args.output_dir), state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export a private read-only MT5 replay bundle")
    parser.add_argument("--profile", required=True, help="operator identity alias")
    parser.add_argument("--identity-file", required=True, type=Path,
                        help="owner-only JSON file with {\"profiles\": {alias: expected_fingerprint}}")
    parser.add_argument("--symbol", required=True, help="exact native MT5 symbol")
    parser.add_argument("--start", required=True, type=_timestamp, help="ISO-8601 start with UTC offset")
    parser.add_argument("--end", required=True, type=_timestamp, help="ISO-8601 end with UTC offset")
    parser.add_argument("--timeframe", required=True, help="configured MT5 timeframe, for example M5")
    parser.add_argument("--output-dir", required=True, type=Path, help="new private destination directory for this export")
    parser.add_argument("--config", type=Path, help="settings YAML path (defaults to service configuration)")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.end <= args.start:
        parser.error("--end must be later than --start")
    try:
        destination, state = run_export(args)
    except ReplayExportError as exc:
        print(json.dumps({"status": "failed", "reason": exc.code}), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({"status": "failed", "reason": type(exc).__name__}), file=sys.stderr)
        return 2
    print(json.dumps({"status": state, "output": str(destination)}, separators=(",", ":")))
    return 0 if state in {"complete", "empty"} else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
