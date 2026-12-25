#!/usr/bin/env python3
"""Check ORBIT's installer on this very machine and write down what was seen.

    python scripts/orbit/native_check.py [--report FILE] [--tests-only]

One command for Windows, macOS and Linux with Python 3.12 or newer. It installs ORBIT's core with its real packages,
verifies it, asks the doctor, removes it and runs the installer's own tests. Everything happens in one private
temporary directory that is removed afterwards; the system's Python and ORBIT's usual place are not touched. The network
is used for the package index only, and every file is checked by hash.

``--tests-only`` leaves out the installation of the core, which needs ORBIT's source and builds it. The tests use small
packages they make themselves, so they also run from a directory that holds only the installer.

The report says which machine it was, and whether an emulator or a translation layer was noticed: such a run is no
evidence for the real machine. Names of the user, the home and the temporary directory are taken out of it.
Exit code: 0 everything passed, 1 something failed, 2 it could not run.
"""

from __future__ import annotations

import argparse
import ast
import ctypes
import getpass
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "orbit-native-check/v1"
TOOLS = ROOT / "scripts" / "orbit" / "native-check-requirements.txt"
SCRIPT = ROOT / "scripts" / "orbit" / "environments.py"
TESTS = "tests/test_s20_environment_provisioning.py"
STEPS = 1800  # seconds for one step


def first_line(*command):
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip().split("\n")[0]


def native_machine():
    """The processor of the machine itself, where the system tells it apart from the one this Python was built for."""
    if sys.platform == "darwin":
        return "arm64" if first_line("sysctl", "-n", "hw.optional.arm64") == "1" else "x86_64"
    if sys.platform == "win32":
        process, native = ctypes.c_ushort(), ctypes.c_ushort()
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        if kernel.IsWow64Process2(ctypes.c_void_p(kernel.GetCurrentProcess()), ctypes.byref(process),
                                  ctypes.byref(native)):
            return {0x8664: "AMD64", 0xAA64: "ARM64", 0x014C: "x86"}.get(native.value, hex(native.value))
    return platform.machine()


def not_real():
    """What was noticed of an emulator or a translation layer. An empty list is no proof that there is none."""
    seen = []
    if sys.platform == "win32" and hasattr(ctypes.WinDLL("ntdll"), "wine_get_version"):
        seen.append("Wine")
    if native_machine().lower() != platform.machine().lower():
        seen.append(f"a {platform.machine()} Python on a {native_machine()} machine")
    if sys.platform == "linux":
        told = ""
        for place in ("/proc/cpuinfo", "/sys/class/dmi/id/sys_vendor", "/sys/class/dmi/id/product_name",
                      "/proc/device-tree/model", "/proc/device-tree/compatible"):
            try:
                told += Path(place).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        # QEMU also runs real machines (KVM), so this asks to be looked at; it does not decide
        if re.search(r"qemu|tcg|dummy-virt", told, re.I):
            seen.append("QEMU (emulated, or a virtual machine on a real processor of this kind)")
    return seen


def cleaner(*places):
    """Takes out of a text what names the user or their directories."""
    names = [(str(place), "<private>") for place in places] + [(str(Path.home()), "<home>")]
    names += [(name.replace("\\", other), instead) for name, instead in names if "\\" in name
              for other in ("\\\\", "/")]
    try:
        user = getpass.getuser()
    except (OSError, KeyError, ImportError):
        user = ""
    names.sort(key=lambda item: -len(item[0]))

    def clean(text):
        for name, instead in names:
            text = re.sub(re.escape(name), lambda _, new=instead: new, text, flags=re.I)
        if not user or user == "root":
            return text
        # a short one is part of many words, so it is taken out only where it stands alone
        own = re.escape(user) if len(user) > 2 else rf"(?<![^\W_]){re.escape(user)}(?![^\W_])"
        return re.sub(own, "<user>", text, flags=re.I)
    return clean


def tests_of(report, clean):
    """What the tests' own report says, with the end of the reason of every one that did not pass."""
    counts, notes, seen = {"passed": 0, "failed": 0, "skipped": 0}, [], set()
    for case in ElementTree.parse(report).iter("testcase"):
        bad = next((item for item in case if item.tag in ("failure", "error", "skipped")), None)
        kind = "passed" if bad is None else "skipped" if bad.tag == "skipped" else "failed"
        counts[kind] += 1
        seen.add((case.get("name") or "").partition("[")[0])
        if bad is not None:
            notes.append({"test": case.get("name"), "result": kind,
                          "reason": clean(bad.get("message") or bad.text or "")[-600:]})  # a cut name is not found
    written = {item.name for item in ast.walk(ast.parse((ROOT / TESTS).read_text(encoding="utf-8")))
               if isinstance(item, ast.FunctionDef) and item.name.startswith("test_")}
    return {**counts, "not_run": sorted(written - seen), "not_passed": notes}


def check(work, clean, tests_only=False):
    steps = []
    bin_ = work / "tools" / ("Scripts" if os.name == "nt" else "bin")
    python = bin_ / ("python.exe" if os.name == "nt" else "python")
    environment = {**os.environ, "PATH": os.pathsep.join([str(bin_), os.environ.get("PATH", "")]),
                   "PYTHONUTF8": "1", "TMP": str(work), "TEMP": str(work), "TMPDIR": str(work)}
    for name in [name for name in environment if name.upper().startswith("PYTEST_")
                 or name.upper() in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")]:
        del environment[name]

    def step(name, *command):
        print(f"ORBIT check | {name} ...", flush=True)
        begun = time.monotonic()
        try:
            done = subprocess.run([str(item) for item in command], cwd=ROOT, env=environment, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=STEPS, check=False)
            code, said = done.returncode, done.stdout + done.stderr
        except subprocess.TimeoutExpired:
            code, said = None, f"stopped after {STEPS} seconds"
        except OSError as exc:
            code, said = None, str(exc)
        steps.append({"step": name, "ok": code == 0, "exit_code": code,
                      "seconds": round(time.monotonic() - begun, 1), "said": "" if code == 0 else clean(said)[-3000:]})
        return code == 0

    root = work / "orbit"
    tools = step("the tools", sys.executable, "-m", "venv", work / "tools") and step(
        "the tools' packages", python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
        "--only-binary", ":all:", "--require-hashes", "-r", TOOLS)
    if not tools:
        return steps, None
    if not tests_only and step("install the core", python, SCRIPT, "install", "--root", root, "--profiles", "core"):
        step("install it again, which changes nothing", python, SCRIPT, "install", "--root", root, "--profiles", "core")
        step("verify it", python, SCRIPT, "verify", "--root", root)
        inside = first_line(str(python), str(SCRIPT), "path", "--root", str(root))
        step("ask the doctor", inside, "-I", "-m", "agentorg.cli", "doctor", "--profiles", "core")
    report = work / "tests.xml"
    step("the installer's tests", python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--timeout", "600",
         f"--junitxml={report}", TESTS)
    return steps, tests_of(report, clean) if report.is_file() else None


def commit():
    if first_line("git", "-C", str(ROOT), "rev-parse", "--show-prefix"):
        return None  # a repository around this directory is not this one
    return first_line("git", "-C", str(ROOT), "rev-parse", "HEAD") or None


def modified():
    """Whether tracked files differ from that commit."""
    return bool(first_line("git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check ORBIT's installer on this very machine.")
    parser.add_argument("--report", type=Path, default=Path("orbit-native-check.json"))
    parser.add_argument("--tests-only", action="store_true", help="do not install ORBIT's core")
    options = parser.parse_args(argv)
    if sys.version_info < (3, 12):  # noqa: UP036 - whoever starts this may have an older one
        print("ORBIT check | Python 3.12 or newer is needed", file=sys.stderr)
        return 2
    for needed in (SCRIPT, TOOLS, ROOT / TESTS):
        if not needed.is_file():
            print(f"ORBIT check | {needed.name} is missing: run this from a checkout of ORBIT", file=sys.stderr)
            return 2
    work = Path(tempfile.mkdtemp(prefix="orbit-check-")).resolve()
    clean = cleaner(work, ROOT)
    try:
        steps, tests = check(work, clean, options.tests_only)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    passed = bool(all(item["ok"] for item in steps) and tests and tests["passed"] and not tests["failed"]
                  and not tests["not_run"])
    scope, at = "the installer's tests only" if options.tests_only else "the core and the installer's tests", commit()
    result = {
        "schema": SCHEMA, "passed": passed, "scope": scope, "system": platform.system(), "release": platform.release(),
        "version": platform.version(), "machine": native_machine(), "python": platform.python_version(),
        "python_machine": platform.machine(), "not_real": not_real(), "commit": at,
        "modified": modified() if at else None,
        "core_installed": any(item["step"] == "install the core" and item["ok"] for item in steps),
        "installer_sha256": hashlib.sha256(SCRIPT.read_bytes()).hexdigest(),
        "tests_sha256": hashlib.sha256((ROOT / TESTS).read_bytes()).hexdigest(),
        "left_behind": work.exists(), "steps": steps, "tests": tests}
    options.report.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    counts = "no tests ran" if tests is None else ", ".join(f"{tests[kind]} {kind}" for kind in
                                                            ("passed", "failed", "skipped"))
    print(f"ORBIT check | {'PASSED' if passed else 'FAILED'} on {result['system']} {result['machine']}, {scope}: "
          f"{counts}")
    for item in result["not_real"]:
        print(f"ORBIT check | noticed: {item}")
    print(f"ORBIT check | report: {options.report}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
