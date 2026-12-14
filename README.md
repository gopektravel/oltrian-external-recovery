# OLTRIAN external VPS recovery

This repository is the off-VPS emergency recovery controller. GitHub Actions
runs `scripts/recovery_monitor.py` every five minutes from GitHub's
infrastructure, independent of OpenCode, BRIDGE, and the VPS itself.

## Behavior

- `https://code.oltrian.com/` reachable: healthy; persistent incident log updated.
- HTTPS failing but TCP/22 reachable: application failure only. No reboot.
- HTTPS and TCP/22 both failing for three consecutive checks: request a
  LeaseWeb Public Cloud reboot, subject to a maximum of two reboots per 24
  hours and a 30-minute cooldown.
- After reboot acceptance, poll for up to six minutes and record whether
  `code.oltrian.com` recovered.
- Failure to reboot or verify recovery produces a failed workflow run and an
  incident record. If `RECOVERY_WEBHOOK_URL` is configured, it also sends a
  JSON notification there.

GitHub scheduled workflows can be delayed during high load and run only from
the default branch. The three-check rule prevents a delayed or isolated run
from causing a reboot.

## Required secrets (never commit values)

- `LEASEWEB_API_KEY`: Leaseweb Customer Portal API key with Public Cloud
  instance reboot permission.
- `LEASEWEB_INSTANCE_ID`: the Public Cloud instance UUID for `89.149.242.64`.
- `RECOVERY_WEBHOOK_URL` (optional): HTTPS webhook for owner notification.

## Incident persistence

`state/incidents.jsonl` and `state/recovery-state.json` are committed back to
this repository by Actions. The VPS is not required to read or write them.
