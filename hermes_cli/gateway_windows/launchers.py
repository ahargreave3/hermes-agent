"""Launcher rendering for the Windows gateway service backend (leaf module).

Built from the three files a Windows install runs: the ``gateway.cmd`` wrapper, the console-less
``gateway.vbs`` the Scheduled Task and the Startup folder run through ``wscript.exe``, and the tiny
Startup-folder stub that chains to it. The bytes here are the boot lifeline — the Scheduled Task
executes them, so a change to any line is a change to how the gateway starts.

Leaf by design: this module imports stdlib, ``gateway_windows_store`` (the logon-program alias) and
the checkout-root helper, and never ``hermes_cli.gateway_windows`` itself. The facade imports from
here, so a back-import would be a cycle; the helpers the renderers resolve through (the HERMES_HOME
spelling, the task script path, the venv console interpreter, the atomic write) therefore live here
with them rather than being reached across the package boundary. Every name below is re-exported by
the facade.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from hermes_cli._startup_fast import project_root_str
from hermes_cli.gateway_windows_store import AliasUnavailable, logon_program

_TASK_NAME_DEFAULT = "Hermes_Gateway"
_TASK_DESCRIPTION = "Hermes Agent Gateway - Messaging Platform Integration"


# Gateway exits the logon-task launcher reports as 0, so RestartOnFailure does not relaunch them every
# minute. 78 = fatal config (EX_CONFIG; systemd parks it with RestartPreventExitStatus). 1 is also an
# uncaught crash, so it counts as a stop only while ``gateway.pid`` is still there: another gateway owns
# the profile ("already running" never touches its record), or a CLI stop force-killed this one after
# its drain window. A gateway that fails on its own removes its own record first (atexit/exit backstop).
_LAUNCHER_FATAL_CONFIG_EXIT = "If code = 78 Then code = 0"


def _launcher_owned_exit_line(hermes_home: str) -> str:
    from hermes_cli.gateway_runtime_service_identity import launcher_pid_file
    return (f'If code = 1 And CreateObject("Scripting.FileSystemObject").FileExists('
            f'{_quote_vbs_string(launcher_pid_file(hermes_home))}) Then code = 0')


_GATEWAY_ENV = (("PYTHONIOENCODING", "utf-8"), ("HERMES_GATEWAY_DETACHED", "1"), ("HERMES_SUPERVISED_CHILD", "1"))


def _assert_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("gateway_windows is Windows-only")


def _hermes_home() -> Path:
    from hermes_cli.config import get_hermes_home

    return Path(get_hermes_home())


def _preserve_hermes_home_path(path: str | Path) -> str:
    r"""Render Hermes-owned paths under the configured HERMES_HOME spelling.

    ``%LOCALAPPDATA%\hermes`` may be a symlink/junction to another drive; launcher files must not
    bake in the resolved target for paths under HERMES_HOME.
    """
    candidate = Path(path)
    try:
        home = _hermes_home()
        resolved_home = home.resolve()
        resolved_candidate = candidate.resolve()
        home_key = os.path.normcase(str(resolved_home))
        candidate_key = os.path.normcase(str(resolved_candidate))
        if os.path.commonpath([home_key, candidate_key]) == home_key:
            return str(home / os.path.relpath(str(resolved_candidate), str(resolved_home)))
    except Exception:
        pass
    return str(candidate)


# ── Quoting helpers. cmd.exe (.cmd body), VBScript literals and schtasks /TR are three DIFFERENT
# parsers — never reuse one helper for another. The task XML path avoids /TR quoting entirely.


def _quote_cmd_script_arg(value: str) -> str:
    """Quote one argument INSIDE a .cmd file for cmd.exe: split on spaces/tabs outside double quotes,
    embedded quotes doubled. Line breaks are refused — they'd end the logical command line."""
    if "\r" in value or "\n" in value:
        raise ValueError(f"refusing to quote value containing newline: {value!r}")
    if not value:
        return '""'
    if not re.search(r'[ \t"]', value):
        return value
    return '"' + value.replace('"', '""') + '"'


def _quote_vbs_string(value: str) -> str:
    """VBScript double-quoted literal (embedded quote doubled; newline refused)."""
    if "\r" in value or "\n" in value:
        raise ValueError(f"refusing to quote VBScript value containing newline: {value!r}")
    return '"' + value.replace('"', '""') + '"'


def get_task_name() -> str:
    """Scheduled Task name, scoped per profile."""
    _assert_windows()
    from hermes_cli.gateway import _profile_suffix  # local: avoids circular init during boot

    suffix = _profile_suffix()
    return f"{_TASK_NAME_DEFAULT}_{suffix}" if suffix else _TASK_NAME_DEFAULT


def _sanitize_filename(value: str) -> str:
    """Remove characters illegal in Windows filenames."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)


def get_task_script_path() -> Path:
    """The generated ``gateway.cmd`` wrapper under ``<HERMES_HOME>/gateway-service/`` (per-profile
    installs stay self-contained); the VBS launcher lives beside it."""
    _assert_windows()
    script_dir = _hermes_home() / "gateway-service"
    script_dir.mkdir(parents=True, exist_ok=True)
    return script_dir / f"{_sanitize_filename(get_task_name())}.cmd"


def _stable_gateway_working_dir(project_root: Path, home: Path | None = None) -> str:
    """Stable cwd for detached/startup runs: anchor at ``home`` (default HERMES_HOME) when it exists (mirrors
    the POSIX service invariant) so a moved checkout/worktree can't fail the ``cd`` step; else the checkout."""
    from hermes_cli.config import get_hermes_home

    try:
        home = home if home is not None else get_hermes_home()
        if home and Path(home).is_dir():
            return str(Path(home))
    except Exception:
        pass
    return str(project_root)


# ── Script rendering

def _gateway_run_argv(python_exe: str, profile_arg: str, program: tuple[str, ...] = ()) -> list[str]:
    """``python -m hermes_cli.main [--profile X] gateway run`` — shared by every launcher renderer.
    ``program`` replaces ``python -m hermes_cli.main`` (a sign-in launcher's ``logon_program``)."""
    argv = list(program or (python_exe, "-m", "hermes_cli.main"))
    if profile_arg:
        argv.extend(profile_arg.split())
    argv.extend(["gateway", "run"])
    return argv


def _launcher_settings(home: Path | None = None) -> tuple[str, str, str, str]:
    """Return (python_path, working_dir, hermes_home, profile_arg) for generated launchers.
    ``home`` targets another profile's HERMES_HOME (per-profile cold-start, #110959)."""
    from hermes_cli.gateway import PROJECT_ROOT, _profile_arg, get_python_path  # avoid circular init

    hermes_home = str(home if home is not None else _hermes_home())
    return (
        _preserve_hermes_home_path(get_python_path()),
        _stable_gateway_working_dir(PROJECT_ROOT, home),
        hermes_home,
        _profile_arg(hermes_home),
    )


def _launcher_pythonpath_entries(extra_pythonpath: list[str]) -> list[str]:
    return [
        _preserve_hermes_home_path(Path(project_root_str())),
        *[_preserve_hermes_home_path(entry) for entry in extra_pythonpath],
    ]


def _build_gateway_cmd_script(python_path: str, working_dir: str, hermes_home: str, profile_arg: str) -> str:
    """Build the ``gateway.cmd`` wrapper (CRLF-terminated). No PATH overrides (rewriting PATH breaks
    Homebrew/nvm-style installs), no ``start`` (extra wrapper process muddles lifecycle/status), no
    ``--replace`` (repeated /Run calls must be idempotent, not takeover loops)."""
    python_exe_path, venv_dir, extra_pythonpath = _resolve_detached_python(python_path)
    pythonpath = ";".join([*_launcher_pythonpath_entries(extra_pythonpath), "%PYTHONPATH%"])
    program = logon_program(python_exe_path)
    lines = [
        "@echo off",
        f"rem {_TASK_DESCRIPTION}",
        f"cd /d {_quote_cmd_script_arg(working_dir)}",
        f'set "HERMES_HOME={hermes_home}"',
        *[f'set "{k}={v}"' for k, v in _GATEWAY_ENV],
        # VIRTUAL_ENV lets the gateway's own python detection find the venv.
        f'set "VIRTUAL_ENV={_preserve_hermes_home_path(venv_dir)}"',
        f'set "PYTHONPATH={pythonpath}"',
        *program.cmd_guard(),
        " ".join(_quote_cmd_script_arg(a) for a in _gateway_run_argv(python_exe_path, profile_arg, program.argv)),
        "exit /b 0",
    ]
    return "\r\n".join(lines) + "\r\n"


def _build_gateway_vbs_script(python_path: str, working_dir: str, hermes_home: str, profile_arg: str) -> str:
    """Build the hidden-console ``gateway.vbs`` launcher (CRLF-terminated).

    Run via ``wscript.exe``, not ``cmd.exe``: at logon Windows broadcasts CTRL_CLOSE_EVENT to console
    groups, killing a cmd-hosted gateway with STATUS_CONTROL_C_EXIT, which Task Scheduler treats as a
    user cancel (``RestartOnFailure`` never fires). wscript has no console; python.exe runs with window
    style 0 so descendants inherit one hidden console instead of flashing their own (#54220/#56747).

    Why: issue #45599 root cause #1.
    ``wscript.exe`` is a GUI-subsystem executable with no console, so this launcher receives no console
    control events. It ``Run``s the console ``python.exe`` with window style 0 (hidden): the gateway owns a
    single hidden console — never shown, never CTRL_CLOSE'd at logon, and inherited by every
    console-subsystem descendant (git, gh, node, …) so none of them allocate a visible flashing conhost
    (#54220/#56747; the previous console-less pythonw.exe gateway forced exactly that per-descendant flash).
    No cmd.exe anywhere in the chain. Mirrors ``_build_gateway_cmd_script`` (same env + argv via
    ``_resolve_detached_python``).
    """
    python_exe_path, venv_dir, extra_pythonpath = _resolve_detached_python(python_path)
    # list2cmdline gives CreateProcess-correct quoting for WScript.Shell.Run.
    program = logon_program(python_exe_path)
    command_line = subprocess.list2cmdline(_gateway_run_argv(python_exe_path, profile_arg, program.argv))
    static_pythonpath = os.pathsep.join(_launcher_pythonpath_entries(extra_pythonpath))
    q = _quote_vbs_string
    lines = [
        f"' {_TASK_DESCRIPTION}",
        "Option Explicit",
        "Dim sh, env, existing_pp, code",
        'Set sh = CreateObject("WScript.Shell")',
        'Set env = sh.Environment("PROCESS")',
        f"env.Item({q('HERMES_HOME')}) = {q(hermes_home)}",
        *[f"env.Item({q(k)}) = {q(v)}" for k, v in _GATEWAY_ENV],
        f"env.Item({q('VIRTUAL_ENV')}) = {q(_preserve_hermes_home_path(venv_dir))}",
        # Mirror the cmd wrapper's ``PYTHONPATH=<static>;%PYTHONPATH%`` at runtime.
        f"existing_pp = env.Item({q('PYTHONPATH')})",
        "If Len(existing_pp) > 0 Then",
        f"  env.Item({q('PYTHONPATH')}) = {q(static_pythonpath + os.pathsep)} & existing_pp",
        "Else",
        f"  env.Item({q('PYTHONPATH')}) = {q(static_pythonpath)}",
        "End If",
        f"sh.CurrentDirectory = {q(working_dir)}",
        *program.vbs_guard(),
        # Window style 0 = hidden; bWaitOnReturn True: wscript lives as long as the gateway and exits
        # with its code, so the task's RestartOnFailure sees a gateway that died (#146976). A launcher
        # that returned at once ended the task "successfully" before the gateway could ever fail.
        f"code = sh.Run({q(command_line)}, 0, True)",
        _LAUNCHER_FATAL_CONFIG_EXIT,
        _launcher_owned_exit_line(hermes_home),
        "WScript.Quit code",
    ]
    return "\r\n".join(lines) + "\r\n"


def _build_startup_launcher(script_path: Path) -> str:
    """The tiny Startup-folder .vbs that chains hidden. Quits silently if the target is gone so a
    stale entry doesn't error on every login."""
    target = str(script_path.with_suffix(".vbs"))
    command = subprocess.list2cmdline(["wscript.exe", target])
    lines = [
        f"' {_TASK_DESCRIPTION}",
        "Option Explicit",
        "Dim fso, sh, target",
        f"target = {_quote_vbs_string(target)}",
        'Set fso = CreateObject("Scripting.FileSystemObject")',
        "If Not fso.FileExists(target) Then WScript.Quit 0",
        'Set sh = CreateObject("WScript.Shell")',
        f"sh.Run {_quote_vbs_string(command)}, 0, False",
    ]
    return "\r\n".join(lines) + "\r\n"


def _launcher_scripts() -> list[tuple[Path, str, str]]:
    """``(path, content, encoding)`` for the gateway.cmd wrapper and the console-less .vbs launcher.

    The .vbs is what the Scheduled Task and the Startup-folder fallback run through wscript.exe
    (issue #45599 fix A); the .cmd stays as a generated helper/compatibility artifact.
    """
    return _render_launchers(_launcher_settings(), get_task_script_path())


def _render_launchers(settings: tuple[str, str, str, str], script_path: Path) -> list[tuple[Path, str, str]]:
    return [(script_path, _build_gateway_cmd_script(*settings), "utf-8"),
            (script_path.with_suffix(".vbs"), _build_gateway_vbs_script(*settings), "utf-16")]


def _write_launcher_scripts(scripts: list[tuple[Path, str, str]]) -> None:
    for path, content, encoding in scripts:
        tmp = path.with_suffix(".tmp") if encoding == "utf-8" else path.with_name(path.name + ".tmp")
        _atomic_write(path, content, tmp, encoding=encoding)


def _write_task_script() -> Path:
    """Generate the launcher scripts (``_launcher_scripts``); return the .cmd path."""
    _assert_windows()
    scripts = _launcher_scripts()
    _write_launcher_scripts(scripts)
    return scripts[0][0]


def launcher_script_drift() -> list[str]:
    """Names of the launcher scripts whose bytes differ from what this install generates."""
    _assert_windows()
    drift = []
    try:
        scripts = _launcher_scripts()
    except AliasUnavailable:  # nothing that could run to compare with; status reports why
        return drift
    for path, content, encoding in scripts:
        try:
            current = path.read_bytes() == content.encode(encoding)
        except OSError:
            current = False
        if not current:
            drift.append(path.name)
    return drift


def _atomic_write(path: Path, content: str, tmp: Path, *, encoding: str = "utf-8") -> None:
    """Write ``content`` verbatim (no newline translation) via ``tmp`` then rename over ``path``.

    The staging file is removed even when the rename fails: the Startup-folder caller stages
    inside the Startup folder itself, and Windows opens every file there at login — a leftover
    ``Hermes_Gateway.tmp`` pops up in Notepad after every sign-in (#114093).

    ``.vbs`` launchers pass ``utf-16`` (BOM included): Windows Script Host decodes a BOM-less script
    with the ANSI code page, so a non-ASCII install path reached python as mojibake, ``PYTHONPATH``
    no longer imported ``hermes_cli`` and every task or Startup start died before logging a line.
    """
    try:
        tmp.write_text(content, encoding=encoding, newline="")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_detached_python(python_exe: str) -> tuple[str, Path, list[str]]:
    """Return (hidden_console_python, venv_dir, extra_pythonpath) for detached runs. ``extra_pythonpath``
    is always empty now; the tuple shape is kept so every call site stays unchanged.

    Returns the venv's **console** ``python.exe`` — deliberately NOT ``pythonw.exe``. Every detached launch
    path pairs this interpreter with a hidden-console mechanism (``CREATE_NO_WINDOW`` creationflags, or
    ``WScript.Shell.Run`` window style 0), so the daemon owns a single hidden console that all of its
    console-subsystem descendants (git, gh, cmd, node, wmic, powershell, …) inherit instead of each
    allocating a visible flashing one. A GUI-subsystem ``pythonw.exe`` daemon has NO console, which is what
    made every descendant spawn flash (#54220/#56747) and forced the endless per-call-site CREATE_NO_WINDOW
    sweep. Root cause isolated + A/B verified on Windows 11 by the desktop backend fix (commit aa2ae36c3f).
    - uv venv launcher: ``venv\\Scripts\\python.exe`` under ``CREATE_NO_WINDOW`` re-execs the base
    interpreter *windowless* — the child inherits the shim's hidden console, so no conhost flashes (the
    #52239 concern). The historical "CREATE_NO_WINDOW cannot suppress the second window" observations were
    made while ``DETACHED_PROCESS`` was in the flag bundle, where MSDN specifies CREATE_NO_WINDOW is IGNORED
    — the hide bit was dead, not ineffective. The base-interpreter + PYTHONPATH-overlay detour is therefore
    unnecessary; the venv shim resolves imports itself. - Console python restores stdout/stderr, so daemon
    logs flow normally.
    Legacy normalization: launchers and argv snapshots from pre-aa2ae36c3f installs lead with
    ``pythonw.exe``. When the sibling console ``python.exe`` exists, swap to it so respawns and regenerated
    launchers get the hidden-console design instead of resurrecting the console-less daemon (the
    #54220/#56747 flash class, plus the ``sys.stderr is None`` startup-crash class from #71671).
    """
    p = Path(python_exe)
    if p.name.lower() in ("pythonw.exe", "pythonw"):
        sibling = p.with_name("python.exe" if p.suffix else "python")
        try:
            if sibling.exists():
                p = sibling
                python_exe = str(sibling)
        except OSError:
            # Can't stat the sibling — keep the original interpreter: a console-less gateway is
            # worse than a hidden-console one, but a failed respawn is worse still.
            pass
    return (python_exe, p.parent.parent, [])
