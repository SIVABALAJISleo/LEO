"""
tests/test_wazuh_integration.py
Verification tests for Wazuh-compatible FIM, alert logging, and active-response blocking.
"""

from __future__ import annotations

import json
from pathlib import Path

from backend.security.wazuh_bridge import WazuhSecurityBridge


def test_wazuh_fim_clean_and_tamper_detection(tmp_path: Path):
    target = tmp_path / "protected_model.bin"
    target.write_bytes(b"LEO_TRUSTED_WEIGHTS_V1")

    alert_log = tmp_path / "wazuh_alerts.ndjson"
    bridge = WazuhSecurityBridge(alert_log_path=alert_log, agent_name="test-agent")

    rel = str(target)
    # Build baseline using absolute path relative to tmp_path via monkeypatched REPO_ROOT?
    # Simpler: test with a file inside repo or monkeypatch REPO_ROOT cleanly
    import backend.security.wazuh_bridge as wb
    orig_root = wb.REPO_ROOT
    wb.REPO_ROOT = tmp_path
    try:
        baseline = bridge.build_fim_baseline(["protected_model.bin"])
        assert "protected_model.bin" in baseline

        res_clean = bridge.scan_fim()
        assert res_clean["status"] == "CLEAN"
        assert res_clean["verified_count"] == 1

        # Simulate tampering
        target.write_bytes(b"TAMPERED_WEIGHTS")
        res_alert = bridge.scan_fim()
        assert res_alert["status"] == "ALERT"
        assert len(res_alert["modified"]) == 1
        assert alert_log.exists()
        events = [json.loads(line) for line in alert_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert any(e["rule"]["id"] == "550" and e["rule"]["level"] == 12 for e in events)
    finally:
        wb.REPO_ROOT = orig_root


def test_wazuh_active_response_ip_block(tmp_path: Path):
    alert_log = tmp_path / "wazuh_alerts.ndjson"
    bridge = WazuhSecurityBridge(alert_log_path=alert_log)
    assert bridge.is_ip_blocked("203.0.113.42") is False
    bridge.block_ip("203.0.113.42", ttl_seconds=60.0, reason="brute_force")
    assert bridge.is_ip_blocked("203.0.113.42") is True
    lines = alert_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    ev = json.loads(lines[0])
    assert ev["rule"]["id"] == "651"
    assert ev["data"]["srcip"] == "203.0.113.42"
