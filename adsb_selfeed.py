#!/usr/bin/env python3
"""Self-feed ADSB.lol radius snapshot into the local ingest endpoint.

Keeps /api/adsb/live fresh without feeder hardware. Token stays in
/opt/battlebuddy/.env; the ingest response is printed, and nothing secret is.

TARGETING. `/api/adsb/live` does not read a database. It returns
`modules.aircraft._snapshot`, a module-level dict that lives in ONE process's
memory, and `POST /api/adsb/ingest` is the only thing that writes it. So the map
renders only when the feeder posts to the same process nginx proxies the live
endpoint to. Both sides must be pointed at the main app: this feeder here, and
`location /api/adsb/` in nginx (which is not in this repo -- it is VPS-only, at
/etc/nginx/sites-enabled/battlebuddy).

This used to point at port 5000, a second Flask app (`app.py`) that registered
`aircraft_bp` as well, so the feeder filled THAT process's snapshot while the
main app reported `stale: true, aircraft: []` forever.

Precedence: `load_env` uses `setdefault`, so an already-exported environment
variable beats /opt/battlebuddy/.env. Under cron the environment is near-empty,
so .env normally wins, but a stale export in the crontab would silently take
priority over the file.
"""
import json
import os
import time
import urllib.error
import urllib.request

ENV_FILE = "/opt/battlebuddy/.env"

# Read at call time, not import time: main() calls load_env() first, so a
# BB_ADSB_INGEST_URL set in .env actually takes effect. A module constant
# evaluated at import would silently ignore it.
_DEFAULT_INGEST_URL = "http://127.0.0.1:9001/api/adsb/ingest"

# COOLDOWN. The cron fires every minute, and when api.adsb.lol rate-limits
# this host's IP the retry traffic is what keeps the IP pinned in 429s -- the
# 2026-11-30 prod log showed 26k consecutive 429s while the once-a-minute
# cadence kept the quota exhausted. A state file turns the fixed cron into
# exponential backoff: skip runs until a deadline, double the penalty per
# consecutive 429, clear it on any success. /tmp is fine: losing the state
# only restarts the backoff at the initial penalty.
_DEFAULT_COOLDOWN_FILE = "/tmp/bb-adsb-cooldown"
COOLDOWN_START_S = 120.0
COOLDOWN_MAX_S = 1800.0


def ingest_url() -> str:
    return os.environ.get("BB_ADSB_INGEST_URL", _DEFAULT_INGEST_URL)


def cooldown_file() -> str:
    return os.environ.get("BB_ADSB_COOLDOWN_FILE", _DEFAULT_COOLDOWN_FILE)


def load_cooldown() -> tuple[float, float]:
    """Return (deadline, penalty) from the state file, or (0, START)."""
    try:
        with open(cooldown_file()) as fh:
            state = json.load(fh)
        if isinstance(state, dict):
            return (
                float(state.get("deadline", 0.0) or 0.0),
                float(state.get("penalty", COOLDOWN_START_S) or COOLDOWN_START_S),
            )
    except (OSError, ValueError):
        pass
    return 0.0, COOLDOWN_START_S


def save_cooldown(deadline: float, penalty: float) -> None:
    try:
        with open(cooldown_file(), "w") as fh:
            fh.write(json.dumps({"deadline": deadline, "penalty": penalty}))
    except OSError:
        pass


def clear_cooldown() -> None:
    try:
        os.unlink(cooldown_file())
    except OSError:
        pass


def load_env(path: str) -> None:
    try:
        with open(path) as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                os.environ.setdefault(key, value)
    except OSError:
        pass


def main() -> None:
    load_env(ENV_FILE)
    now = time.time()
    deadline, penalty = load_cooldown()
    if now < deadline:
        print(f"cooldown: api.adsb.lol blocked, skipping run for {deadline - now:.0f}s")
        return
    token = os.environ.get("BB_ADSB_INGEST_TOKEN", "")
    if not token:
        raise SystemExit("no ingest token")
    try:
        with urllib.request.urlopen(
            "https://api.adsb.lol/v2/lat/30.2672/lon/-97.7431/dist/100", timeout=25
        ) as resp:
            snap = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            # Consecutive failures double the penalty; a success (state
            # cleared) restarts it at COOLDOWN_START_S.
            new_penalty = min(
                penalty * 2.0 if deadline else COOLDOWN_START_S, COOLDOWN_MAX_S
            )
            save_cooldown(now + new_penalty, new_penalty)
            raise SystemExit(
                f"429 from api.adsb.lol; cooling down for {new_penalty:.0f}s"
            )
        raise
    clear_cooldown()
    payload = json.dumps(
        {"now": (snap.get("now") or 0) / 1000, "aircraft": snap.get("ac", [])}
    ).encode()
    req = urllib.request.Request(
        ingest_url(),
        data=payload,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        print(resp.read().decode()[:120])


if __name__ == "__main__":
    main()
