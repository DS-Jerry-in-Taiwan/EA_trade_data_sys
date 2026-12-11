"""broker_time.timezone counts as evidence only when YAML documents it."""
import pytest

from service.config import load_settings
from service.config.time import BrokerTimeSettings


def _broker_time(tmp_path, body):
    path = tmp_path / "settings.yaml"
    path.write_text(body, encoding="utf-8")
    return load_settings(path, environ={}).broker_time


@pytest.mark.parametrize("body", [
    "connection: {port: 8001}\n",
    "broker_time: {timezone: UTC}\n",
    "broker_time: {source: 'operator note'}\n",
])
def test_default_or_undocumented_timezone_is_not_provenance(tmp_path, body):
    broker_time = _broker_time(tmp_path, body)
    assert broker_time.timezone == "UTC"
    assert broker_time.documented_timezone is None


def test_explicit_timezone_with_source_is_provenance(tmp_path):
    broker_time = _broker_time(
        tmp_path, "broker_time: {timezone: UTC, source: 'raw tick vs UTC check'}\n"
    )
    assert broker_time.documented_timezone == "UTC"


def test_provenance_flag_does_not_change_policy_equality():
    documented = BrokerTimeSettings("UTC", "raw tick vs UTC check", documented=True)
    assert documented == BrokerTimeSettings("UTC", "raw tick vs UTC check")
