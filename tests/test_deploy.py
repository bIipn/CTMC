"""The deploy workflow: it runs only from the Run workflow button, and it prints the VM's own paper results.

The run log is the only place those results can be read without a login on the VM, so the steps' real shell text
is run here against a stand-in VM: `ssh` runs the command on this machine and `docker` hands `perps ...` to the
command line of this checkout."""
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
NOTE, RESTART, PRINT = ("Note since when the running setup has traded", "Copy compose file and restart the bot",
                        "Print the VM's paper results")
CREATED = "2026-12-23T16:32:14.123456789Z"


def step(name: str) -> dict:
    return STEPS[NAMES.index(name)]


def test_a_push_runs_the_tests_and_only_the_run_workflow_button_deploys():
    triggers = WORKFLOW[True]                                    # YAML reads the key `on` as true
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}
    assert WORKFLOW["jobs"]["deploy"]["if"] == "github.event_name == 'workflow_dispatch'"
    assert WORKFLOW["jobs"]["deploy"]["needs"] == "test"


def test_the_results_steps_stand_around_the_restart_and_can_never_fail_a_deploy():
    assert NAMES.index(NOTE) < NAMES.index(RESTART) < NAMES.index(PRINT)
    for name in (NOTE, PRINT):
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
        "sleep": "#!/bin/bash\n",
        "docker": f"""#!/bin/bash
echo "docker $*" >> {tmp_path}/calls
case "$*" in
  "compose ps -a -q perps") echo f00dcafe ;;
  "inspect -f {{{{.Created}}}} f00dcafe") [ -n "$NO_CONTAINER" ] && exit 1; echo {CREATED} ;;
  "compose exec -T checkin python -m ctmc perps "*)
    shift 7; cd {REPO} && exec {sys.executable} -m ctmc "$@" --data-dir {data} ;;
  *) echo "unexpected: docker $*" >&2; exit 64 ;;
esac
"""}
    for name, text in scripts.items():
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)

    def run(name: str, **env: str) -> subprocess.CompletedProcess:
        script = tmp_path / "step.sh"
        script.write_text(step(name)["run"])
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


def test_the_log_shows_what_runs_now_the_replaced_setup_and_the_last_30_days(vm):
    done = vm(PRINT, SINCE="2026-12-23T16:32:14Z")
    assert done.returncode == 0 and done.stderr == ""
    groups = re.findall(r"^::group::(.+)$", done.stdout, re.M)
    assert groups == ["What runs now", "The replaced setup, from its deploy to this one", "The last 30 days"]
    assert done.stdout.count("::endgroup::") == 3
    now, replaced, month = done.stdout.split("::group::")[1:]
    assert "Heartbeat" in now and "Market" not in now                          # who runs, not the feeds' error texts
    assert "Wed Dec 23 08:32 PST to " in replaced
    assert "base day by day" in replaced and re.search(r"Thu Dec 24 +1 +0 +-\$11\.50", replaced)
    assert "Perps paper desk" in month
    calls = (vm.root / "calls").read_text()
    assert "exec -T checkin" in calls and "exec -T perps" not in calls         # not inside the engine's memory limit


def test_an_unknown_start_still_prints_the_rest(vm):
    done = vm(PRINT, SINCE="")
    assert done.returncode == 0
    assert re.findall(r"^::group::(.+)$", done.stdout, re.M) == ["What runs now", "The last 30 days"]
