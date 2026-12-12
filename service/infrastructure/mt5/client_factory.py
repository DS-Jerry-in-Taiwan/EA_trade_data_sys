"""Composition helper for the process-local MT5 owner migration."""

from __future__ import annotations

import os

from .owner_client import OwnerClient


def build_mt5_client(*, settings, symbol_aliases=None):
    """Build the configured read client without silently changing test fakes.

    Runtime deployments opt into the single owner with ``MT5_OWNER_SOCKET``.
    Tests and legacy callers keep the in-process adapter when the variable is
    absent.
    """
    owner_socket = os.environ.get("MT5_OWNER_SOCKET", "").strip()
    if owner_socket:
        return OwnerClient(
            owner_socket,
            settings=settings,
            timeout_seconds=float(os.environ.get("MT5_OWNER_TIMEOUT_SECONDS", "5")),
        )
    from .client import MT5Client
    return MT5Client(symbol_aliases=symbol_aliases or {}, settings=settings)


__all__ = ["build_mt5_client"]
