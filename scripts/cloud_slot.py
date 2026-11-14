"""Which scheduled picks run is due, so a run GitHub delays or drops still happens once.

GitHub's scheduler is best-effort: scheduled runs often start late and are sometimes
skipped. So each picks time ("slot") is checked against output/state.json:
  python scripts/cloud_slot.py due       # exit 0 and print the slot if today's latest slot hasn't run
  python scripts/cloud_slot.py catchup   # same, but only 20 min to 6 h after the slot (lag checks use
                                         # this to run a missed picks run themselves)
  python scripts/cloud_slot.py mark      # note that a picks run is starting now
Exit 1 means nothing is due. Times are Pacific.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
OUT = Path(__file__).resolve().parent.parent / "output"
DAILY = time(14, 30)
SUNDAY = time(9, 7)
EARLY = timedelta(minutes=10)  # an outside timer may start the run a few minutes before the slot
GRACE = timedelta(minutes=20)  # give the regular scheduled run this long before a lag check steps in
GIVE_UP = timedelta(hours=6)  # later than this, the picks would be stale; wait for the next slot


def slots(day) -> list[tuple[str, datetime]]:
    out = [("daily", datetime.combine(day, DAILY, PACIFIC))]
    if day.weekday() == 6:
        out.insert(0, ("sunday", datetime.combine(day, SUNDAY, PACIFIC)))
    return out


def _state() -> dict:
    try:
        data = json.loads((OUT / "state.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def last_attempt(state: dict) -> datetime | None:
    times = []
    for key in ("last_run_at", "picks_attempt_at"):
        try:
            times.append(datetime.fromisoformat(state[key]))
        except (KeyError, TypeError, ValueError):
            pass
    return max(times) if times else None


def due(now: datetime, state: dict, *, catchup: bool = False) -> str | None:
    """The latest slot today that has started and hasn't been attempted since, else None."""
    started = [(name, at) for name, at in slots(now.astimezone(PACIFIC).date()) if at - EARLY <= now]
    if not started:
        return None
    name, at = started[-1]
    if catchup and not at + GRACE <= now <= at + GIVE_UP:
        return None
    last = last_attempt(state)
    return name if last is None or last < at - EARLY else None


def main(argv: list[str]) -> int:
    now = datetime.now(PACIFIC)
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "mark":
        state = {**_state(), "picks_attempt_at": now.isoformat(timespec="seconds")}
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "state.json").write_text(json.dumps(state, indent=1))
        return 0
    if cmd in ("due", "catchup"):
        slot = due(now, _state(), catchup=cmd == "catchup")
        print(slot or "none")
        return 0 if slot else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
