# System status → Discord ALERT (Feeder + Alpha)

| Field | Value |
|-------|-------|
| Status | ENABLED |
| Date | 2026-12-08 |
| Webhook | `DISCORD_WEBHOOK_ALERT` id `1578932154514018325` |

## Units

- `agy-system-status-hourly.timer` → `:06` JST oneshot digest (CPU/MEM/DISK/PID)
- `agy-watchdog.service` → continuous pressure alerts via `antigravity.risk_guard.notifier`

## Hard locks

- LIVE=OFF / WIRE=NO / ENFORCE=0
- Never posts to RESEARCH / HOURLY / WATCH / PROMOTE / Alpha SHADOW / LIVE
- Never stops/restarts feeder / RT100 / Alpha trading PIDs

## Scripts

- `scripts/research/system_status_hourly_digest.py`
- `scripts/ops/run-system-status-hourly.sh`
