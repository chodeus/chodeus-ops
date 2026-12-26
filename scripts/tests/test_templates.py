"""The caller templates: each call into this repository is pinned to a commit, passes only what that commit declares and reads only its outputs."""
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CALL = re.compile(r"chodeus/chodeus-ops/(.+)@(.+)")


def _declared(path, commit):
    """What the workflow or the action at `path` declares at `commit`: its `inputs`, `secrets` and `outputs`."""
    action = not path.endswith(".yml")
    shown = subprocess.run(["git", "show", f"{commit}:{path}/action.yml" if action else f"{commit}:{path}"], cwd=ROOT,
                           capture_output=True, text=True, check=False)
    assert shown.returncode == 0, f"this checkout cannot show {path} at {commit}: {shown.stderr.strip()}"
    spec = yaml.safe_load(shown.stdout)
    # PyYAML reads the key `on` as True.
    return spec if action else spec[True]["workflow_call"] or {}


def _calls(template):
    """Each call a template makes into this repository: the job or step, the path, the ref, its `with` and its `secrets`."""
    for name, job in yaml.safe_load(template.read_text())["jobs"].items():
        for where, unit in [(name, job), *((f"{name}, step {number}", step) for number, step in enumerate(job.get("steps", []), 1))]:
            call = CALL.fullmatch(unit.get("uses", ""))
            if call:
                yield where, call[1], call[2], unit.get("with") or {}, unit.get("secrets") or {}


def _required(declared):
    return {name for name, spec in declared.items() if (spec or {}).get("required")}


BY_TEMPLATE = pytest.mark.parametrize("template", sorted((ROOT / "templates").glob("caller-*.yml")), ids=lambda path: path.name)


@BY_TEMPLATE
def test_a_template_passes_its_pinned_workflow_only_what_that_commit_declares(template):
    calls = list(_calls(template))
    assert calls, "the template makes no call into this repository"
    for where, path, ref, given, secrets in calls:
        assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{where}: {path} is pinned to `{ref}`, not to a full commit id"
        spec = _declared(path, ref)
        inputs, declared = spec.get("inputs") or {}, spec.get("secrets") or {}
        assert (where, sorted(set(given) - set(inputs)), sorted(_required(inputs) - set(given))) == (where, [], [])
        if secrets != "inherit":
            assert (where, sorted(set(secrets) - set(declared)), sorted(_required(declared) - set(secrets))) == (where, [], [])


def _reads(text, kind):
    """The (name, output) pairs that `text` reads as `<kind>.<name>.outputs.<output>`."""
    return sorted(set(re.findall(rf"\b{kind}\.([\w-]+)\.outputs\.([\w-]+)", text)))


@BY_TEMPLATE
def test_a_template_reads_only_the_outputs_that_its_pinned_commit_declares(template):
    jobs = yaml.safe_load(template.read_text())["jobs"]
    read = [(f"needs.{name}", jobs[name].get("uses", ""), output) for name, output in _reads(template.read_text(), "needs")]
    # A step's outputs are read inside its own job only.
    for job in jobs.values():
        uses = {step.get("id"): step.get("uses", "") for step in job.get("steps", [])}
        read += [(f"steps.{name}", uses[name], output) for name, output in _reads(str(job), "steps")]
    for where, uses, output in read:
        call = CALL.fullmatch(uses)
        if call:
            assert (where, output) in {(where, name) for name in _declared(call[1], call[2]).get("outputs") or {}}, f"not declared at {call[2]}"
