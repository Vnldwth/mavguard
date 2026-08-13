"""Tests for the broker audit log and router local flight log."""

import json
import time

import pytest

from mavguard.broker_log import BrokerLog, BrokerLogConfig


@pytest.fixture
def audit_dir(tmp_path):
    return tmp_path / "audit"


@pytest.fixture
def audit_log(audit_dir):
    config = BrokerLogConfig(enabled=True, directory=str(audit_dir))
    bl = BrokerLog(config)
    yield bl
    bl.close()


class TestBrokerLog:
    def test_writes_jsonl(self, audit_log, audit_dir):
        audit_log.write("broker_start", {"tier": "oidc"})
        audit_log.close()
        files = list(audit_dir.glob("*.jsonl"))
        assert len(files) == 1
        lines = files[0].read_text().strip().split("\n")
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["kind"] == "broker_start"
        assert rec["tier"] == "oidc"
        assert "t" in rec

    def test_command_convenience(self, audit_log, audit_dir):
        audit_log.command(
            client_id="ws-abc",
            role="pilot",
            msg_id=76,
            group="flight",
            allowed=True,
            mav_cmd=400,
        )
        audit_log.close()
        lines = list(audit_dir.glob("*.jsonl"))[0].read_text().strip().split("\n")
        rec = json.loads(lines[0])
        assert rec["kind"] == "command"
        assert rec["client"] == "ws-abc"
        assert rec["role"] == "pilot"
        assert rec["msg_id"] == 76
        assert rec["group"] == "flight"
        assert rec["allowed"] is True
        assert rec["mav_cmd"] == 400

    def test_denied_command_has_reason(self, audit_log, audit_dir):
        audit_log.command(
            client_id="ws-xyz",
            role="observer",
            msg_id=76,
            group="flight",
            allowed=False,
            reason="role",
        )
        audit_log.close()
        rec = json.loads(
            list(audit_dir.glob("*.jsonl"))[0].read_text().strip().split("\n")[0]
        )
        assert rec["allowed"] is False
        assert rec["reason"] == "role"

    def test_ownership_event(self, audit_log, audit_dir):
        audit_log.ownership("claimed", {"owner": "ws-abc"})
        audit_log.close()
        rec = json.loads(
            list(audit_dir.glob("*.jsonl"))[0].read_text().strip().split("\n")[0]
        )
        assert rec["kind"] == "ownership"
        assert rec["event"] == "claimed"
        assert rec["owner"] == "ws-abc"

    def test_client_event(self, audit_log, audit_dir):
        audit_log.client_event("client_connect", client_id="ws-1",
                               role="pilot", transport="websocket")
        audit_log.close()
        rec = json.loads(
            list(audit_dir.glob("*.jsonl"))[0].read_text().strip().split("\n")[0]
        )
        assert rec["kind"] == "client_connect"
        assert rec["client"] == "ws-1"
        assert rec["role"] == "pilot"
        assert rec["transport"] == "websocket"

    def test_disabled_writes_nothing(self, tmp_path):
        d = tmp_path / "disabled"
        config = BrokerLogConfig(enabled=False, directory=str(d))
        bl = BrokerLog(config)
        bl.write("test")
        bl.close()
        assert not d.exists()

    def test_rolls_over_at_day_boundary(self, audit_log, audit_dir):
        day1 = 1700000000.0  # 2023-11-14
        day2 = 1700100000.0  # 2023-11-15
        audit_log.write("a", now=day1)
        audit_log.write("b", now=day2)
        audit_log.close()
        files = sorted(audit_dir.glob("*.jsonl"))
        assert len(files) == 2

    def test_prune_removes_old(self, audit_dir):
        config = BrokerLogConfig(enabled=True, directory=str(audit_dir),
                                 retention_days=7)
        bl = BrokerLog(config)
        old_ts = time.time() - 10 * 86400
        bl.write("old", now=old_ts)
        bl.write("recent")
        bl.close()
        removed = bl.prune()
        assert removed == 1
        files = list(audit_dir.glob("*.jsonl"))
        assert len(files) == 1

    def test_multiple_events_append(self, audit_log, audit_dir):
        for i in range(5):
            audit_log.write(f"event_{i}")
        audit_log.close()
        lines = list(audit_dir.glob("*.jsonl"))[0].read_text().strip().split("\n")
        assert len(lines) == 5
        kinds = [json.loads(l)["kind"] for l in lines]
        assert kinds == [f"event_{i}" for i in range(5)]
