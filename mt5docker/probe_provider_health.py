#!/usr/bin/env python3
"""GET-only Data/Execution provider-selection health comparison."""

import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request


COMPARE = ("provider", "config_revision", "mapping_digest", "catalog_digest",
           "session_fingerprint")
LOCAL = ("generation", "epoch")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def selected_health(body, expected_provider, expected_revision, identity):
    if not isinstance(body, dict):
        return None
    if identity == "execution":
        if type(body.get("schema_version")) is not int or body.get("schema_version") != 1:
            return None
        data = body.get("data")
        if not isinstance(data, dict):
            return None
    elif identity == "data":
        if "schema_version" in body or "data" in body:
            return None
        data = body
    else:
        return None
    if not isinstance(data, dict):
        return None
    evidence = (data.get("symbol_provider") or {}).get("evidence")
    provider = data.get("symbol_provider")
    if not isinstance(provider, dict) or provider.get("mode") != "selected":
        return None
    if provider.get("ready") is not True or provider.get("peer_match") is not True or provider.get("stable") is not True:
        return None
    if not isinstance(evidence, dict):
        return None
    session = data.get("account_session")
    fingerprint = session.get("fingerprint") if isinstance(session, dict) else None
    if isinstance(fingerprint, dict):
        fingerprint = fingerprint.get("id")
    if (data.get("ready") is not True or data.get("status") != "healthy"
            or fingerprint != evidence.get("session_fingerprint")
            or session.get("generation") != evidence.get("generation")
            or (session.get("epoch") is not None and session.get("epoch") != evidence.get("epoch"))):
        return None
    if (evidence.get("provider") != expected_provider
            or evidence.get("config_revision") != expected_revision
            or any(not isinstance(evidence.get(key), str) or not evidence[key]
                   for key in (*COMPARE, "epoch"))
            or type(evidence.get("generation")) is not int
            or evidence["generation"] < 1):
        return None
    return evidence


def run(fetch, expected_provider, expected_revision):
    observations = {"data": [], "execution": []}
    checks = []
    # First pair seeds each process's publication so the second service can
    # confirm the first. The next four interleaved GETs provide two ready,
    # stable observations from each process.
    for index, identity in enumerate(("data", "execution", "data", "execution", "data", "execution")):
        status, body = fetch(identity)
        evidence = selected_health(body, expected_provider, expected_revision, identity) if status == 200 else None
        checks.append({"service": identity, "observation": index + 1,
                       "http_status": status, "contract_ok": evidence is not None})
        if index >= 2:
            observations[identity].append(evidence)
    stable = True
    for identity in observations:
        first, second = observations[identity]
        stable = stable and first is not None and second is not None and all(
            first.get(key) == second.get(key) for key in (*COMPARE, *LOCAL)
        )
    data, execution = observations["data"][1], observations["execution"][1]
    same_selection = (data is not None and execution is not None
                      and all(data.get(key) == execution.get(key) for key in COMPARE))
    passed = all(check["contract_ok"] for check in checks[2:]) and stable and same_selection
    return {"checks": checks, "process_local_evidence_stable": bool(stable),
            "provider_scope_matches": bool(same_selection),
            "read_only_contract_pass": bool(passed), "mutation_attempted": False}


def _read_key(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="ascii") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("invalid key file")
        value = stream.read(4097).strip()
        if not value or len(value) > 4096 or any(ord(char) < 33 or ord(char) > 126 for char in value):
            raise ValueError("invalid key file")
        return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-url", required=True, help="Data API origin ending in /api/v1")
    parser.add_argument("--execution-url", required=True, help="Execution API origin ending in /api/v1")
    parser.add_argument("--key-file", required=True, help="Private Execution API key file")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--config-revision", required=True)
    args = parser.parse_args()
    try:
        urls = {"data": args.data_url, "execution": args.execution_url}
        for value in urls.values():
            parsed = urllib.parse.urlsplit(value)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                    or parsed.password or parsed.query or parsed.fragment
                    or parsed.path.rstrip("/") != "/api/v1"):
                raise ValueError("invalid service URL")
        key = _read_key(args.key_file)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        def fetch(identity):
            headers = {"Accept": "application/json"}
            if identity == "execution":
                headers["X-API-Key"] = key
            request = urllib.request.Request(urls[identity].rstrip("/") + "/health",
                                            headers=headers, method="GET")
            try:
                with opener.open(request, timeout=10) as response:
                    return response.status, json.loads(response.read(1_000_001))
            except urllib.error.HTTPError as error:
                return error.code, None
            except Exception:
                return 0, None
        result = run(fetch, args.provider, args.config_revision)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["read_only_contract_pass"] else 1
    except Exception:
        print(json.dumps({"probe_setup_ok": False, "mutation_attempted": False}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
