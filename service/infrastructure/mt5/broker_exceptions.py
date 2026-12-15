"""Operator-maintained broker exceptions (holidays, early closes), issue 191.

The MT5 weekly quote schedule (``quote_session_calendar``) knows the regular
week only. Holidays and early closes fall inside scheduled sessions, so the
schedule reports them ``open``. This module reads a small YAML file in the
repository that lists such *exceptions only*. Each entry cites a saved broker
notice, and a pull request approval is the sign-off (decisions D1-D3).

The file never describes the weekly schedule. The composer joins it with the
MT5 answer:

* an exception can turn an MT5 ``open`` gap into ``closed`` only when the
  missing bars lie fully inside the union of weekly breaks and exceptions;
* an exception never changes an MT5 ``unknown`` or ``closed`` answer;
* outside ``coverage`` an exception never applies;
* any defect in the file (schema, sha256, overlap, missing evidence, missing
  notice copy, coverage further than 60 days ahead) makes the whole source
  invalid, and every answer that depends on it becomes ``unknown``.

Times are explicit UTC instants. There are no recurring rules and no local
times, so no timezone or holiday is ever inferred.

The file can also hold ``derived_revisions`` entries (issue 194): an
operator-attested schedule for a past period, the observed base revision moved
by ``shift_seconds``, with a bar-shape proof per series. A malformed entry
invalidates the whole file. A well-formed entry is used only when all of these
hold, otherwise its gaps stay ``unknown``:

* the running tzdata version equals the entry's ``tzdata.version``;
* ``valid_from`` and ``valid_until`` are consecutive transitions of the
  ``tzdata.zone`` and ``shift_seconds`` equals the offset change at
  ``valid_until`` (so the shift is not a guess, it is the zone's DST step);
* the gap's series has a proof (D1 uses the H1 proof), the gap lies inside
  its proven range and outside its failed weeks;
* the MT5 schedule in use has the entry's ``base_revision``.

Derived entries describe the past, so ``coverage`` does not limit them. An
expired or invalid file disables them too.
"""
from __future__ import annotations

import hashlib
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .derived_schedule import DerivedWindow, derived_proof_id
from .retro_schedule import PROOF_TIMEFRAME, latest_transition, tzdata_version

SOURCE = "broker:exceptions"
SCHEMA_VERSION = 1
MAX_COVERAGE_AHEAD = timedelta(days=60)
EXCEPTION_KINDS = frozenset({"closure", "early_close", "late_open"})
DEFAULT_RELATIVE_PATH = "calendar/broker-exceptions.yaml"
# Saved notice copies must live here, next to the exceptions file.
NOTICES_DIR = "notices"

_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UTC_INSTANT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

_TOP_KEYS = {"schema", "server", "timezone", "coverage", "exceptions", "derived_revisions"}
_TOP_REQUIRED = {"schema", "server", "timezone", "coverage", "exceptions"}
_ENTRY_KEYS = {"id", "symbols", "kind", "closed_from", "closed_until", "evidence",
               "approved_by", "approved_at", "note"}
_ENTRY_REQUIRED = _ENTRY_KEYS - {"note"}
_NOTICE_KEYS = {"type", "ref", "captured_at", "copy", "copy_sha256"}
_DERIVED_KEYS = {"id", "symbols", "kind", "base_revision", "shift_seconds", "valid_from",
                 "valid_until", "tzdata", "evidence", "approved_by", "approved_at", "note"}
_DERIVED_REQUIRED = _DERIVED_KEYS - {"note"}
_PROOF_KEYS = {"type", "series", "proof_id", "bars_digest", "proven_from", "proven_until",
               "failed_weeks", "ref"}
_PROOF_REQUIRED = _PROOF_KEYS - {"ref"}
_PROOF_TIMEFRAMES = frozenset({"M5", "M15", "H1"})
_BARS_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_SHIFT_SECONDS = 12 * 3600
NO_DERIVED = "no derived revision covers the gap"
_WEEK = timedelta(days=7)


class BrokerExceptionsError(ValueError):
    """The exceptions file is unusable; the source is invalid as a whole."""


class _StringLoader(yaml.SafeLoader):
    """Safe loader that keeps dates and timestamps as plain strings.

    Implicit YAML timestamps would arrive as naive or local ``datetime``
    objects. Keeping strings lets validation demand the exact UTC spelling.
    """


_StringLoader.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


@dataclass(frozen=True)
class BrokerException:
    id: str
    symbols: frozenset
    kind: str
    closed_from: datetime
    closed_until: datetime


@dataclass(frozen=True)
class ExceptionAnswer:
    """What the exceptions file says about one UTC range of one symbol.

    ``status`` is ``covered`` (the file speaks for the whole range; the
    listed ``exceptions`` overlap it), ``out_of_coverage`` (the file makes no
    claim) or ``invalid`` (the source failed; callers must answer unknown).
    """

    status: Literal["covered", "out_of_coverage", "invalid"]
    revision: str
    exceptions: tuple = ()
    detail: str = ""


def _fail(message: str):
    raise BrokerExceptionsError(message)


def _keys(mapping, allowed, required, where):
    if not isinstance(mapping, dict):
        _fail(f"{where} must be a mapping")
    unknown = set(mapping) - allowed
    if unknown:
        _fail(f"{where} has unknown keys: {sorted(unknown)}")
    missing = required - set(mapping)
    if missing:
        _fail(f"{where} misses keys: {sorted(missing)}")


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        _fail(f"{where} must be a non-empty string")
    return value.strip()


def _date(value, where) -> date:
    if not isinstance(value, str) or not _DATE.match(value):
        _fail(f"{where} must be a YYYY-MM-DD string")
    try:
        return date.fromisoformat(value)
    except ValueError:
        _fail(f"{where} is not a valid date")


def _instant(value, where) -> datetime:
    if not isinstance(value, str) or not _UTC_INSTANT.match(value):
        _fail(f"{where} must be a UTC instant like 2026-12-24T19:00:00Z")
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=timezone.utc)
    except ValueError:
        _fail(f"{where} is not a valid instant")


def _symbols(value, where) -> frozenset:
    if not isinstance(value, list) or not value:
        _fail(f"{where} must be a non-empty list")
    names = [_text(item, f"{where} item") for item in value]
    if len(set(names)) != len(names):
        _fail(f"{where} lists a symbol twice")
    return frozenset(names)


def _approval(entry, where):
    _text(entry["approved_by"], f"{where}.approved_by")
    _date(entry["approved_at"], f"{where}.approved_at")


def _notice(item, where, base_dir: Path):
    _keys(item, _NOTICE_KEYS, _NOTICE_KEYS, where)
    if not isinstance(item["type"], str) or item["type"] != "broker_notice":
        _fail(f"{where}.type must be broker_notice")
    _text(item["ref"], f"{where}.ref")
    _date(item["captured_at"], f"{where}.captured_at")
    relative = _text(item["copy"], f"{where}.copy")
    expected = item["copy_sha256"]
    if not isinstance(expected, str) or not _SHA256.match(expected):
        _fail(f"{where}.copy_sha256 must be 64 lowercase hex characters")
    # Only files under notices/ count as saved notices; the exceptions file
    # itself or another sibling must never stand in for a notice.
    root = (base_dir / NOTICES_DIR).resolve()
    copy = (base_dir / relative).resolve()
    if Path(relative).is_absolute() or root not in copy.parents or not copy.is_file():
        _fail(f"{where}.copy must be a file inside {NOTICES_DIR}/")
    try:
        digest = hashlib.sha256(copy.read_bytes()).hexdigest()
    except OSError:
        _fail(f"{where}.copy is not readable")
    if digest != expected:
        _fail(f"{where}.copy does not match copy_sha256")


def _exception(entry, where, base_dir: Path) -> BrokerException:
    _keys(entry, _ENTRY_KEYS, _ENTRY_REQUIRED, where)
    entry_id = entry["id"]
    if not isinstance(entry_id, str) or not _ID.match(entry_id):
        _fail(f"{where}.id must match {_ID.pattern}")
    if not isinstance(entry["kind"], str) or entry["kind"] not in EXCEPTION_KINDS:
        _fail(f"{where}.kind must be one of {sorted(EXCEPTION_KINDS)}")
    closed_from = _instant(entry["closed_from"], f"{where}.closed_from")
    closed_until = _instant(entry["closed_until"], f"{where}.closed_until")
    if closed_until <= closed_from:
        _fail(f"{where} interval is empty or reversed")
    evidence = entry["evidence"]
    if not isinstance(evidence, list) or not evidence:
        _fail(f"{where}.evidence must cite at least one broker notice")
    for index, item in enumerate(evidence):
        _notice(item, f"{where}.evidence[{index}]", base_dir)
    _approval(entry, where)
    if "note" in entry:
        _text(entry["note"], f"{where}.note")
    return BrokerException(
        id=entry_id, symbols=_symbols(entry["symbols"], f"{where}.symbols"),
        kind=entry["kind"], closed_from=closed_from, closed_until=closed_until,
    )


@dataclass(frozen=True)
class SeriesProof:
    timeframe: str
    proven_from: datetime
    proven_until: datetime
    failed_weeks: tuple  # ((from, until), ...)


@dataclass(frozen=True)
class DerivedRevision:
    id: str
    symbol: str
    base_revision: str
    shift_seconds: int
    valid_from: datetime
    valid_until: datetime
    tz_zone: str
    tz_version: str
    proofs: tuple  # SeriesProof, one per timeframe


def _derived(entry, where) -> DerivedRevision:
    """Validate an issue 194 derived-revision entry."""
    _keys(entry, _DERIVED_KEYS, _DERIVED_REQUIRED, where)
    if not isinstance(entry["id"], str) or not _ID.match(entry["id"]):
        _fail(f"{where}.id must match {_ID.pattern}")
    if not isinstance(entry["kind"], str) or entry["kind"] != "derived_revision":
        _fail(f"{where}.kind must be derived_revision")
    symbols = _symbols(entry["symbols"], f"{where}.symbols")
    if len(symbols) != 1:
        # The base revision is the schedule of one broker symbol.
        _fail(f"{where}.symbols must list exactly one symbol")
    (symbol,) = symbols
    base_revision = _text(entry["base_revision"], f"{where}.base_revision")
    shift = entry["shift_seconds"]
    if (isinstance(shift, bool) or not isinstance(shift, int) or shift == 0
            or abs(shift) > MAX_SHIFT_SECONDS):
        _fail(f"{where}.shift_seconds must be a non-zero integer within 12 h")
    valid_from = _instant(entry["valid_from"], f"{where}.valid_from")
    valid_until = _instant(entry["valid_until"], f"{where}.valid_until")
    if valid_until <= valid_from:
        _fail(f"{where} validity is empty or reversed")
    tzdata = entry["tzdata"]
    _keys(tzdata, {"zone", "version"}, {"zone", "version"}, f"{where}.tzdata")
    zone = _text(tzdata["zone"], f"{where}.tzdata.zone")
    version = _text(tzdata["version"], f"{where}.tzdata.version")
    evidence = entry["evidence"]
    if not isinstance(evidence, list) or not evidence:
        _fail(f"{where}.evidence must attach the bar-shape proof")
    proofs = {}
    for index, item in enumerate(evidence):
        item_where = f"{where}.evidence[{index}]"
        _keys(item, _PROOF_KEYS, _PROOF_REQUIRED, item_where)
        if item["type"] != "bar_shape_proof":
            _fail(f"{item_where}.type must be bar_shape_proof")
        series = _text(item["series"], f"{item_where}.series")
        series_symbol, _, timeframe = series.partition("|")
        if series_symbol != symbol or timeframe not in _PROOF_TIMEFRAMES:
            _fail(f"{item_where}.series must be {symbol}|<M5, M15 or H1>")
        if timeframe in proofs:
            _fail(f"{item_where}.series is listed twice")
        digest = item["bars_digest"]
        if not isinstance(digest, str) or not _BARS_DIGEST.match(digest):
            _fail(f"{item_where}.bars_digest must be sha256:<64 hex>")
        proven_from = _instant(item["proven_from"], f"{item_where}.proven_from")
        proven_until = _instant(item["proven_until"], f"{item_where}.proven_until")
        if not valid_from <= proven_from < proven_until <= valid_until:
            _fail(f"{item_where} proven range must lie inside the validity")
        failed = item["failed_weeks"]
        if not isinstance(failed, list):
            _fail(f"{item_where}.failed_weeks must be a list (may be empty)")
        weeks = []
        for week_index, raw in enumerate(failed):
            week = _instant(raw, f"{item_where}.failed_weeks[{week_index}]")
            offset = week - proven_from
            if not proven_from <= week < proven_until or offset % _WEEK:
                _fail(f"{item_where}.failed_weeks[{week_index}] is not a proof week start")
            weeks.append((week, min(week + _WEEK, proven_until)))
        if len(set(weeks)) != len(weeks):
            _fail(f"{item_where}.failed_weeks lists a week twice")
        expected = derived_proof_id(
            series=series, base_revision=base_revision, shift_seconds=shift,
            proven_from=item["proven_from"], proven_until=item["proven_until"],
            failed_weeks=failed, bars_digest=digest)
        if item["proof_id"] != expected:
            _fail(f"{item_where}.proof_id does not match the proof fields")
        if "ref" in item:
            _text(item["ref"], f"{item_where}.ref")
        proofs[timeframe] = SeriesProof(timeframe, proven_from, proven_until, tuple(sorted(weeks)))
    _approval(entry, where)
    if "note" in entry:
        _text(entry["note"], f"{where}.note")
    return DerivedRevision(
        id=entry["id"], symbol=symbol, base_revision=base_revision, shift_seconds=shift,
        valid_from=valid_from, valid_until=valid_until, tz_zone=zone, tz_version=version,
        proofs=tuple(proofs[key] for key in sorted(proofs)),
    )


def derived_inactive_reason(entry: DerivedRevision, running_version: str | None) -> str:
    """Empty when the entry agrees with the running tzdata; else the reason.

    The shift must be exactly the zone's offset step at ``valid_until`` and
    the validity must be one whole DST period of the zone. Nothing is guessed:
    an unknown or different tzdata version disables the entry.
    """
    if not running_version:
        return "tzdata version unknown"
    if running_version != entry.tz_version:
        return f"tzdata {running_version} is not the attested {entry.tz_version}"
    try:
        zone = ZoneInfo(entry.tz_zone)
        if latest_transition(entry.valid_until, entry.tz_zone) != entry.valid_until:
            return "valid_until is not a tzdata transition"
        if latest_transition(entry.valid_until - timedelta(seconds=1), entry.tz_zone) != entry.valid_from:
            return "valid_from is not the previous tzdata transition"
        inside = entry.valid_from.astimezone(zone).utcoffset()
        after = entry.valid_until.astimezone(zone).utcoffset()
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return f"tzdata zone {entry.tz_zone} is not available"
    if int((after - inside).total_seconds()) != entry.shift_seconds:
        return "shift_seconds is not the tzdata offset step at valid_until"
    return ""


@dataclass(frozen=True)
class _Parsed:
    server: str
    coverage_from: datetime
    coverage_until: datetime  # exclusive: the day after ``coverage.until``
    exceptions: tuple
    derived: tuple = ()


def parse_exceptions(content: bytes, base_dir: Path) -> _Parsed:
    """Parse and validate the file content. Raise on any defect.

    Every defect raises :class:`BrokerExceptionsError`, so callers fail
    closed. A type error from an unexpected YAML shape is converted too.
    """
    try:
        return _parse(content, base_dir)
    except BrokerExceptionsError:
        raise
    except (TypeError, ValueError, AttributeError, KeyError) as exc:
        raise BrokerExceptionsError(f"file has an invalid shape: {exc}") from exc


def _parse(content: bytes, base_dir: Path) -> _Parsed:
    try:
        raw = yaml.load(content.decode("utf-8"), Loader=_StringLoader)  # noqa: S506 - safe subclass
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise BrokerExceptionsError(f"file is not valid YAML: {exc}") from exc
    _keys(raw, _TOP_KEYS, _TOP_REQUIRED, "file")
    if isinstance(raw["schema"], bool) or raw["schema"] != SCHEMA_VERSION:
        _fail(f"schema must be {SCHEMA_VERSION}")
    server = _text(raw["server"], "server")
    if raw["timezone"] != "UTC":
        _fail("timezone must be UTC")
    coverage = raw["coverage"]
    _keys(coverage, {"from", "until"}, {"from", "until"}, "coverage")
    first = _date(coverage["from"], "coverage.from")
    last = _date(coverage["until"], "coverage.until")
    if last < first:
        _fail("coverage.until is before coverage.from")
    coverage_from = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
    coverage_until = datetime(last.year, last.month, last.day, tzinfo=timezone.utc) + timedelta(days=1)
    entries = raw["exceptions"]
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        _fail("exceptions must be a list")
    parsed = [_exception(entry, f"exceptions[{i}]", base_dir) for i, entry in enumerate(entries)]
    ids = [item.id for item in parsed]
    if len(set(ids)) != len(ids):
        _fail("exception ids must be unique")
    for item in parsed:
        if item.closed_from < coverage_from or item.closed_until > coverage_until:
            _fail(f"exception {item.id} lies outside coverage")
    by_symbol: dict[str, list[BrokerException]] = {}
    for item in parsed:
        for symbol in item.symbols:
            by_symbol.setdefault(symbol, []).append(item)
    for symbol, items in by_symbol.items():
        items.sort(key=lambda value: value.closed_from)
        for before, after in zip(items, items[1:]):
            if after.closed_from < before.closed_until:
                _fail(f"exceptions {before.id} and {after.id} overlap for {symbol}")
    raw_derived = raw.get("derived_revisions")
    derived: list[DerivedRevision] = []
    if raw_derived is not None:
        if not isinstance(raw_derived, list):
            _fail("derived_revisions must be a list")
        derived = [_derived(entry, f"derived_revisions[{index}]")
                   for index, entry in enumerate(raw_derived)]
        derived_ids = [entry.id for entry in derived]
        if len(set(derived_ids) | set(ids)) != len(derived_ids) + len(ids):
            _fail("entry ids must be unique across the file")
        by_derived_symbol: dict[str, list[DerivedRevision]] = {}
        for entry in derived:
            by_derived_symbol.setdefault(entry.symbol, []).append(entry)
        for symbol, items in by_derived_symbol.items():
            items.sort(key=lambda value: value.valid_from)
            for before, after in zip(items, items[1:]):
                if after.valid_from < before.valid_until:
                    _fail(f"derived revisions {before.id} and {after.id} overlap for {symbol}")
    return _Parsed(server=server, coverage_from=coverage_from,
                   coverage_until=coverage_until, exceptions=tuple(parsed),
                   derived=tuple(derived))


class BrokerExceptionCalendar:
    """Exceptions-only broker calendar read from an operator-maintained file.

    ``expected_sha256`` comes from typed settings. The file content must hash
    to it exactly; this binds the deployed file to the reviewed one. The
    revision is ``exc:<sha256[:12]>``.
    """

    def __init__(self, path, expected_sha256: str, *,
                 clock: Callable[[], datetime] | None = None,
                 tz_version: Callable[[], str | None] = tzdata_version):
        self.path = Path(path)
        self.expected_sha256 = expected_sha256 if isinstance(expected_sha256, str) else ""
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.tz_version = tz_version
        self._derived_reasons: dict[str, str] = {}
        self._lock = threading.Lock()
        self._loaded = False
        self._parsed: _Parsed | None = None
        self._error = ""
        self._sha = ""

    def _load(self):
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            try:
                if not _SHA256.match(self.expected_sha256):
                    _fail("settings sha256 is missing or malformed")
                try:
                    content = self.path.read_bytes()
                except OSError as exc:
                    raise BrokerExceptionsError(f"file is not readable: {exc}") from exc
                sha = hashlib.sha256(content).hexdigest()
                if sha != self.expected_sha256:
                    _fail("file sha256 does not match settings")
                self._parsed = parse_exceptions(content, self.path.parent)
                self._sha = sha
                try:
                    running = self.tz_version()
                except Exception:  # an unreadable tzdata disables derived entries only
                    running = None
                self._derived_reasons = {
                    entry.id: derived_inactive_reason(entry, running)
                    for entry in self._parsed.derived
                }
            except BrokerExceptionsError as exc:
                self._parsed, self._error = None, str(exc)

    @property
    def revision(self) -> str:
        self._load()
        return f"exc:{self._sha[:12]}" if self._parsed is not None else "unknown"

    @property
    def error(self) -> str:
        self._load()
        return self._error

    @property
    def server(self) -> str | None:
        self._load()
        return self._parsed.server if self._parsed is not None else None

    def _checked(self) -> tuple[_Parsed | None, str]:
        self._load()
        parsed = self._parsed
        if parsed is None:
            return None, self._error or "invalid"
        now = self.clock()
        if parsed.coverage_until - timedelta(days=1) > now + MAX_COVERAGE_AHEAD:
            return None, "coverage.until is more than 60 days ahead"
        return parsed, ""

    def answer(self, symbol: str, start: datetime, end: datetime) -> ExceptionAnswer:
        """Exceptions of ``symbol`` that overlap the UTC range ``[start, end)``."""
        parsed, error = self._checked()
        if parsed is None:
            return ExceptionAnswer("invalid", "unknown", detail=error)
        if not (parsed.coverage_from <= start and end <= parsed.coverage_until):
            return ExceptionAnswer("out_of_coverage", "exc:out-of-coverage")
        touching = tuple(item for item in parsed.exceptions
                         if symbol in item.symbols
                         and item.closed_from < end and start < item.closed_until)
        return ExceptionAnswer("covered", self.revision, touching)

    def at(self, symbol: str, instant: datetime) -> ExceptionAnswer:
        """Exceptions of ``symbol`` in force at ``instant``."""
        return self.answer(symbol, instant, instant + timedelta(seconds=1))

    def derived_window(self, symbol: str, timeframe: str, start: datetime,
                       end: datetime) -> tuple[DerivedWindow | None, str]:
        """The derived schedule that may classify this gap, or ``(None, reason)``.

        The window is a candidate only. The classifier still checks the base
        revision and, for a gap that crosses ``valid_until``, that the base
        revision is proven from there on.
        """
        parsed, error = self._checked()
        if parsed is None:
            return None, f"broker exceptions invalid: {error}"
        proof_timeframe = PROOF_TIMEFRAME.get(str(timeframe).upper())
        for entry in parsed.derived:
            if entry.symbol != symbol or not entry.valid_from <= start < entry.valid_until:
                continue
            reason = self._derived_reasons.get(entry.id, "not checked")
            if reason:
                return None, f"derived revision {entry.id} inactive: {reason}"
            proof = next((p for p in entry.proofs if p.timeframe == proof_timeframe), None)
            if proof is None:
                return None, f"derived revision {entry.id} has no {proof_timeframe} proof"
            return DerivedWindow(
                id=entry.id, base_revision=entry.base_revision, shift_seconds=entry.shift_seconds,
                cut=entry.valid_until, proven_from=proof.proven_from,
                proven_until=proof.proven_until, excluded=proof.failed_weeks,
            ), ""
        return None, NO_DERIVED


def file_sha256(path) -> str:
    """Helper for operators: the sha256 to put in settings."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


__all__ = [
    "DerivedRevision",
    "BrokerException",
    "BrokerExceptionCalendar",
    "BrokerExceptionsError",
    "ExceptionAnswer",
    "file_sha256",
    "parse_exceptions",
]


def _main() -> int:
    """Check the configured file: ``python3 -m service.infrastructure.mt5.broker_exceptions``."""
    from service.config import load_settings
    from service.infrastructure.mt5 import broker_exceptions as module
    from service.infrastructure.mt5.calendar import calendar_from_mapping

    raw = load_settings().history_service.calendar
    calendar = calendar_from_mapping(raw)
    # Run as ``-m`` this file is ``__main__``; compare with the package class.
    if not isinstance(calendar, module.BrokerExceptionCalendar):
        print(f"calendar kind is not broker_exceptions: {type(calendar).__name__}")
        return 1
    actual = file_sha256(calendar.path) if calendar.path.exists() else "missing"
    print(f"path:     {calendar.path}")
    print(f"sha256:   {actual}")
    print(f"settings: {calendar.expected_sha256 or 'missing'}")
    parsed, error = calendar._checked()
    if parsed is None:
        print(f"INVALID:  {error}")
        return 1
    print(f"revision: {calendar.revision}")
    print(f"server:   {parsed.server}")
    print(f"coverage: {parsed.coverage_from:%Y-%m-%d} .. "
          f"{parsed.coverage_until - timedelta(days=1):%Y-%m-%d}")
    for item in parsed.exceptions:
        print(f"- {item.id}: {sorted(item.symbols)} {item.kind} "
              f"{item.closed_from:%Y-%m-%dT%H:%M:%SZ} -> {item.closed_until:%Y-%m-%dT%H:%M:%SZ}")
    for entry in parsed.derived:
        state = calendar._derived_reasons.get(entry.id) or "active"
        print(f"- derived {entry.id}: {entry.symbol} shift {entry.shift_seconds}s "
              f"{entry.valid_from:%Y-%m-%dT%H:%M:%SZ} -> {entry.valid_until:%Y-%m-%dT%H:%M:%SZ} "
              f"[{', '.join(p.timeframe for p in entry.proofs)}] {state}")
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
