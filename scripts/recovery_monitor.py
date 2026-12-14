#!/usr/bin/env python3
"""External VPS recovery monitor.

Runs on GitHub Actions every five minutes. It classifies probes, persists
off-VPS incident state in this repository, reboots only after sustained
total-host failure and only within a strict budget, then verifies recovery.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "state" / "recovery-state.json"
INCIDENT_PATH = ROOT / "state" / "incidents.jsonl"

HOST = os.environ.get("RECOVERY_HOST", "89.149.242.64")
APP_URL = os.environ.get("RECOVERY_APP_URL", "https://code.oltrian.com/")
HEALTH_PATHS = ("/",)
SUSTAINED_FAILURES = 3
REBOOT_COOLDOWN_SECONDS = 30 * 60
MAX_REBOOTS_24H = 2
VERIFY_ATTEMPTS = 18
VERIFY_INTERVAL_SECONDS = 20

LEASEWEB_API_KEY = os.environ.get("LEASEWEB_API_KEY", "")
LEASEWEB_INSTANCE_ID = os.environ.get("LEASEWEB_INSTANCE_ID", "")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE_PATH)


def append_incident(event: dict) -> None:
    INCIDENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with INCIDENT_PATH.open("a") as stream:
        stream.write(json.dumps(event, sort_keys=True) + "\n")


def http_status(url: str, timeout: float = 15) -> tuple[int | None, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "oltrian-external-recovery/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(1024)
            return response.status, ""
    except urllib.error.HTTPError as error:
        return error.code, f"HTTPError:{error.code}"
    except Exception as error:  # DNS, timeout, reset, TLS, refused
        return None, f"{type(error).__name__}:{str(error)[:160]}"


def tcp_reachable(timeout_seconds: float = 5) -> tuple[bool, str]:
    completed = subprocess.run(
        ["/usr/bin/timeout", str(int(timeout_seconds) + 1), "/usr/bin/nc", "-z", "-w", str(int(timeout_seconds)), HOST, "22"],
        capture_output=True,
        text=True,
        timeout=timeout_seconds + 5,
        check=False,
    )
    return completed.returncode == 0, f"nc_rc={completed.returncode}"


def classify() -> tuple[str, dict]:
    app_results = []
    app_up = False
    for path in HEALTH_PATHS:
        status, detail = http_status(APP_URL.rstrip("/") + path)
        app_results.append({"url": APP_URL.rstrip("/") + path, "status": status, "detail": detail})
        if status is not None and status < 500:
            app_up = True

    ssh_up, ssh_detail = (False, "not-probed")
    if not app_up:
        ssh_up, ssh_detail = tcp_reachable()

    if app_up:
        classification = "healthy"
    elif ssh_up:
        classification = "app_down_host_up"
    else:
        classification = "host_down"

    return classification, {
        "app": app_results,
        "ssh22": ssh_up,
        "ssh_detail": ssh_detail,
    }


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def reboot_budget_available(state: dict) -> tuple[bool, str]:
    now = datetime.now(timezone.utc)
    recent = []
    for item in state.get("reboots", []):
        when = parse_time(item.get("at") if isinstance(item, dict) else None)
        if when and (now - when).total_seconds() < 24 * 3600:
            recent.append(when)
    if len(recent) >= MAX_REBOOTS_24H:
        return False, f"daily-reboot-budget-exhausted:{len(recent)}/{MAX_REBOOTS_24H}"
    last = parse_time(state.get("last_reboot_at"))
    if last and (now - last).total_seconds() < REBOOT_COOLDOWN_SECONDS:
        return False, "reboot-cooldown-active"
    return True, "within-budget"


def leaseweb_reboot() -> tuple[bool, str]:
    if not LEASEWEB_API_KEY or not LEASEWEB_INSTANCE_ID:
        return False, "missing-leaseweb-secret-or-instance-id"
    url = f"https://api.leaseweb.com/publicCloud/v1/instances/{LEASEWEB_INSTANCE_ID}/reboot"
    request = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={"X-LSW-Auth": LEASEWEB_API_KEY, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return 200 <= response.status < 300, f"leaseweb-http-{response.status}"
    except urllib.error.HTTPError as error:
        return False, f"leaseweb-http-{error.code}"
    except Exception as error:
        return False, f"leaseweb-{type(error).__name__}:{str(error)[:120]}"


def verify_recovery() -> tuple[bool, dict]:
    last_classification = "unknown"
    last_evidence: dict = {}
    for _ in range(VERIFY_ATTEMPTS):
        last_classification, last_evidence = classify()
        if last_classification == "healthy":
            return True, {"classification": last_classification, "evidence": last_evidence}
        time.sleep(VERIFY_INTERVAL_SECONDS)
    return False, {"classification": last_classification, "evidence": last_evidence}


def notify(title: str, message: str) -> None:
    # GitHub Actions itself is the durable notification surface: failed jobs
    # and committed incident records. This hook also supports a generic
    # webhook secret if Jesse enables one later. It never prints secrets.
    webhook = os.environ.get("RECOVERY_WEBHOOK_URL", "")
    if not webhook:
        return
    payload = json.dumps({"title": title, "message": message, "at": now_iso()}).encode()
    request = urllib.request.Request(webhook, data=payload, method="POST", headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(request, timeout=15).read(256)
    except Exception as error:
        print(f"notification hook failed: {type(error).__name__}: {str(error)[:160]}", file=sys.stderr)


def main() -> int:
    if "--classify-only" in sys.argv:
        classification, evidence = classify()
        print(f"CLASSIFY_ONLY {classification} {json.dumps(evidence, sort_keys=True)}")
        return 0 if classification == "healthy" else 1

    state = load_state()
    classification, evidence = classify()
    at = now_iso()

    if classification == "healthy":
        previous = state.get("classification")
        state.update({
            "classification": classification,
            "consecutive_host_down": 0,
            "last_checked_at": at,
            "last_healthy_at": at,
            "evidence": evidence,
        })
        save_state(state)
        append_incident({"at": at, "event": "healthy", "classification": classification, "evidence": evidence})
        print(f"HEALTHY {json.dumps(evidence, sort_keys=True)}")
        return 0

    if classification == "app_down_host_up":
        state.update({
            "classification": classification,
            "consecutive_host_down": 0,
            "last_checked_at": at,
            "evidence": evidence,
        })
        save_state(state)
        append_incident({"at": at, "event": "app_down_host_up", "classification": classification, "evidence": evidence})
        message = "VPS host is reachable but code.oltrian.com is failing. No reboot issued."
        notify("OLTRIAN VPS application failure", message)
        print(f"APP_DOWN_HOST_UP {json.dumps(evidence, sort_keys=True)}")
        # A failed application incident should be visible as a failed run.
        return 1

    consecutive = int(state.get("consecutive_host_down", 0)) + 1
    state.update({
        "classification": classification,
        "consecutive_host_down": consecutive,
        "last_checked_at": at,
        "evidence": evidence,
    })
    append_incident({
        "at": at,
        "event": "host_down_check",
        "classification": classification,
        "consecutive_host_down": consecutive,
        "evidence": evidence,
    })

    if consecutive < SUSTAINED_FAILURES:
        save_state(state)
        print(f"HOST_DOWN consecutive={consecutive}/{SUSTAINED_FAILURES}")
        return 1

    available, budget_reason = reboot_budget_available(state)
    if not available:
        save_state(state)
        message = f"Host down sustained. Reboot withheld: {budget_reason}."
        append_incident({"at": at, "event": "reboot_withheld", "reason": budget_reason, "evidence": evidence})
        notify("OLTRIAN VPS recovery blocked", message)
        print(f"REBOOT_WITHHELD {budget_reason}")
        return 2

    append_incident({"at": at, "event": "reboot_requested", "consecutive_host_down": consecutive, "evidence": evidence})
    ok, detail = leaseweb_reboot()
    state.setdefault("reboots", []).append({"at": at, "result": detail})
    state["last_reboot_at"] = at
    if not ok:
        save_state(state)
        message = f"Host down sustained, but LeaseWeb reboot failed: {detail}."
        append_incident({"at": at, "event": "reboot_failed", "detail": detail, "evidence": evidence})
        notify("OLTRIAN VPS reboot failed", message)
        print(f"REBOOT_FAILED {detail}")
        return 2

    append_incident({"at": at, "event": "reboot_accepted", "detail": detail, "evidence": evidence})
    recovered, recovery = verify_recovery()
    recovered_at = now_iso()
    state.update({
        "classification": recovery["classification"],
        "consecutive_host_down": 0,
        "last_checked_at": recovered_at,
        "evidence": recovery["evidence"],
    })
    if recovered:
        state["last_healthy_at"] = recovered_at
    save_state(state)
    append_incident({
        "at": recovered_at,
        "event": "recovery_verified" if recovered else "recovery_failed",
        "classification": recovery["classification"],
        "evidence": recovery["evidence"],
    })
    if recovered:
        notify("OLTRIAN VPS recovered", "External monitor rebooted the VPS and verified code.oltrian.com recovery.")
        print("RECOVERY_VERIFIED")
        return 0

    notify(
        "OLTRIAN VPS recovery failed",
        "External monitor issued a reboot but essential services did not recover within the verification window.",
    )
    print("RECOVERY_FAILED")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
