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
