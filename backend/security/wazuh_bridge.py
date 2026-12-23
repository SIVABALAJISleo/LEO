"""
backend/security/wazuh_bridge.py
================================
Wazuh-compatible SIEM / XDR security integration for LEO-main:
  1. Structured Wazuh JSON/NDJSON alert emitter (logs/wazuh_leo_alerts.ndjson)
     with optional non-blocking UDP syslog forwarding (WAZUH_MANAGER_HOST:1514).
  2. Syscheck-style File Integrity Monitoring (FIM) via SHA-256 baselines for
     critical runtime binaries, auth/security modules, and configuration files.
  3. Active Response IP blocklist for repeated auth, CSRF, or rate-limit abuse.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_ALERT_LOG = REPO_ROOT / "logs" / "wazuh_leo_alerts.ndjson"

CRITICAL_FIM_PATHS = [
    "leo_native_core/leo_native_core.dll",
    "backend/main.py",
    "backend/security/middlewares.py",
    "backend/security/wazuh_bridge.py",
    "backend/routers/auth.py",
    "backend/routers/policy.py",
]


def _sha256_file(path: Path) -> Optional[str]:
    if not path.exists() or not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class WazuhSecurityBridge:
    """Thread-safe Wazuh-compatible FIM, alert emitter, and active-response guard."""

    def __init__(
        self,
        alert_log_path: Path = DEFAULT_ALERT_LOG,
        agent_name: str = "leo-host-agent",
        max_blocked_ips: int = 4096,
    ):
        self.alert_log_path = Path(alert_log_path)
        self.agent_name = agent_name
        self.max_blocked_ips = max_blocked_ips
        self._lock = threading.Lock()
        self._fim_baseline: Dict[str, str] = {}
        self._blocked_ips: OrderedDict[str, float] = OrderedDict()
        self._manager_host = os.getenv("WAZUH_MANAGER_HOST", "").strip()
        self._manager_port = int(os.getenv("WAZUH_MANAGER_PORT", "1514"))

    def emit_alert(
        self,
        rule_id: int,
        level: int,
        description: str,
        data: Optional[Dict[str, Any]] = None,
        groups: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": {"id": "001", "name": self.agent_name},
            "rule": {
                "id": str(rule_id),
                "level": int(level),
                "description": description,
                "groups": groups or ["leo", "security"],
            },
            "data": data or {},
        }
        line = json.dumps(event, separators=(",", ":"))
        with self._lock:
            self.alert_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.alert_log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            if self._manager_host:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.settimeout(0.2)
                    sock.sendto(f"1:leo:{line}".encode("utf-8"), (self._manager_host, self._manager_port))
                    sock.close()
                except Exception:
                    pass
        return event

    def build_fim_baseline(self, rel_paths: Optional[List[str]] = None) -> Dict[str, str]:
        targets = rel_paths if rel_paths is not None else CRITICAL_FIM_PATHS
        baseline: Dict[str, str] = {}
        for rel in targets:
            digest = _sha256_file(REPO_ROOT / rel)
            if digest is not None:
                baseline[rel] = digest
        with self._lock:
            self._fim_baseline = baseline
        return dict(baseline)

    def scan_fim(self) -> Dict[str, Any]:
        if not self._fim_baseline:
            self.build_fim_baseline()
        modified: List[Dict[str, str]] = []
        missing: List[str] = []
        verified = 0
        with self._lock:
            items = list(self._fim_baseline.items())
        for rel, expected_sha in items:
            current_sha = _sha256_file(REPO_ROOT / rel)
            if current_sha is None:
                missing.append(rel)
                self.emit_alert(
                    rule_id=553,
                    level=10,
                    description=f"Wazuh FIM: critical file deleted/missing: {rel}",
                    data={"file": rel, "expected_sha256": expected_sha},
                    groups=["syscheck", "fim_deleted"],
                )
            elif current_sha != expected_sha:
                modified.append({"file": rel, "expected": expected_sha, "actual": current_sha})
                self.emit_alert(
                    rule_id=550,
                    level=12,
                    description=f"Wazuh FIM: integrity checksum changed: {rel}",
                    data={"file": rel, "expected_sha256": expected_sha, "actual_sha256": current_sha},
                    groups=["syscheck", "fim_modified"],
                )
            else:
                verified += 1
        return {
            "status": "CLEAN" if (not modified and not missing) else "ALERT",
            "verified_count": verified,
            "modified": modified,
            "missing": missing,
        }

    def block_ip(self, ip: str, ttl_seconds: float = 300.0, reason: str = "rate_or_auth_abuse") -> None:
        if not ip:
            return
        until = time.monotonic() + max(1.0, ttl_seconds)
        with self._lock:
            if ip in self._blocked_ips:
                self._blocked_ips.move_to_end(ip)
            self._blocked_ips[ip] = until
            while len(self._blocked_ips) > self.max_blocked_ips:
                self._blocked_ips.popitem(last=False)
        self.emit_alert(
            rule_id=651,
            level=10,
            description=f"Wazuh Active Response: blocked IP {ip}",
            data={"srcip": ip, "ttl_seconds": ttl_seconds, "reason": reason},
            groups=["active-response", "firewall-drop"],
        )

    def is_ip_blocked(self, ip: str) -> bool:
        if not ip:
            return False
        now = time.monotonic()
        with self._lock:
            until = self._blocked_ips.get(ip)
            if until is None:
                return False
            if now >= until:
                del self._blocked_ips[ip]
                return False
            return True


global_wazuh_bridge = WazuhSecurityBridge()
