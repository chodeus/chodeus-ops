"""The caller templates: each call into this repository is pinned to a commit and passes only what that commit declares."""
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CALL = re.compile(r"chodeus/chodeus-ops/(.+)@(.+)")


def _declared(path, commit):
    """The inputs and the secrets that the workflow or the action at `path` declares at `commit`."""
    action = not path.endswith(".yml")
    shown = subprocess.run(["git", "show", f"{commit}:{path}/action.yml" if action else f"{commit}:{path}"], cwd=ROOT,
                           capture_output=True, text=True, check=False)
    assert shown.returncode == 0, f"this checkout cannot show {path} at {commit}: {shown.stderr.strip()}"
    spec = yaml.safe_load(shown.stdout)
    if action:
        return spec.get("inputs") or {}, {}
    # PyYAML reads the key `on` as True.
    call = spec[True]["workflow_call"] or {}
    return call.get("inputs") or {}, call.get("secrets") or {}


def _calls(template):
    """Each call a template makes into this repository: the job or step, the path, the ref, its `with` and its `secrets`."""
    for name, job in yaml.safe_load(template.read_text())["jobs"].items():
        for where, unit in [(name, job), *((f"{name}, step {number}", step) for number, step in enumerate(job.get("steps", []), 1))]:
            call = CALL.fullmatch(unit.get("uses", ""))
            if call:
                yield where, call[1], call[2], unit.get("with") or {}, unit.get("secrets") or {}


def _required(declared):
    return {name for name, spec in declared.items() if (spec or {}).get("required")}


@pytest.mark.parametrize("template", sorted((ROOT / "templates").glob("caller-*.yml")), ids=lambda path: path.name)
def test_a_template_passes_its_pinned_workflow_only_what_that_commit_declares(template):
    calls = list(_calls(template))
    assert calls, "the template makes no call into this repository"
    for where, path, ref, given, secrets in calls:
        assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{where}: {path} is pinned to `{ref}`, not to a full commit id"
        inputs, declared = _declared(path, ref)
        assert (where, sorted(set(given) - set(inputs)), sorted(_required(inputs) - set(given))) == (where, [], [])
        if secrets != "inherit":
            assert (where, sorted(set(secrets) - set(declared)), sorted(_required(declared) - set(secrets))) == (where, [], [])
