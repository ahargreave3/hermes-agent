"""lefthook's own shell wrapper must survive the values this repo hands it.

lefthook runs a job as ``sh -c "<command>"`` (on Windows ``"...\\sh.exe" -c "<command>"``) and
writes the ``lefthook:`` value into the generated hook as ``test -n "<value>"``. A double quote
anywhere in those values splits the wrapper apart, so the job never runs and the shell reports
an unbalanced quote instead: every push from a Windows checkout died with

    -u: -c: line 2: unexpected EOF while looking for matching `)'

which reads like a pre-push *guard* failure but comes from lefthook's wrapper, because
``templates.just`` was written as ``sh "$(...)/scripts/hook-just"``.

The static half of this file runs on every host; the end-to-end half needs a lefthook binary
(and, on Windows, the ``sh`` lefthook shells jobs out to).
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest
from ruamel.yaml import YAML

REPO_ROOT = Path(__file__).resolve().parents[2]
LEFTHOOK_YML = REPO_ROOT / "lefthook.yml"
ZERO_SHA = "0" * 40


def _shell_bound_values() -> dict[str, str]:
    """Every lefthook.yml value lefthook pastes into a double-quoted shell string."""
    config = YAML(typ="safe").load(LEFTHOOK_YML.read_text(encoding="utf-8"))
    values = {"lefthook": config["lefthook"]}
    for name, value in (config.get("templates") or {}).items():
        values[f"templates.{name}"] = value
    for hook, spec in config.items():
        if not isinstance(spec, dict):
            continue
        for index, job in enumerate(spec.get("jobs") or []):
            if "run" in job:
                values[f"{hook}.jobs[{index}].run"] = job["run"]
    return values


def test_no_shell_bound_value_carries_a_double_quote():
    """A `"` in one of these is what broke every push; lefthook does not escape it."""
    offenders = {key: value for key, value in _shell_bound_values().items() if '"' in value}

    assert not offenders, (
        "lefthook wraps these values in double quotes (`sh -c \"<command>\"`, `test -n \"<value>\"`), "
        f"so a `\"` in them truncates the command: {offenders}"
    )


def _lefthook_package() -> str:
    os_name = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x64", "amd64": "x64"}.get(machine, machine)
    return f"lefthook-{os_name}-{arch}"


def _pinned_lefthook() -> Path | None:
    """This checkout's pnpm-installed lefthook, or its clone's main checkout's."""
    package = _lefthook_package()
    exe = "lefthook.exe" if platform.system() == "Windows" else "lefthook"
    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60, check=False,
    ).stdout.strip()
    roots = [REPO_ROOT, *( [Path(common).parent] if common else [] )]
    for root in dict.fromkeys(roots):
        found = sorted((root / "node_modules" / ".pnpm").glob(
            f"{package}@*/node_modules/{package}/bin/{exe}"))
        if found:
            return found[0]
    return None


def _shim(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


@pytest.mark.platforms("windows")
@pytest.mark.allow_real_home_io  # the checkout may live inside the real hermes home; this test only
# reads its own node_modules and writes under tmp_path (the home-I/O guard also trips on the
# subprocess-accounting probe of every `git` call, which stats the install manifest).
def test_pre_push_job_reaches_just_through_lefthooks_shell(tmp_path: Path):
    """The real pre-push job, run by the real lefthook through the real generated hook.

    The job has to arrive at ``just pre-push --from-stdin`` with its arguments intact; before
    the fix the hook exited 2 on an unbalanced quote and `just` was never called.
    """
    lefthook = _pinned_lefthook()
    if lefthook is None:
        pytest.skip("no pnpm-installed lefthook (pnpm install)")
    if not shutil.which("sh"):
        pytest.skip("lefthook runs jobs through `sh`; none on PATH")

    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    shutil.copy2(LEFTHOOK_YML, checkout / "lefthook.yml")
    shutil.copy2(REPO_ROOT / "scripts" / "hook-just", checkout / "scripts" / "hook-just")
    subprocess.run([*GIT, "init", "-q", str(checkout)], check=True, timeout=60)
    subprocess.run([*GIT, "add", "lefthook.yml", "scripts"], cwd=checkout, check=True, timeout=60)
    subprocess.run([*GIT, "commit", "-q", "--no-gpg-sign", "-m", "init"], cwd=checkout, check=True, timeout=60)

    calls = tmp_path / "just-calls"
    _shim(tmp_path / "bin" / "just", f'printf \'%s\\n\' "$@" >> "{str(calls).replace(chr(92), "/")}"')
    env = {
        **os.environ,
        "LEFTHOOK_BIN": str(lefthook),
        "PATH": f"{str(tmp_path / 'bin').replace(chr(92), '/')}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    install = subprocess.run([str(lefthook), "install", "-f"], cwd=checkout, env=env,
                             capture_output=True, text=True, timeout=120, check=False)
    assert install.returncode == 0, install.stdout + install.stderr

    head = subprocess.run([*GIT, "rev-parse", "HEAD"], cwd=checkout, capture_output=True,
                          text=True, timeout=60, check=True).stdout.strip()
    refs = f"refs/heads/main {head} refs/heads/main {ZERO_SHA}\n"
    run = subprocess.run(["sh", str(checkout / ".git" / "hooks" / "pre-push"), "origin", "unused-url"],
                         cwd=checkout, env=env, input=refs, capture_output=True, text=True,
                         timeout=300, check=False)

    assert run.returncode == 0, run.stdout + run.stderr
    assert calls.exists(), f"the pre-push job never reached `just`:\n{run.stdout}{run.stderr}"
    assert calls.read_text(encoding="utf-8").split() == ["pre-push", "--from-stdin"]
