#!/usr/bin/env python3
"""Assert the Python test-interpreter configure guard.

Configuring with an interpreter that lacks the test dependencies must fail at
configure time with a message that names the interpreter, the missing module,
the required modules and the command that fixes it.  The negative control is a
throw-away virtualenv built from the configured interpreter itself, so nothing
here depends on a machine-specific install path.

Usage: check_python_env.py <repository-root> [--python INTERPRETER]
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

GUARD_MESSAGES = (
    "The Python interpreter used by the test suite is missing dependencies",
    "interpreter:",
    "missing module:",
    "required modules: flask, requests, jinja2",
    "fix: re-run cmake",
)
ENV_DROP_KEYS = (
    "PY",
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "CONDA_SHLVL",
    "CONDA_PROMPT_MODIFIER",
    "CONDA_EXE",
)


def sanitized_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items()
            if key not in ENV_DROP_KEYS}


def run(command: list[str], *, env: dict[str, str], cwd: Path | None = None):
    return subprocess.run(command, cwd=cwd, env=env, text=True,
                          capture_output=True)


def check_guard(root: Path, python: str, work: Path) -> list[str]:
    failures: list[str] = []
    cmake = shutil.which("cmake")
    if cmake is None:
        return ["cmake is not on PATH; the configure-time guard cannot be driven"]
    project = root / "proxy"
    if not (project / "CMakeLists.txt").is_file():
        return [f"{project} does not look like the proxy source tree"]

    venv = work / "dep-less"
    created = run([python, "-m", "venv", "--without-pip", str(venv)],
                  env=sanitized_env())
    if created.returncode != 0:
        return [f"could not build the negative-control virtualenv: "
                f"{created.stderr.strip()}"]
    venv_python = venv / "bin" / "python"
    probe = run([str(venv_python), "-c", "import flask"], env=sanitized_env())
    if probe.returncode == 0:
        return [f"{venv_python} already imports flask; the negative control "
                "would not prove anything"]

    env = sanitized_env()
    rejected = run([cmake, "-S", str(project), "-B", str(work / "bad-build"),
                    "-DBUILD_TESTING=ON",
                    f"-DPython3_EXECUTABLE={venv_python}"], env=env)
    output = rejected.stdout + rejected.stderr
    if rejected.returncode == 0:
        failures.append("configure accepted an interpreter without the test "
                        "dependencies")
    for expected in GUARD_MESSAGES:
        if expected not in output:
            failures.append(f"configure error does not contain {expected!r}")
    if str(venv_python) not in output:
        failures.append("configure error does not name the rejected interpreter")

    accepted = run([cmake, "-S", str(project), "-B", str(work / "good-build"),
                    "-DBUILD_TESTING=ON",
                    f"-DPython3_EXECUTABLE={python}"], env=env)
    if accepted.returncode != 0:
        failures.append("configure rejected the configured interpreter: " +
                        (accepted.stdout + accepted.stderr).strip())
    if failures:
        return failures
    print(f"[TB-PYTHON-ENV] guard ok: {venv_python} rejected at configure time, "
          f"{python} accepted")
    return []


def main() -> None:
    args = list(sys.argv[1:])
    root = Path(args.pop(0) if args and not args[0].startswith("-") else ".").resolve()
    python = sys.executable
    while args:
        flag = args.pop(0)
        if flag == "--python":
            python = args.pop(0)
        else:
            raise SystemExit(f"unknown argument: {flag}")

    work = Path(tempfile.mkdtemp(prefix="tb-python-env-"))
    try:
        failures = check_guard(root, python, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if failures:
        raise SystemExit("python test-environment contract failed:\n" +
                         "\n".join(failures))
    print("[TB-PYTHON-ENV] python test-environment contract passed")


if __name__ == "__main__":
    main()
