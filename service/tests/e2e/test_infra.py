"""
Layer A: Infrastructure Verification (6 tests)
=================================================
Verify the container, network, file-system, and process environment.
All tests are order-independent and stateless.
"""
import os
import subprocess
import socket
import pytest


def _module_process_pid(docker_exec, module):
    """Return the PID whose argv contains the exact ``-m <module>`` pair."""
    result = docker_exec("ps -eo pid=,args=")
    for line in result.stdout.splitlines():
        fields = line.strip().split()
        if not fields:
            continue
        argv = fields[1:]
        if any(argv[index:index + 2] == ["-m", module]
               for index in range(len(argv) - 1)):
            return fields[0]
    return ""


class TestInfrastructure:

    def test_container_python_version(self):
        """Python version must be 3.12+"""
        import sys
        assert sys.version_info >= (3, 12), f"Python {sys.version} is too old"

    def test_application_mount(self):
        """The repository must be mounted at the runtime's /app contract."""
        test_root = "/app/service/tests/e2e"
        assert os.path.isdir(test_root), f"Application mount missing: {test_root}"

    def test_required_folders(self, docker_exec):
        """Check that critical data/log/config folders exist"""
        folders = [
            "/app/service/data/ticks",
            "/app/service/data/history",
            "/app/service/logs",
            "/app/service/config",
        ]
        for f in folders:
            r = docker_exec(f"test -d {f} && echo 'OK' || echo 'MISSING'")
            assert r.stdout.strip() == "OK", f"Folder {f} is missing"

    def test_required_files(self, docker_exec):
        """Check that critical config files exist.

        ``accounts.json`` is optional private bootstrap input for
        ``sync_mt5cfg.sh``; the data service does not read it.
        """
        files = [
            "/app/service/config/settings.yaml",
        ]
        for f in files:
            r = docker_exec(f"test -f {f} && echo 'OK' || echo 'MISSING'")
            assert r.stdout.strip() == "OK", f"File {f} is missing"

    def test_process_tick_service(self, docker_exec):
        """The Realtime worker module must be among running processes."""
        assert _module_process_pid(docker_exec, "service.entrypoints.tick_worker"), \
            "service.entrypoints.tick_worker not found in process argv"

    def test_process_history_service(self, docker_exec):
        """The History worker module must be among running processes."""
        assert _module_process_pid(docker_exec, "service.entrypoints.history_worker"), \
            "service.entrypoints.history_worker not found in process argv"


class TestMT5Client:
    """Phase 6: MT5Client unit tests (3 tests)"""

    def test_mt5_client_init(self):
        """MT5Client initialises with no connection"""
        import sys
        sys.path.insert(0, '/app')
        from service.infrastructure.mt5.client import MT5Client
        c = MT5Client()
        assert c._mt5 is None, "_mt5 should be None on init"
        assert c._connector is None, "_connector should be None on init"
        assert c.mt5 is None, "mt5 property should be None on init"

    def test_mt5_client_ensure_connected(self):
        """ensure_connected returns True when connected to MT5 server"""
        import sys
        sys.path.insert(0, '/app')
        from service.infrastructure.mt5.client import MT5Client
        c = MT5Client()
        result = c.ensure_connected()
        assert result is True, f"ensure_connected should return True, got {result}"
        assert c._mt5 is not None, "_mt5 should be set after connection"

    def test_mt5_client_call(self):
        """call() correctly executes a lambda against the mt5 object"""
        import sys
        sys.path.insert(0, '/app')
        from service.infrastructure.mt5.client import MT5Client
        c = MT5Client()
        assert c.ensure_connected(), "Must be connected to test call()"
        # Call a simple read-only method
        info = c.call(lambda m: m.account_info())
        assert info is not None, "account_info() should return a result"
        assert hasattr(info, 'balance'), "account_info should have 'balance' attribute"
        assert isinstance(info.balance, (int, float)), "balance should be numeric"

    def test_mt5_client_resolver_init(self):
        """init_resolver should succeed after connection"""
        import sys
        sys.path.insert(0, '/app')
        from service.infrastructure.mt5.client import MT5Client
        c = MT5Client()
        assert c.ensure_connected(), "Must be connected"
        c.init_resolver(["XAUUSDm", "BTCUSDm"])
        assert c._resolver is not None, "Resolver should be initialized"
        assert c._resolver._initialized, "Resolver should be marked as initialized"

    def test_mt5_client_resolve_exact(self):
        """resolve() should return exact match when symbol exists in broker"""
        import sys
        sys.path.insert(0, '/app')
        from service.infrastructure.mt5.client import MT5Client
        c = MT5Client()
        assert c.ensure_connected(), "Must be connected"
        all_symbols = c._mt5.symbols_get()
        known = all_symbols[0].name
        c.init_resolver([known])
        resolved = c.resolve(known)
        assert resolved == known, f"Exact match failed: {resolved} != {known}"

    def test_mt5_client_resolve_fuzzy(self):
        """resolve() should fallback to fuzzy match when exact match fails"""
        import sys
        sys.path.insert(0, '/app')
        from service.infrastructure.mt5.client import MT5Client
        c = MT5Client()
        assert c.ensure_connected(), "Must be connected"
        # EURUSDm is a documented logical alias, unlike arbitrary catalog
        # entries with an invented suffix (for example an unsupported .simm).
        logical = "EURUSDm"
        c.init_resolver([logical])
        resolved = c.resolve(logical)
        assert resolved in {item.name for item in c._mt5.symbols_get()}
        assert c._resolver.logical_for(resolved) == logical
