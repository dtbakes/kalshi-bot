"""The cloud schedule: which scheduled copy runs, and the choppa-state branch round trip."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from kalshi_bot import doctor

ROOT = Path(__file__).resolve().parent.parent


def _bash(script: str, *args: str, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(cwd / "scripts" / script), *args], cwd=cwd, capture_output=True,
                          text=True, env={**os.environ, **(env or {})}, timeout=60)


@pytest.mark.parametrize("schedule,expect", [
    ("", "go=yes"),  # started by hand
    ("30 22 * * *", None),  # decided by today's real Pacific clock
])
def test_gate_runs_by_hand_and_picks_one_copy(schedule, expect):
    result = _bash("cloud_run.sh", "gate", cwd=ROOT, env={"SCHEDULE": schedule, "GITHUB_OUTPUT": "/dev/null"})
    assert result.returncode == 0
    if expect:
        assert expect in result.stdout
    else:
        zone = subprocess.run(["date", "+%Z"], env={**os.environ, "TZ": "America/Los_Angeles"},
                              capture_output=True, text=True).stdout.strip()
        assert ("go=yes" if zone == "PST" else "go=no") in result.stdout


def test_gate_summer_and_winter_copies_never_both_run():
    outs = [_bash("cloud_run.sh", "gate", cwd=ROOT, env={"SCHEDULE": s}).stdout
            for s in ("30 21 * * *", "30 22 * * *", "7 16 * * 0", "7 17 * * 0")]
    assert sum("go=yes" in o for o in outs[:2]) == 1
    assert sum("go=yes" in o for o in outs[2:]) == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_state_branch_round_trip(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "cloud_state.sh", work / "scripts")
    (work / ".gitignore").write_text("output/\n")
    git = lambda *a: subprocess.run(["git", "-C", str(work), *a], check=True, capture_output=True, text=True)
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "code")
    git("remote", "add", "origin", str(remote))

    first = _bash("cloud_state.sh", "load", cwd=work)
    assert first.returncode == 0 and "No choppa-state branch yet" in first.stdout

    out = work / "output"
    (out / "runs").mkdir(parents=True)
    (out / "sports_trades.csv").write_text("ticker,result\nA,\n")
    (out / "runs" / "latest.txt").write_text("run 1")
    (out / "odds_cache").mkdir()
    (out / "odds_cache" / "nba.json").write_text("{}")
    (out / "state.json.tmp").write_text("half")
    saved = _bash("cloud_state.sh", "save", cwd=work)
    assert saved.returncode == 0, saved.stderr
    files = git("ls-tree", "-r", "--name-only", "main").stdout
    assert "sports_trades.csv" not in files  # main never gets the files

    # A fresh computer (the next cloud run) gets them back, minus the cache and temp files.
    shutil.rmtree(out)
    loaded = _bash("cloud_state.sh", "load", cwd=work)
    assert loaded.returncode == 0, loaded.stderr
    assert (out / "sports_trades.csv").read_text() == "ticker,result\nA,\n"
    assert (out / "runs" / "latest.txt").read_text() == "run 1"
    assert not (out / "odds_cache").exists() and not (out / "state.json.tmp").exists()

    # A second save adds a commit on top, so the branch keeps a history of runs.
    (out / "sports_trades.csv").write_text("ticker,result\nA,won\n")
    assert _bash("cloud_state.sh", "save", cwd=work).returncode == 0
    log = subprocess.run(["git", "--git-dir", str(remote), "log", "--oneline", "choppa-state"],
                         capture_output=True, text=True).stdout
    assert len(log.strip().splitlines()) == 2
    assert "Nothing changed" in _bash("cloud_state.sh", "save", cwd=work).stdout


def test_setup_check_knows_it_is_in_the_cloud(tmp_path):
    status, text = doctor.check_schedule(env={"GITHUB_ACTIONS": "true"})
    assert status == doctor.OK and "cloud" in text and "uninstall_schedule" in text


# --- missed or late scheduled runs ----------------------------------------------------------

def _slot_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("cloud_slot", ROOT / "scripts" / "cloud_slot.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_picks_slot_runs_once_even_when_github_is_late_or_skips():
    from datetime import datetime

    slot = _slot_module()
    pt = slot.PACIFIC
    fri = lambda h, m: datetime(2026, 11, 13, h, m, tzinfo=pt)
    sun = lambda h, m: datetime(2026, 11, 15, h, m, tzinfo=pt)
    ran = lambda when: {"last_run_at": when.isoformat()}

    assert slot.due(fri(10, 0), {}) is None  # nothing scheduled yet today
    assert slot.due(fri(14, 31), ran(fri(10, 0))) == "daily"  # the 2:30 run, on time
    assert slot.due(fri(15, 25), ran(fri(14, 50))) is None  # GitHub started a second copy late: skip
    # GitHub skipped 2:30: a lag check steps in after 20 minutes, not before, and gives up after 6 hours.
    assert slot.due(fri(14, 40), ran(fri(10, 0)), catchup=True) is None
    assert slot.due(fri(14, 55), ran(fri(10, 0)), catchup=True) == "daily"
    assert slot.due(fri(21, 0), ran(fri(10, 0)), catchup=True) is None
    # A run that crashed before finishing still counts as tried, so it isn't retried every half hour.
    assert slot.due(fri(15, 30), {"picks_attempt_at": fri(14, 50).isoformat()}, catchup=True) is None
    # The outside timer may start the run a few minutes early; it still counts as the 2:30 run,
    # so GitHub's own copy arriving hours later does nothing.
    assert slot.due(fri(14, 10), ran(fri(10, 0))) is None
    assert slot.due(fri(14, 24), ran(fri(10, 0))) == "daily"
    assert slot.due(fri(18, 31), {"picks_attempt_at": fri(14, 24).isoformat()}) is None
    assert slot.due(fri(14, 55), {"picks_attempt_at": fri(14, 24).isoformat()}, catchup=True) is None
    # Sunday has two slots; the morning one also gets the report card.
    assert slot.due(sun(9, 10), ran(fri(14, 50))) == "sunday"
    assert slot.due(sun(14, 35), ran(sun(9, 12))) == "daily"


def test_backup_schedules_follow_daylight_saving_too():
    outs = [_bash("cloud_run.sh", "gate", cwd=ROOT, env={"SCHEDULE": s}).stdout
            for s in ("40 22 * * *", "40 23 * * *", "40 16 * * 0", "40 17 * * 0")]
    assert sum("go=yes" in o for o in outs[:2]) == 1 and sum("go=yes" in o for o in outs[2:]) == 1


def test_scheduled_picks_skip_when_the_slot_already_ran(tmp_path):
    work = tmp_path / "bot"
    (work / "scripts").mkdir(parents=True)
    for name in ("cloud_run.sh", "cloud_slot.py"):
        shutil.copy(ROOT / "scripts" / name, work / "scripts")
    (work / "main.py").write_text("import sys; print('MAIN', *sys.argv[1:])\n")
    (work / "output").mkdir()
    from datetime import datetime, timezone
    (work / "output" / "state.json").write_text(
        '{"last_run_at": "%s"}' % datetime.now(timezone.utc).isoformat())
    env = {"SCHEDULE": "30 22 * * *", "WHAT": "picks"}
    late = _bash("cloud_run.sh", "run", cwd=work, env=env)
    assert late.returncode == 0 and "already happened" in late.stdout and "MAIN" not in late.stdout
    timer = _bash("cloud_run.sh", "run", cwd=work, env={"SCHEDULE": "", "WHAT": "scheduled-picks"})
    assert "already happened" in timer.stdout and "MAIN" not in timer.stdout  # the outside timer, second
    by_hand = _bash("cloud_run.sh", "run", cwd=work, env={"SCHEDULE": "", "WHAT": "picks"})
    assert "MAIN --sports" in by_hand.stdout  # the Run workflow button always runs
    lag = _bash("cloud_run.sh", "run", cwd=work, env={"SCHEDULE": "", "WHAT": "lag"})
    assert "MAIN --lag" in lag.stdout and "MAIN --sports" not in lag.stdout  # nothing overdue
