"""Executable composition root for the single MT5 session owner."""

import atexit
import os
import signal

from service.config import load_settings
from service.infrastructure.mt5.client import MT5Client
from service.infrastructure.mt5.session_owner import SessionOwner
from service.infrastructure.mt5.evidence import EvidenceStore


def build_session_owner():
    settings = load_settings()
    symbols = tuple(dict.fromkeys(
        (*settings.tick_service.symbols,
         *(item.name for item in settings.history_service.symbols))
    ))
    client = MT5Client(symbol_aliases=settings.symbol_aliases, settings=settings)
    return SessionOwner(
        client=client,
        socket_path=os.getenv("MT5_OWNER_SOCKET", "/run/trade-data/mt5-owner.sock"),
        timeout_seconds=float(os.getenv("MT5_OWNER_TIMEOUT_SECONDS", "5")),
        configured_symbols=symbols,
        evidence_store=EvidenceStore(
            os.getenv("MT5_EVIDENCE_PATH", "/run/trade-data/mt5-evidence.json")
        ),
        config_revision=(
            settings.symbol_routing.config_revision
            if settings.symbol_routing is not None else None
        ),
        # None unless broker_time.timezone and broker_time.source are explicit.
        broker_timezone=settings.broker_time.documented_timezone,
    )


owner = build_session_owner()
atexit.register(owner.stop)


def _shutdown(signum, _frame):
    owner.stop()
    raise SystemExit(128 + signum)


def main():
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    owner.serve_forever()


if __name__ == "__main__":
    main()
