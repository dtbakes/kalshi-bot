"""`python main.py --check`: is everything set up and working?

Checks the keys in .env, that Kalshi, the odds feed and Discord answer, that the
automatic runs are scheduled, and when the bot last ran. It spends no Odds API credits,
posts nothing to Discord unless asked, and never prints a key or the webhook link.
"""

from __future__ import annotations

import os
import platform
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from . import discord, injuries, kalshi, odds, state, tracker

OK, WARN, BAD = "ok", "warn", "bad"
ICONS = {OK: "✅", WARN: "⚠️", BAD: "❌"}
SCHEDULE_LABEL = "com.kalshibot.picks"
RUN_COST = odds.CREDITS_PER_CALL * 4  # all four leagues in season


def _ago(seconds: float) -> str:
    if seconds < 90 * 60:
        return f"{max(1, round(seconds / 60))} minutes ago"
    if seconds < 36 * 3600:
        return f"{round(seconds / 3600)} hours ago"
    return f"{round(seconds / 86400)} days ago"


def _schedule_times(plist: Path) -> str:
    """ "every day at 2:30 PM, Sundays at 9:00 AM" from the launchd file."""
    try:
        entries = plistlib.loads(plist.read_bytes()).get("StartCalendarInterval") or []
    except Exception:
        return ""
    if isinstance(entries, dict):
        entries = [entries]
    days = ["Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"]
    out = []
    for e in entries:
        hour, minute = int(e.get("Hour", 0)), int(e.get("Minute", 0))
        clock = f"{(hour - 1) % 12 + 1}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
        out.append(f"{days[int(e['Weekday'])] if 'Weekday' in e else 'every day'} at {clock}")
    return ", ".join(out)


def in_cloud(env=None) -> bool:
    """True when running on GitHub's computers (.github/workflows/choppa.yml)."""
    return ((os.environ if env is None else env).get("GITHUB_ACTIONS") or "").lower() == "true"


def check_schedule(home: Path | None = None, env=None) -> tuple[str, str]:
    if in_cloud(env):
        return OK, ("Automatic runs: in the cloud (GitHub Actions), daily 2:30 PM and Sundays 9:07 AM "
                    "Pacific. If the Mac schedule is still on too, turn it off so runs don't post twice: "
                    "bash scripts/uninstall_schedule.sh")
    if platform.system() != "Darwin":
        return WARN, "Automatic runs: only set up for Mac (scripts/install_schedule.sh)."
    plist = (home or Path.home()) / "Library" / "LaunchAgents" / f"{SCHEDULE_LABEL}.plist"
    if not plist.exists():
        return WARN, "Automatic runs: not scheduled. To turn them on: bash scripts/install_schedule.sh"
    try:
        loaded = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{SCHEDULE_LABEL}"],
                                capture_output=True, timeout=10).returncode == 0
    except Exception:
        loaded = False
    if not loaded:
        return BAD, ("Automatic runs: the schedule file exists but macOS hasn't loaded it. "
                     "Fix: bash scripts/install_schedule.sh")
    times = _schedule_times(plist)
    return OK, "Automatic runs: scheduled" + (f" ({times})." if times else ".")


def _last_run(out_dir: Path) -> float | None:
    """When the last sports run finished (saved in output/state.json), as a Unix time."""
    from datetime import datetime

    try:
        return datetime.fromisoformat(state.load(out_dir)["last_run_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def run(root: Path, out_dir: Path, env: dict | None = None) -> list[tuple[str, str]]:
    """Every check as (status, sentence). `env` defaults to the real environment."""
    env = os.environ if env is None else env
    results: list[tuple[str, str]] = []

    def add(status: str, text: str) -> None:
        results.append((status, text))

    version = ".".join(map(str, sys.version_info[:3]))
    add(OK if sys.version_info >= (3, 10) else BAD,
        f"Python {version}" + ("" if sys.version_info >= (3, 10) else " is too old; the bot needs 3.10 or newer."))
    if in_cloud(env):
        add(OK, "Running in the cloud: keys come from the repository's Actions secrets, not .env.")
    else:
        add(OK if (root / ".env").exists() else BAD,
            ".env file found." if (root / ".env").exists() else
            "No .env file. Copy .env.example to .env and put your keys in it.")

    try:
        kalshi._get_with_retry(f"{kalshi.BASE_URL}/markets", {"limit": 1, "status": "open"}, timeout=15, attempts=1)
        add(OK, "Kalshi: market data answers.")
    except Exception as e:
        add(BAD, f"Kalshi: no answer ({type(e).__name__}). Check the internet connection and try again.")

    key = (env.get("ODDS_API_KEY") or "").strip()
    if not key:
        add(BAD, "Sportsbook odds: ODDS_API_KEY isn't set " + (
            "(add it under Settings > Secrets and variables > Actions; README, \"Automatic runs (cloud)\")."
            if in_cloud(env) else "in .env (README, \"Sports mode setup\")."))
    else:
        try:
            left = odds.fetch_credits(key)
        except odds.OddsAPIError as e:
            add(BAD, f"Sportsbook odds: {e}")
        else:
            if left is None:
                add(OK, "Sportsbook odds: the key works.")
            else:
                add(WARN if left < RUN_COST * 5 else OK,
                    f"Sportsbook odds: the key works, {left} credits left this month "
                    f"(a full run uses up to {RUN_COST}, so about {left // RUN_COST} runs).")

    try:
        report = injuries.fetch("nba", timeout=15)
        add(OK, f"Injury check (ESPN, free): answers, {len(report)} NBA teams have someone listed.")
    except injuries.InjuryError as e:
        add(WARN, f"Injury check (ESPN, free): {e}. Picks will say so and carry no injury labels.")

    webhook = (env.get("DISCORD_WEBHOOK_URL") or "").strip()
    if not webhook:
        add(WARN, "Discord: DISCORD_WEBHOOK_URL isn't in .env, so picks only show in the terminal "
                  "(README, \"Discord alerts\").")
    else:
        try:
            name = discord.check_webhook(webhook)
            add(OK, "Discord: the webhook is live" + (f" (named \"{name}\")." if name else "."))
        except discord.DiscordError as e:
            add(BAD, f"Discord: {e}")

    results.append(check_schedule(env=env))
    latest = out_dir / "runs" / "latest.txt"
    last_run = _last_run(out_dir)
    if last_run is not None or latest.exists():
        # The saved time survives the cloud copying files around; the file's date doesn't.
        age = time.time() - (last_run if last_run is not None else latest.stat().st_mtime)
        scheduled = results[-1][0] == OK
        add(WARN if scheduled and age > 26 * 3600 else OK,
            f"Last scheduled run: {_ago(age)}." + (
                (" Nothing in over a day: check the Actions tab on GitHub for a failed run." if in_cloud(env)
                 else " Nothing in over a day: was the Mac off or asleep at run time?")
                if scheduled and age > 26 * 3600 else ""))
    else:
        add(WARN, "Last scheduled run: none saved yet (output/runs/latest.txt appears after the first one).")

    saved = state.load(out_dir)
    if saved.get("last_lag_at"):
        try:
            from datetime import datetime

            age = time.time() - datetime.fromisoformat(saved["last_lag_at"]).timestamp()
            spent = saved.get("lag_spent", 0) if saved.get("lag_spent_on") == datetime.now().date().isoformat() else 0
            add(OK, f"Lag checks: last one {_ago(age)}, {spent} odds credits spent on them today.")
        except (TypeError, ValueError):
            pass

    try:
        open_now = tracker.open_trades(out_dir)
        board = tracker.summary(out_dir)
        settled = sum(t.get("settled", 0) for name, t in board.items() if name not in ("overall", "general"))
        add(OK, f"Paper trades: {len(open_now['safe'])} SAFE picks and {sum(open_now['slips'].values())} slips open, "
                f"{settled} settled so far.")
    except Exception as e:
        add(BAD, f"Paper trades: couldn't read the files in output/ ({type(e).__name__}: {e}). "
                 "Send Claude this line.")

    add(OK, "General mode: ANTHROPIC_API_KEY is set." if (env.get("ANTHROPIC_API_KEY") or "").strip() else
        "General mode: ANTHROPIC_API_KEY isn't set (only needed for `python main.py` without --sports).")
    return results


def report(results: list[tuple[str, str]]) -> str:
    lines = [f"{ICONS[status]} {discord.scrub(text)}" for status, text in results]
    bad = sum(status == BAD for status, _ in results)
    warn = sum(status == WARN for status, _ in results)
    verdict = ("Everything needed is working." if not bad and not warn else
               f"{bad} thing(s) need fixing." if bad else "Working, with the notes above.")
    return "\n".join(lines + ["", verdict])
