"""The deploy workflow: it runs only from the Run workflow button, and it prints the VM's own paper results.

The run log is the only place those results can be read without a login on the VM, so the steps' real shell text
is run here against a stand-in VM: `ssh` runs the command on this machine and `docker` hands `perps ...` to the
command line of this checkout.

The replaced setup's results are printed before the restart: a setup that starts fresh (perps.fresh_start) puts
the record away at its first start, and after that the store holds none of it."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ctmc.perps.models import ClosedTrade
from ctmc.perps.store import PerpsStore

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((REPO / ".github" / "workflows" / "azure-deploy.yml").read_text())
STEPS = WORKFLOW["jobs"]["deploy"]["steps"]
NAMES = [step.get("name", "") for step in STEPS]
NOTE, BEFORE, RESTART, PRINT = ("Note since when the running setup has traded",
                                "Print the replaced setup's paper results", "Copy compose file and restart the bot",
                                "Print what runs now")
SSH, LOOK = "Set up SSH to the VM", "See whether the buyers' account trades"
CREATED = "2026-12-23T16:32:14.123456789Z"


def step(name: str, job: str = "deploy") -> dict:
    return next(step for step in WORKFLOW["jobs"][job]["steps"] if step.get("name") == name)


def test_a_push_runs_the_tests_and_only_the_run_workflow_button_deploys():
    triggers = WORKFLOW[True]                                    # YAML reads the key `on` as true
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}
    assert WORKFLOW["jobs"]["deploy"]["if"] == "github.event_name == 'workflow_dispatch'"
    assert WORKFLOW["jobs"]["deploy"]["needs"] == "test"


def test_the_results_steps_stand_around_the_restart_and_can_never_fail_a_deploy():
    assert NAMES.index(NOTE) < NAMES.index(BEFORE) < NAMES.index(RESTART) < NAMES.index(PRINT)
    for name in (NOTE, BEFORE, PRINT):
        assert step(name)["continue-on-error"] is True and step(name)["timeout-minutes"] <= 10
        used = set(re.findall(r"secrets\.(\w+)", str(step(name))))
        assert used == {"AZURE_VM_USER", "AZURE_VM_HOST"}         # the address of the VM, no key of the bot
    assert "continue-on-error" not in step(RESTART)


@pytest.fixture
def vm(tmp_path):
    """A stand-in VM: a data folder with one losing trade, and `ssh`, `docker` and `sleep` commands for it."""
    data, bin_ = tmp_path / "data", tmp_path / "bin"
    data.mkdir()
    bin_.mkdir()
    store = PerpsStore(data / "perps.sqlite")
    opened, shut = 1_798_100_000.0, 1_798_110_000.0               # Thu Dec 24 2026, Pacific time
    store.close_position(
        ClosedTrade(id="t1", variant="base", symbol="SOL", side="long", opened_at=opened, closed_at=shut, entry=60.0,
                    exit=59.0, qty=10.0, leverage=5.0, margin=120.0, gross=-10.0, fees=1.5, funding=0.0, net=-11.5,
                    r_multiple=-1.0, reason="stop_initial"),
        {"id": "f1", "ts": shut, "variant": "base", "symbol": "SOL", "side": "long", "kind": "exit", "px": 59.0,
         "qty": 10.0, "fee": 1.5, "reason": "stop_initial"})
    store.close()
    scripts = {
        "ssh": f'#!/bin/bash\nshift\nexec bash -c "${{*//\\/opt\\/ctmc/{tmp_path}}}"\n',
        "sleep": f'#!/bin/bash\necho "sleep $*" >> {tmp_path}/calls\n[ ! -x {bin_}/meanwhile ] || meanwhile\n',
        "docker": f"""#!/bin/bash
echo "docker $*" >> {tmp_path}/calls
case "$*" in
  "compose ps -a -q perps") echo f00dcafe ;;
  "inspect -f {{{{.Created}}}} f00dcafe") [ -n "$NO_CONTAINER" ] && exit 1; echo {CREATED} ;;
  "compose exec -T checkin python -m ctmc perps "*)
    shift 7; cd {REPO} && exec {sys.executable} -m ctmc "$@" --data-dir {data} ;;
  "compose logs --no-log-prefix --since 3h perps")
    echo "2026-12-28 00:31:07 WARNING ctmc.perps.flow_desk: follow the buyers: only 12 coins are known, too few to rank"
    echo "2026-12-28 00:31:09 WARNING ctmc.perps.engine: a line about something else" ;;
  *) echo "unexpected: docker $*" >&2; exit 64 ;;
esac
"""}
    for name, text in scripts.items():
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)

    def run(name: str, job: str = "deploy", **env: str) -> subprocess.CompletedProcess:
        script = tmp_path / "step.sh"
        script.write_text(step(name, job)["run"])
        return subprocess.run(["bash", "-e", str(script)], capture_output=True, text=True, timeout=120,
                              env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "VM": "user@vm",
                                   "GITHUB_OUTPUT": str(tmp_path / "output"), **env})
    run.root = tmp_path
    return run


def test_the_note_is_when_the_replaced_container_was_made(vm):
    """Every deploy makes the perps container anew, so its creation time is when its setup went live."""
    assert vm(NOTE).returncode == 0
    assert (vm.root / "output").read_text() == "since=2026-12-23T16:32:14Z\n"


def test_without_a_container_there_is_no_note(vm):
    """A first deploy, or a VM made new: nothing is written that a later command could trip over."""
    assert vm(NOTE, NO_CONTAINER="1").returncode != 0
    assert not (vm.root / "output").exists()


def test_before_the_restart_the_log_shows_the_replaced_setup_and_the_last_30_days(vm):
    done = vm(BEFORE, SINCE="2026-12-23T16:32:14Z")
    assert done.returncode == 0 and done.stderr == ""
    groups = re.findall(r"^::group::(.+)$", done.stdout, re.M)
    assert groups == ["The replaced setup, from its deploy to this one", "The last 30 days"]
    assert done.stdout.count("::endgroup::") == 2
    replaced, month = done.stdout.split("::group::")[1:]
    assert "Wed Dec 23 08:32 PST to " in replaced
    assert "base day by day" in replaced and re.search(r"Thu Dec 24 +1 +0 +-\$11\.50", replaced)
    assert "Perps paper desk" in month
    calls = (vm.root / "calls").read_text()
    assert "exec -T checkin" in calls and "exec -T perps" not in calls         # not inside the engine's memory limit
    assert "sleep" not in calls                                                # the old engine is running: no wait


def test_an_unknown_start_still_prints_the_last_30_days(vm):
    done = vm(BEFORE, SINCE="")
    assert done.returncode == 0
    assert re.findall(r"^::group::(.+)$", done.stdout, re.M) == ["The last 30 days"]


BEAT = """#!{python}
import sys, time; sys.path.insert(0, {repo!r})
from ctmc.perps.store import PerpsStore
if open({calls!r}).read().count("sleep") == {looks}:
    store = PerpsStore({store!r})
    store.put("perps_health", {{"ts": time.time(), "paper": True, "version": "0123abc", "started_at": time.time() - 9,
                               "books": {{"base": {{"equity": 1000.0, "open": 0, "open_risk": 0.0, "day_net": 0.0,
                                                   "trades": 0}}}}, "market": {{"BTC": {{"price": 90000.0}}}}}})
    store.close()
"""


def beats_at(vm, looks: int) -> None:
    """The new engine writes its first heartbeat while the step waits for the `looks`-th time."""
    script = vm.root / "bin" / "meanwhile"
    script.write_text(BEAT.format(python=sys.executable, repo=str(REPO), calls=str(vm.root / "calls"), looks=looks,
                                  store=str(vm.root / "data" / "perps.sqlite")))
    script.chmod(0o755)


def test_after_the_restart_the_log_shows_what_runs_now_once_the_new_engine_beats(vm):
    beats_at(vm, 2)
    done = vm(PRINT)
    assert done.returncode == 0 and done.stderr == ""
    assert re.findall(r"^::group::(.+)$", done.stdout, re.M) == ["What runs now"]
    assert done.stdout.count("::endgroup::") == 1
    now = done.stdout.split("::group::")[1]
    assert re.search(r"^Heartbeat: \d+ s ago, fresh$", now, re.M) and "version 0123abc" in now
    assert "Books" in now and "Market" not in now                              # who runs, not the feeds' error texts
    calls = (vm.root / "calls").read_text()
    assert calls.count("sleep") == 2 and "exec -T perps" not in calls          # looked twice, then stopped waiting


def test_an_engine_that_does_not_beat_in_time_is_shown_as_it_is(vm):
    """A fresh start copies the record before the engine starts, and a slow disk takes its time: the step waits
    some minutes, then prints what there is and the deploy stays done."""
    done = vm(PRINT)
    assert done.returncode == 0
    assert "Heartbeat: none yet" in done.stdout.split("::group::")[1]
    waits = re.findall(r"^sleep (\d+)$", (vm.root / "calls").read_text(), re.M)
    assert 240 <= sum(map(int, waits)) <= 480 and max(map(int, waits)) <= 90


def test_the_log_names_a_fresh_start_and_where_the_replaced_record_went(vm):
    """What the new container does at its first start under a new perps.fresh_start, seen through the two steps."""
    from ctmc.perps import fresh
    before = vm(BEFORE, SINCE="2026-12-23T16:32:14Z").stdout
    assert re.search(r"Thu Dec 24 +1 +0 +-\$11\.50", before)                   # the replaced setup's record is in the log
    store = PerpsStore(vm.root / "data" / "perps.sqlite")
    made = fresh.start_fresh(store, vm.root / "data", "08", 1_798_756_000.0)
    store.close()
    assert made["archive"] == "perps-archive/before-08"
    beats_at(vm, 1)
    now = vm(PRINT).stdout.split("::group::")[1]
    assert ("Fresh start 08: Thu Dec 31 14:26 PST. Every account began again at its starting money; the record "
            "before it (1 closed trade, 0 open positions) is kept in perps-archive/before-08") in now.splitlines()
    assert "fresh" in now


# --- after the deploy: the buyers' account ------------------------------------------------------------

def test_its_first_trades_are_waited_for_in_a_job_that_holds_nothing_up():
    job = WORKFLOW["jobs"]["first-trades"]
    assert job["needs"] == "deploy" and "if" not in job                        # skipped with the deploy on a push
    assert job["continue-on-error"] is True and job["timeout-minutes"] <= 60
    assert "concurrency" not in job                                            # the next deploy need not wait for it
    assert job["steps"][0] == step(SSH) and [s["name"] for s in job["steps"]] == [SSH, LOOK]
    assert set(re.findall(r"secrets\.(\w+)", str(step(LOOK, "first-trades")))) == {"AZURE_VM_USER", "AZURE_VM_HOST"}


def test_its_first_trades_are_printed_as_soon_as_there_are_any(vm):
    opened = vm.root / "bin" / "meanwhile"
    opened.write_text(f"""#!{sys.executable}
import sys; sys.path.insert(0, {str(REPO)!r})
from ctmc.perps.models import Position
from ctmc.perps.store import PerpsStore
if open({str(vm.root / "calls")!r}).read().count("sleep") == 2:
    store = PerpsStore({str(vm.root / "data" / "perps.sqlite")!r})
    pos = Position(id="p1", variant="flow", symbol="HYPE", side="long", opened_at=1_798_419_600.0, entry=69.5, qty=3.6,
                   leverage=2.5, margin=100.0, stop=None, initial_stop=None, liq_price=None, r_usd=None, r_dist=None)
    store.open_position(pos, {{"id": "p1:0", "ts": pos.opened_at, "variant": "flow", "symbol": "HYPE", "side": "long",
                               "kind": "entry", "px": 69.5, "qty": 3.6, "fee": 0.1, "reason": "flow"}})
    store.close()
""")
    opened.chmod(0o755)
    done = vm(LOOK, job="first-trades")
    assert done.returncode == 0 and done.stderr == ""
    assert "Heartbeat" in done.stdout and "Market" not in done.stdout and "::warning::" not in done.stdout
    assert "  flow HYPE long entry 69.5 no stop" in done.stdout
    calls = (vm.root / "calls").read_text()
    assert calls.count("sleep 300") == 2 and "exec -T perps" not in calls      # looked three times, then stopped


def test_without_trades_the_log_says_so_and_what_the_account_says_itself(vm):
    done = vm(LOOK, job="first-trades")
    assert done.returncode == 0 and "::warning::" in done.stdout
    assert "only 12 coins are known, too few to rank" in done.stdout
    assert "something else" not in done.stdout                                 # the workflow's log is public
    assert 6 <= (vm.root / "calls").read_text().count("sleep 300") <= 9
