"""S20: ``scripts/orbit/environments.py`` builds beside the active environment and activates only what passed.

Everything here is offline. The bundles hold tiny wheels written by this file; the ``agentorg`` wheel is a stand-in
whose diagnosis answers from a file, so each test decides what the new environment says about itself. The real
packages are exercised by the acceptance recipe in docs/development/ENVIRONMENTS.md.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import threading
import time
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "orbit" / "environments.py"
_SPEC = importlib.util.spec_from_file_location("s20_environments", SCRIPT)
environments = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(environments)

LEVELS = ("installed", "loadable", "runnable", "verified")
DOCTOR = '''
import hashlib, json, os, sys, time
from importlib import metadata
from pathlib import Path

HERE = Path(__file__).parent


def main():
    if "--version" in sys.argv:
        return 0
    behaviour = json.loads((HERE / "behaviour.json").read_text())
    if behaviour.get("marker"):
        Path(behaviour["marker"]).write_text("checking")
    time.sleep(behaviour.get("sleep", 0))
    if behaviour.get("crash"):
        sys.exit("the stand-in cannot start")
    names = sys.argv[1].split(",")
    levels = {name: {"state": "yes", "detail": "", "category": None} for name in LEVELS}
    levels.update(behaviour.get("levels", {}))
    rows = sorted(f"{item.metadata['Name']}=={item.version}" for item in metadata.distributions())
    print(json.dumps({"installation_sha256": hashlib.sha256("|".join(rows).encode()).hexdigest(),
                      "profiles": [{"id": name, **levels} for name in names]}))


main()
'''.replace("LEVELS", repr(LEVELS))


def wheel(directory: Path, name: str, version: str, files: dict[str, bytes], tag: str = "py3-none-any") -> Path:
    info = f"{name}-{version}.dist-info"
    files = {**files, f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode(),
             f"{info}/WHEEL": f"Wheel-Version: 1.0\nGenerator: s20\nRoot-Is-Purelib: true\nTag: {tag}\n".encode()}
    record = "".join(
        f"{path},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}\n"
        for path, data in files.items()) + f"{info}/RECORD,,\n"
    target = directory / f"{name}-{version}-{tag}.whl"
    with zipfile.ZipFile(target, "w") as archive:
        for path, data in {**files, f"{info}/RECORD": record.encode()}.items():
            archive.writestr(zipfile.ZipInfo(path, (2020, 1, 1, 0, 0, 0)), data)
    return target


def bundle(tmp_path: Path, version: str = "1.0", *, target: dict | None = None, tag: str = "py3-none-any",
           **behaviour) -> Path:
    directory = tmp_path / f"bundle-{len(list(tmp_path.glob('bundle-*')))}"
    wheels = directory / "wheels"
    wheels.mkdir(parents=True)
    wheel(wheels, "s20dep", version, {"s20dep.py": f"VERSION = {version!r}\n".encode()}, tag)
    wheel(wheels, "agentorg", "0.1.0", {
        "agentorg/__init__.py": b"", "agentorg/install_profiles/__init__.py": b"",
        "agentorg/install_profiles/__main__.py": DOCTOR.encode(),
        "agentorg/install_profiles/behaviour.json": json.dumps(behaviour).encode()})
    listed = {path.name: {"sha256": environments.sha256_file(path), "size": path.stat().st_size}
              for path in sorted(wheels.iterdir())}
    (directory / "requirements.txt").write_text("".join(
        f"{name.split('-')[0]}=={name.split('-')[1]} \\\n    --hash=sha256:{entry['sha256']}\n"
        for name, entry in listed.items()), encoding="utf-8")
    shutil.copyfile(ROOT / environments.MANIFEST, directory / "profiles.json")
    found = environments.inspect_python(sys.executable)
    environments.write_json(directory / "bundle.json", {
        "schema": environments.BUNDLE_SCHEMA, "profiles": ["core"], "slot": "runtime", "extras": [],
        "target": target or environments.target_of(found), "lock_sha256": "0" * 64,
        "requirements_sha256": environments.sha256_file(directory / "requirements.txt"),
        "profiles_sha256": environments.sha256_file(directory / "profiles.json"),
        "project": {"wheel": "agentorg", "sha256": "0" * 64, "commit": None, "dirty": None}, "wheels": listed})
    return directory


@pytest.fixture
def root(tmp_path):
    return tmp_path / "root"


def command(root: Path, name: str, *arguments: object) -> list[str]:
    return [sys.executable, "-I", str(SCRIPT), name, "--root", str(root), *map(str, arguments)]


def run(root: Path, name: str, *arguments: object, code: int = 0):
    done = subprocess.run(command(root, name, *arguments), capture_output=True, text=True, errors="replace",
                          timeout=300, check=False)
    assert done.returncode == code, done.stderr
    return done.stderr if code else (done.stdout.strip() if name == "path" else json.loads(done.stdout))


def install(root: Path, source: Path, *arguments: object, code: int = 0):
    return run(root, "install", "--bundle", source, *arguments, code=code)


def dependency(root: Path) -> str:
    return subprocess.run([run(root, "path"), "-I", "-c", "import s20dep; print(s20dep.VERSION)"],
                          capture_output=True, text=True, check=True).stdout.strip()


def names(root: Path) -> list[str]:
    return sorted(path.name for path in (root / "envs").iterdir())


# -- the ordinary life of an environment ------------------------------------------------------------------------


def test_install_upgrade_reuse_and_rollback(tmp_path, root):
    first = install(root, bundle(tmp_path, "1.0"))
    assert (first["downloaded_bytes"], first["reused"], dependency(root)) == (0, False, "1.0")
    newer = bundle(tmp_path, "2.0")
    second = install(root, newer)
    assert dependency(root) == "2.0" and second["active"] != first["active"]
    assert install(root, newer)["reused"] is True and len(names(root)) == 2
    assert run(root, "rollback")["left"] == second["active"]
    assert dependency(root) == "1.0"
    assert "no earlier" in run(root, "rollback", code=2)
    assert dependency(root) == "1.0"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")
def test_uv_and_pip_install_the_same_packages(tmp_path, root):
    source = bundle(tmp_path)
    install(root, source, "--installer", "pip")
    by_pip = json.loads((root / "envs" / names(root)[0] / environments.RECORD).read_text())
    other = tmp_path / "other"
    install(other, source, "--installer", "uv", "--any-uv")
    by_uv = json.loads((other / "envs" / names(other)[0] / environments.RECORD).read_text())
    assert by_pip["installer"].startswith("pip ") and by_uv["installer"].startswith("uv ")
    assert (by_pip["packages"], by_pip["identity"]) == (by_uv["packages"], by_uv["identity"])


def test_without_uv_the_fallback_installs(tmp_path, root, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # no uv, no git
    assert install(root, bundle(tmp_path), "--installer", "auto")["installer"].startswith("pip ")


def test_a_missing_service_is_told_and_does_not_stop_the_installation(tmp_path, root):
    blocked = {"runnable": {"state": "blocked", "detail": "no server", "category": "missing_service"}}
    source = bundle(tmp_path, levels=blocked)
    done = subprocess.run(command(root, "install", "--bundle", source),
                          capture_output=True, text=True, errors="replace",
                          timeout=300, check=False)
    assert done.returncode == 0 and "[missing_service] no server" in done.stderr


# -- nothing reaches the active environment before it passed ------------------------------------------------------


@pytest.mark.parametrize("level", LEVELS)
def test_an_environment_that_fails_a_level_is_not_activated(tmp_path, root, level):
    install(root, bundle(tmp_path, "1.0"))
    before = (root / "active.json").read_bytes(), names(root)
    bad = bundle(tmp_path, "2.0", levels={level: {"state": "no", "detail": "broken", "category": "damaged"}})
    assert f"[damaged] core is not {level}" in install(root, bad, code=3)
    assert ((root / "active.json").read_bytes(), names(root)) == before
    assert dependency(root) == "1.0"


def test_an_environment_that_cannot_start_is_not_activated(tmp_path, root):
    install(root, bundle(tmp_path, "1.0"))
    assert "the stand-in cannot start" in install(root, bundle(tmp_path, "2.0", crash=True), code=3)
    assert dependency(root) == "1.0" and len(names(root)) == 1


def test_a_damaged_replaced_missing_or_extra_wheel_is_refused_before_anything_is_built(tmp_path, root):
    source = bundle(tmp_path)
    (path,) = (source / "wheels").glob("s20dep-*")
    good = path.read_bytes()
    path.write_bytes(good[:-1])
    assert "[damaged]" in install(root, source, code=3)
    path.unlink()
    wheel(source / "wheels", "s20dep", "1.0", {"s20dep.py": b"VERSION = 'evil'\n"})  # a valid wheel, not the locked one
    assert "[damaged]" in install(root, source, code=3)
    path.unlink()
    assert "[missing_package]" in install(root, source, code=3)
    path.write_bytes(good)
    wheel(source / "wheels", "unlisted", "1.0", {"unlisted.py": b""})
    assert "[damaged]" in install(root, source, code=3)
    assert names(root) == [] and not (root / "active.json").exists()


def test_a_bundle_whose_own_records_were_edited_is_refused(tmp_path, root):
    source = bundle(tmp_path)
    digest = environments.sha256_file(source / "bundle.json")
    (source / "requirements.txt").write_text((source / "requirements.txt").read_text() + "\n")
    assert "[damaged] requirements.txt" in install(root, source, code=3)
    # everything rewritten consistently: only the digest the maker printed shows it
    described = json.loads((source / "bundle.json").read_text())
    described["requirements_sha256"] = environments.sha256_file(source / "requirements.txt")
    environments.write_json(source / "bundle.json", described)
    assert "--expect-bundle" in install(root, source, "--expect-bundle", digest, code=3)


def test_a_bundle_for_another_python_or_machine_is_refused(tmp_path, root):
    own = environments.target_of(environments.inspect_python(sys.executable))
    assert "[incompatible_python]" in install(root, bundle(tmp_path, target={**own, "minor": "3.99"}), code=3)
    assert "[incompatible_abi]" in install(root, bundle(tmp_path, target={**own, "machine": "sparc64"}), code=3)
    # the description says this machine, and the wheel inside is for another: the installer refuses it
    foreign = bundle(tmp_path, tag="cp312-cp312-win_arm64" if os.name != "nt" else "cp312-cp312-linux_riscv64")
    assert "[incompatible_abi]" in install(root, foreign, code=3)
    assert "[incompatible_abi]" in install(root, foreign, "--installer", "pip", code=3)
    assert names(root) == []


def test_an_older_python_is_refused_with_the_way_forward():
    document = json.loads((ROOT / environments.MANIFEST).read_text())
    old = {"minor": "3.11", "version": "3.11.9", "executable": "py", "implementation": "cpython", "bits": 64}
    with pytest.raises(environments.Refused, match="--python") as refused:
        environments.check_python(old, document)
    assert refused.value.category == "incompatible_python"
    with pytest.raises(environments.Refused, match="32-bit"):
        environments.check_python({**old, "minor": "3.12", "bits": 32}, document)


def test_too_little_disk_is_refused_before_anything_is_written(tmp_path):
    usage = type("Usage", (), {"free": 10})
    with pytest.raises(environments.Refused, match="Nothing was changed") as refused:
        environments.check_disk(tmp_path, 11, lambda path: usage)
    assert refused.value.category == "insufficient_disk"
    environments.check_disk(tmp_path, 10, lambda path: usage)


# -- interruption and concurrency -------------------------------------------------------------------------------


def _until(path: Path, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 120
    while not path.exists():
        assert process.poll() is None and time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGKILL"])
def test_an_interrupted_installation_leaves_the_active_environment_and_is_cleaned_up(tmp_path, root, name):
    number = getattr(signal, name)  # Windows has no SIGKILL
    install(root, bundle(tmp_path, "1.0"))
    started = tmp_path / "started"
    slow = bundle(tmp_path, "2.0", sleep=40 if number == signal.SIGTERM else 20, marker=str(started))
    process = subprocess.Popen(command(root, "install", "--bundle", slow),
                               stderr=subprocess.PIPE, text=True)
    _until(started, process)
    process.send_signal(number)
    sent = time.monotonic()
    process.communicate(timeout=60)
    assert time.monotonic() - sent < 20  # it ends its child, it does not wait for it
    assert process.returncode == (130 if number == signal.SIGTERM else -signal.SIGKILL)
    assert dependency(root) == "1.0"
    assert len(names(root)) == (1 if number == signal.SIGTERM else 2)
    assert [item["complete"] for item in run(root, "status")["environments"]].count(True) == 1
    if number == signal.SIGKILL:  # what the killed command had running still works in the directory
        assert "[busy]" in install(root, bundle(tmp_path, "3.0"), "--wait", "0.2", code=3)
    install(root, bundle(tmp_path, "3.0"))  # the next command removes what the killed one left
    assert dependency(root) == "3.0" and len(names(root)) == 2 and list((root / "work").iterdir()) == []


def test_two_requests_at_once_build_one_environment(tmp_path, root):
    source, results = bundle(tmp_path, sleep=1), []
    threads = [threading.Thread(target=lambda: results.append(install(root, source))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(item["reused"] for item in results) == [False, True]
    assert len(names(root)) == 1 and results[0]["active"] == results[1]["active"]


def test_the_first_commands_at_a_new_root_do_not_refuse_each_other(tmp_path):
    source = bundle(tmp_path)
    for number in range(4):
        root = tmp_path / f"new-{number}"
        children = [subprocess.Popen(command(root, "install", "--bundle", source), stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True) for _ in range(6)]
        ended = [(child.communicate(timeout=900)[1], child.returncode) for child in children]
        assert not [said for said, code in ended if code]
        assert len(names(root)) == 1


def test_a_first_command_waits_only_until_the_root_is_made(tmp_path, monkeypatch):
    """The one that made it may go on to install for longer than the making of a root may take."""
    root, clock, pauses = tmp_path / "root", [0.0], []
    root.mkdir(mode=0o755)
    monkeypatch.setattr(environments.time, "monotonic", lambda: clock[0])

    def pause(seconds):
        pauses.append(seconds)
        clock[0] += 40
        environments.write_json(root / "root.json", {"schema": environments.ROOT_SCHEMA})

    monkeypatch.setattr(environments.time, "sleep", pause)
    with environments.locked(root, 0, new=True):
        handles = list(environments._held)
        assert environments.open_root(root, create=True) == root
        assert environments._held == handles
    assert len(pauses) == 1


def test_a_root_whose_first_command_was_killed_is_usable(tmp_path, root):
    root.mkdir()
    (root / ".root.json.abc").write_text("{")
    (root / "lock").write_text("")
    install(root, bundle(tmp_path))
    assert dependency(root) == "1.0" and not list(root.glob(".root.json.*"))


def test_a_busy_root_is_refused_after_the_given_wait(tmp_path, root):
    install(root, bundle(tmp_path))
    with environments.locked(root, 0):
        assert "[busy]" in run(root, "verify", "--wait", "0.2", code=3)


# -- what the command may touch ---------------------------------------------------------------------------------


def test_a_directory_with_other_files_is_never_taken_over(tmp_path):
    taken = tmp_path / "project"
    taken.mkdir()
    (taken / "work.txt").write_text("mine")
    assert "[policy]" in install(taken, bundle(tmp_path), code=3)
    assert [path.name for path in taken.iterdir()] == ["work.txt"]
    assert "[policy]" in install(taken / "work.txt", bundle(tmp_path), code=3)


def test_a_root_that_another_command_makes_meanwhile_is_no_foreign_directory(tmp_path, root, monkeypatch):
    install(root, bundle(tmp_path))
    (root / "root.json").rename(tmp_path / "later")

    def look(_root):
        (tmp_path / "later").rename(root / "root.json")
        return True

    monkeypatch.setattr(environments, "holds_other_files", look)
    assert environments.open_root(root, create=True) == root.resolve()


def test_prune_removes_only_unreferenced_environments_and_only_when_asked(tmp_path, root):
    install(root, bundle(tmp_path, "1.0"))
    left = install(root, bundle(tmp_path, "2.0"))["active"]
    run(root, "rollback")
    (root / "envs" / "notes").mkdir()  # not a name this command gives
    assert run(root, "prune") == {"would_remove": [left]} and left in names(root)
    assert run(root, "prune", "--yes") == {"removed": [left]}
    assert "notes" in names(root) and dependency(root) == "1.0"


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need a privilege on Windows")
def test_removal_does_not_follow_a_link_out_of_the_root(tmp_path, root):
    install(root, bundle(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "envs" / "0123456789abcdef-1").symlink_to(outside, target_is_directory=True)
    with pytest.raises(environments.Refused):
        environments.remove_owned(root / "envs" / "0123456789abcdef-1", root)
    with pytest.raises(environments.Refused):
        environments.remove_owned(outside, root)
    assert outside.is_dir()


def test_remove_uninstalls_everything_it_made_and_only_when_asked(tmp_path, root):
    first = install(root, bundle(tmp_path, "1.0"))["active"]
    second = install(root, bundle(tmp_path, "2.0"))["active"]
    found = environments.inspect_python(sys.executable)
    store = root / "wheels" / environments.target_name(environments.target_of(found))
    store.mkdir()  # what 'fetch' fills
    shutil.copy(next((tmp_path / "bundle-0" / "wheels").glob("s20dep*")), store)
    listed = run(root, "remove")["would_remove"]
    assert listed["wheels"] == 1 and listed["environments"] == sorted([first, second]) and dependency(root) == "2.0"
    assert run(root, "remove", "--yes") == {"root": str(root), "removed": listed, "left": []}
    assert not root.exists()
    assert "[usage]" in run(root, "status", code=2)
    install(root, bundle(tmp_path, "3.0"))  # and a new installation starts clean
    assert dependency(root) == "3.0" and len(names(root)) == 1


def test_remove_leaves_what_it_did_not_make(tmp_path, root):
    install(root, bundle(tmp_path))
    (root / "envs" / "notes").mkdir()
    (root / "mine.txt").write_text("mine")
    assert run(root, "remove", "--yes")["left"] == ["envs", "mine.txt"]
    assert names(root) == ["notes"] and (root / "mine.txt").read_text() == "mine"


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need a privilege on Windows")
def test_remove_finishes_beside_a_link_and_leaves_it(tmp_path, root):
    install(root, bundle(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mine.txt").write_text("mine")
    (root / "work" / "link").symlink_to(outside, target_is_directory=True)
    assert run(root, "remove", "--yes")["left"] == ["work"]
    assert (outside / "mine.txt").exists() and not (root / "root.json").exists()
    assert [item.name for item in (root / "work").iterdir()] == ["link"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can tell who uses an environment")
def test_remove_refuses_while_a_process_runs_from_an_environment(tmp_path, root):
    install(root, bundle(tmp_path))
    user = subprocess.Popen([run(root, "path"), "-I", "-c", "import time; print(1, flush=True); time.sleep(60)"],
                            stdout=subprocess.PIPE)
    try:
        assert user.stdout.readline()
        assert str(user.pid) in run(root, "remove", "--yes", code=3) and dependency(root) == "1.0"
    finally:
        user.kill()
        user.communicate()
    assert run(root, "remove", "--yes")["left"] == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can tell who uses an environment")
@pytest.mark.parametrize("way", ["on the PATH", "relative", "through a link", "on the PATH through a link"])
def test_remove_sees_a_process_that_was_not_started_by_its_full_path(tmp_path, root, way):
    install(root, bundle(tmp_path))
    python = Path(run(root, "path"))
    code = ["-I", "-c", "import time; print(1, flush=True); time.sleep(60)"]
    if way == "relative":
        options = {"args": ["bin/python", *code], "cwd": python.parents[1]}
    elif way == "through a link":
        (tmp_path / "link").symlink_to(root, target_is_directory=True)
        options = {"args": [str(tmp_path / "link" / python.relative_to(root)), *code]}
    else:
        place = python.parent
        if way.endswith("link"):
            (tmp_path / "link").symlink_to(root, target_is_directory=True)
            place = tmp_path / "link" / place.relative_to(root)
        options = {"args": ["python", *code], "executable": str(python),
                   "env": {**os.environ, "PATH": f"{place}:{os.environ['PATH']}"}}
    with subprocess.Popen(stdout=subprocess.PIPE, **options) as user:
        try:
            assert user.stdout.readline()
            assert str(user.pid) in run(root, "remove", "--yes", code=3) and dependency(root) == "1.0"
        finally:
            user.kill()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can tell who uses an environment")
@pytest.mark.parametrize("way", ["hidden, with a compiled module", "started by a shell, then moved"])
def test_a_process_that_hides_how_it_was_started_is_seen(tmp_path, root, way):
    install(root, bundle(tmp_path))
    python = Path(run(root, "path"))
    code = "import os, time; os.chdir('/'); print(1, flush=True); time.sleep(60)"
    options = {"args": ["bin/python", "-I", "-c", code], "cwd": python.parents[1],
               "env": {**os.environ, "PWD": str(python.parents[1])}}
    if way.startswith("hidden"):
        import _ctypes

        # some Pythons have this one built in, and other modules as files
        others = sorted(Path(sysconfig.get_path("stdlib"), "lib-dynload").glob("*.so"))
        modules = [getattr(_ctypes, "__file__", None), *others]
        compiled = next(filter(None, modules), None)
        if not compiled:
            pytest.skip("this Python has no compiled module to copy")
        (site,) = python.parents[1].glob("lib/python*/site-packages")
        module = shutil.copy(compiled, site)
        code = f"import ctypes; ctypes.CDLL({str(module)!r}); {code}"
        options = {"args": ["renamed", "-I", "-c", code], "executable": str(python)}
    with subprocess.Popen(stdout=subprocess.PIPE, **options) as user:
        try:
            assert user.stdout.readline()
            assert environments.users_of(root / "envs") == [user.pid]
        finally:
            user.kill()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can tell who uses an environment")
@pytest.mark.parametrize(("options", "script"), [([], "bin/tool"), ([], "tool"), (["-e"], "./tool"),
                                                   (["-u", "-o", "noglob"], "tool")])
def test_a_relative_script_belongs_to_the_directory_of_its_process(tmp_path, root, monkeypatch, options, script):
    """Not to the directory of the command that checks."""
    install(root, bundle(tmp_path))
    inside, elsewhere = Path(run(root, "path")).parents[1], tmp_path / "elsewhere"
    users = []
    for place in (inside, elsewhere):
        (place / "bin").mkdir(parents=True, exist_ok=True)
        name = script if place == inside else f"{script}-other"
        (place / name).write_text("echo 1; read line\n")
        # the PWD of the second one is out of date: whoever started it did not change it
        users.append(subprocess.Popen(["sh", *options, name], cwd=place, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      env={**os.environ, "PWD": str(inside)}))
    monkeypatch.chdir(inside)
    try:
        assert all(user.stdout.readline() for user in users)
        # this process moved there itself: it looks like a user if it was started by a relative path
        assert set(environments.users_of(root / "envs")) - {os.getpid()} == {users[0].pid}
    finally:
        for user in users:
            user.communicate()


@pytest.mark.parametrize(("arguments", "script"), [
    ("-W ignore t.py x", "t.py"), ("-X dev -I t.py", "t.py"), ("-Xcpu_count=2 t.py", "t.py"), ("-eo pipefail t", "t"),
    ("+o posix t", "t"), ("-O t.py", "t.py"), ("-IO t.py", "t.py"), ("+e t", "t"), ("--rcfile f t", "t"), ("-- t", "t"),
    ("--check-hash-based-pycs always t.py", "t.py"),
    ("-c envs/x", None), ("-ec envs/x", None), ("-Ic envs/x", None),
    ("-i", None), ("", None)])
def test_the_script_is_found_after_options_and_their_values(arguments, script):
    found = environments.script_of([word.encode() for word in arguments.split()])
    assert found == ([script.encode()] if script else [])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can tell who uses an environment")
@pytest.mark.parametrize("options", ["-O", "-OO", "-BO", "-W ignore", "-X utf8", "--check-hash-based-pycs always",
                                     "-O -W ignore", "-O -X dev"])
@pytest.mark.parametrize("whole", [True, False])
def test_a_script_run_by_a_python_from_elsewhere_is_seen(tmp_path, options, whole):
    inside = tmp_path / "envs" / "x"
    inside.mkdir(parents=True)
    (inside / "t.py").write_text("print(1, flush=True); input()\n")
    script = str(inside / "t.py") if whole else "t.py"
    with subprocess.Popen([sys.executable, *options.split(), script], cwd=inside, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as user:
        try:
            assert user.stdout.readline()
            assert environments.users_of(tmp_path / "envs") == [user.pid]
        finally:
            user.kill()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can tell who uses an environment")
def test_a_shell_that_used_the_environment_before_does_not_block_its_removal(tmp_path, root):
    install(root, bundle(tmp_path))
    line = f"{shlex.quote(run(root, 'path'))} -c 1; {shlex.join(map(str, command(root, 'remove', '--yes')))}; exit $?"
    done = subprocess.run(["sh", "-c", line], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr
    assert not root.exists()


def test_the_directories_are_there_under_the_lock(tmp_path, root):
    """The root can be removed and made again between a command's look at it and its lock."""
    install(root, bundle(tmp_path))
    (root / "work").rmdir()
    with environments.locked(root, 0):
        assert (root / "work").is_dir()


@pytest.mark.parametrize("gone", ["wheels", "root.json", "active.json"])
def test_a_removal_beside_the_check_of_the_owner_is_told(tmp_path, root, monkeypatch, gone):
    install(root, bundle(tmp_path))
    real = environments.check_owner

    def check(path):
        if path == root / gone:
            shutil.rmtree(root)
        real(path)

    monkeypatch.setattr(environments, "check_owner", check)
    with pytest.raises(environments.Refused, match="were removed"):
        environments.open_root(root)


def test_a_root_removed_before_its_mark_is_read_is_told(tmp_path, root, monkeypatch):
    install(root, bundle(tmp_path))
    real = environments.read_json

    def read(path, *arguments):
        shutil.rmtree(root)
        return real(path, *arguments)

    monkeypatch.setattr(environments, "read_json", read)
    with pytest.raises(environments.Refused, match="were removed"):
        environments.open_root(root)


def test_what_other_commands_leave_for_a_moment_is_not_somebody_elses(root, monkeypatch):
    (root / "envs" / "x").mkdir(parents=True)
    monkeypatch.setattr(environments.time, "sleep", lambda _: shutil.rmtree(root / "envs", ignore_errors=True))
    assert environments.open_root(root, create=True) == root
    assert (root / "root.json").is_file()


@pytest.mark.parametrize(("create", "moment"), [(True, "looking"), (False, "looking"), (True, "making")])
def test_a_mark_of_somebody_else_that_comes_meanwhile_is_read(root, monkeypatch, create, moment):
    root.mkdir()
    (root / "thesis.txt").write_text("theirs", encoding="utf-8")
    mark = lambda *_: (root / "root.json").write_text('{"name": "theirs"}', encoding="utf-8")  # noqa: E731
    if moment == "looking":
        monkeypatch.setattr(environments.time, "sleep", mark)
    else:
        (root / "thesis.txt").unlink()
        monkeypatch.setattr(environments, "locked", lambda *_, **__: contextlib.nullcontext(mark()))
    before = sorted(path.name for path in root.iterdir())
    with pytest.raises(environments.Refused, match="is not a"):
        environments.open_root(root, create=create)
    assert sorted(path.name for path in root.iterdir()) == sorted([*before, "root.json"])
    assert json.loads((root / "root.json").read_text(encoding="utf-8")) == {"name": "theirs"}


def test_a_place_where_nothing_can_be_made_is_told(monkeypatch, root):
    def missing(path, **_):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))  # /proc/x, a missing drive

    monkeypatch.setattr(Path, "mkdir", missing)
    with pytest.raises(environments.Refused, match="cannot be made") as refused:
        environments.open_root(root, create=True)
    assert refused.value.category == "policy"


def test_the_word_after_a_shells_or_pythons_o_may_be_the_script():
    assert environments.script_of([b"-O", b"extglob", b"t"]) == [b"extglob", b"t"]


def test_nothing_is_written_when_another_command_had_the_lock(root, monkeypatch):
    """It had made the root, and a removal came between."""
    monkeypatch.setattr(environments, "locked", lambda *_, **__: contextlib.nullcontext(False))
    with pytest.raises(environments.Refused, match="were removed"):
        environments.open_root(root, create=True)
    assert not list(root.iterdir())


@pytest.mark.parametrize("left", [True, False])
def test_a_directory_that_vanishes_or_is_a_file_is_told(tmp_path, root, monkeypatch, left):
    install(root, bundle(tmp_path))
    (root / "work").rmdir()
    if left:
        (root / "work").write_text("mine")
    else:
        def gone(path, **_):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(path))  # as when it goes just then

        monkeypatch.setattr(Path, "mkdir", gone)
        shutil.rmtree(root / "envs")
    with pytest.raises(environments.Refused, match="not a directory" if left else "were removed"):
        environments.open_root(root)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can tell who uses an environment")
def test_prune_leaves_an_environment_in_use(tmp_path, root):
    install(root, bundle(tmp_path, "1.0"))
    left = install(root, bundle(tmp_path, "2.0"))["active"]
    with subprocess.Popen([run(root, "path"), "-I", "-c", "import time; print(1, flush=True); time.sleep(60)"],
                          stdout=subprocess.PIPE) as user:
        try:
            assert user.stdout.readline()
            run(root, "rollback")
            assert run(root, "prune", "--yes") == {"removed": []} and left in names(root)
        finally:
            user.kill()
    assert run(root, "prune", "--yes") == {"removed": [left]}


def test_a_new_root_is_marked_only_under_the_lock(root, monkeypatch):
    real, held = environments.write_json, []

    def write(path, value):
        held.append(bool(environments._held))
        real(path, value)

    monkeypatch.setattr(environments, "write_json", write)
    environments.open_root(root, create=True)
    assert held == [True]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_nobody_else_may_write_to_what_a_careless_caller_installs(tmp_path, root):
    done = subprocess.run(command(root, "install", "--bundle", bundle(tmp_path)), capture_output=True, text=True,
                          check=False, umask=0)
    assert done.returncode == 0, done.stderr
    open_to_all = [path for path in root.rglob("*") if not path.is_symlink() and path.stat().st_mode & 0o022]
    assert [path for path in open_to_all if path.name != ".lock"] == []  # uv's own lock file, which stays empty


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_scripts_of_a_python_that_all_may_write_to_are_closed_to_others(tmp_path, root, monkeypatch):
    """Seen on GitHub's Linux and macOS machines: venv gave 'activate' the permissions it has in their Python."""
    real, opened, modes = environments.call, [], []

    def call(command, category, what, *rest):
        answer = real(command, category, what, *rest)
        if what == "creating the environment":
            opened.extend(path for path in Path(command[-1]).rglob("*") if not path.is_symlink())
            modes.append(stat.S_IMODE(Path(command[-1]).stat().st_mode))
            for number, path in enumerate(opened):
                path.chmod((0o777, 0o775, 0o757)[number % 3])
        return answer

    monkeypatch.setattr(environments, "call", call)
    assert environments.main(["install", "--root", str(root), "--bundle", str(bundle(tmp_path))]) == 0
    assert any(path.name == "activate" for path in opened) and dependency(root) == "1.0"
    assert modes == [0o700]  # nobody else could reach them meanwhile
    assert [stat.S_IMODE(path.stat().st_mode) for path in (root / "envs").iterdir()] == [0o755]
    assert [path for path in root.rglob("*") if not path.is_symlink() and path.name != ".lock"
            and path.stat().st_mode & 0o022] == []


def test_an_environment_is_as_open_as_a_directory_beside_it(tmp_path, root):
    """On Windows a directory made with mode 0o700 is its owner's alone, whatever chmod says later."""
    def access(path):
        if os.name != "nt":
            return stat.S_IMODE(path.stat().st_mode)
        listed = subprocess.run(["icacls", str(path)], capture_output=True, text=True, errors="replace", check=True)
        return listed.stdout.replace(str(path), "").split()

    install(root, bundle(tmp_path, "1.0"))
    if os.name == "nt":  # pytest's own directories are closed to others; let the ordinary users in
        subprocess.run(["icacls", str(root / "envs"), "/grant", "*S-1-5-32-545:(OI)(CI)(RX)"], capture_output=True,
                       check=True)
    name = install(root, bundle(tmp_path, "2.0"))["active"]
    beside = root / "envs" / "beside"
    beside.mkdir()
    assert access(root / "envs" / name) == access(beside)
    (beside / "file").write_text("")
    if os.name == "nt":  # what is in it has inherited the same
        assert access(root / "envs" / name / environments.RECORD) == access(beside / "file")


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_an_environment_of_a_private_umask_stays_private(tmp_path, root):
    done = subprocess.run(command(root, "install", "--bundle", bundle(tmp_path)), capture_output=True, text=True,
                          check=False, umask=0o077)
    assert done.returncode == 0, done.stderr
    assert [stat.S_IMODE(path.stat().st_mode) for path in (root / "envs").iterdir()] == [0o700]


def test_an_installation_killed_at_its_very_end_is_cleaned_up(tmp_path, root):
    """It has its record already, and still the mark that it is not finished."""
    first = install(root, bundle(tmp_path, "1.0"))["active"]
    left = install(root, bundle(tmp_path, "2.0"))["active"]
    run(root, "rollback")
    (root / "envs" / left / environments.INCOMPLETE).write_text("")
    install(root, bundle(tmp_path, "3.0"))
    assert left not in names(root) and first in names(root)


def test_an_interruption_before_the_switch_does_not_claim_it(tmp_path, root, monkeypatch, capsys):
    first = install(root, bundle(tmp_path, "1.0"))["active"]
    real = environments.write_json

    def interrupted(path, value):
        if path.name == "active.json":
            raise environments.Interrupted
        real(path, value)

    monkeypatch.setattr(environments, "write_json", interrupted)
    arguments = ["install", "--root", str(root), "--bundle", str(bundle(tmp_path, "2.0"))]
    assert environments.main(arguments) == 130
    assert "INTERRUPTED: the active environment was not changed" in capsys.readouterr().err
    assert run(root, "status")["slots"]["runtime"]["current"] == first


def test_empty_directories_left_beside_a_removal_do_not_block_the_root(tmp_path, root):
    install(root, bundle(tmp_path))
    run(root, "remove", "--yes")
    for name in environments.DIRECTORIES:
        (root / name).mkdir(parents=True)
    assert "[usage]" in run(root, "status", code=2)
    (root / "work" / "mine.txt").write_text("mine")
    assert "[policy]" in install(root, bundle(tmp_path), code=3)
    (root / "work" / "mine.txt").unlink()
    install(root, bundle(tmp_path))
    assert dependency(root) == "1.0"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_a_left_directory_that_others_can_change_is_refused(root):
    (root / "envs").mkdir(parents=True)
    (root / "envs").chmod(0o777)
    with pytest.raises(environments.Refused, match="other users can write"):
        environments.open_root(root, create=True)


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete an open file")
def test_a_lock_on_a_deleted_file_is_not_enough(tmp_path, root, monkeypatch):
    """The file is deleted between opening and locking it, and another command holds the new one."""
    install(root, bundle(tmp_path))
    real, other = environments.lock_file, []

    def late(handle, take):
        if take and not other:
            (root / "lock").unlink()
            other.append((root / "lock").open("a+b"))
            real(other[0], True)
        return real(handle, take)

    monkeypatch.setattr(environments, "lock_file", late)
    with pytest.raises(environments.Refused, match="another command"), environments.locked(root, 0.3):
        pytest.fail("two commands write at once")
    other[0].close()
    with environments.locked(root, 1):
        pass


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete an open file")
def test_remove_deletes_the_lock_only_while_it_holds_it(tmp_path, root, monkeypatch):
    """As soon as it is released, the next command has its own."""
    install(root, bundle(tmp_path))
    real = environments.lock_file

    def released(handle, take):
        answer = real(handle, take)
        if not take:
            assert not (root / "lock").exists()
            (root / "lock").write_text("the next command's")
        return answer

    monkeypatch.setattr(environments, "lock_file", released)
    assert environments.main(["remove", "--root", str(root), "--yes"]) == 0
    assert (root / "lock").read_text() == "the next command's"


@pytest.mark.parametrize("number", [errno.ENOLCK, errno.EIO])
def test_a_file_system_without_locks_is_named(tmp_path, root, monkeypatch, number):
    """Not 'another command is changing it', after the whole time to wait."""
    install(root, bundle(tmp_path))

    def unsupported(*_):
        raise OSError(number, os.strerror(number))

    monkeypatch.setattr(environments, "_lock_file", unsupported)
    with pytest.raises(environments.Refused, match="cannot be locked") as refused, environments.locked(root, 60):
        pytest.fail("it went on without a lock")
    assert refused.value.category == "policy"


def test_any_other_answer_about_the_lock_means_busy(tmp_path, root, monkeypatch):
    install(root, bundle(tmp_path))

    def taken(*_):
        raise OSError(0, "Error")  # Wine

    monkeypatch.setattr(environments, "_lock_file", taken)
    with pytest.raises(environments.Refused, match="another command") as refused, environments.locked(root, 0):
        pytest.fail("it went on without the lock")
    assert refused.value.category == "busy"


def test_an_install_beside_the_end_of_a_removal_makes_the_root_again(tmp_path, root, monkeypatch):
    """'remove' deletes root.json last: what was there before is no sign of somebody else's files."""
    install(root, bundle(tmp_path))
    real, removed = Path.is_file, []

    def is_file(path):
        if path == root / "root.json" and not removed:
            removed.append(1)
            shutil.rmtree(root)
            root.mkdir()
            return False
        return real(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert environments.open_root(root, create=True) == root.resolve() and removed
    environments.read_json(root / "root.json", environments.ROOT_SCHEMA)
    assert not list((root / "envs").iterdir())


@pytest.mark.skipif(not hasattr(os, "sync"), reason="this system has no sync")
def test_files_are_written_out_before_an_environment_is_named(tmp_path, root, monkeypatch):
    seen = []
    monkeypatch.setattr(environments.os, "sync", lambda: seen.append((root / "active.json").exists()))
    assert environments.main(["install", "--root", str(root), "--bundle", str(bundle(tmp_path))]) == 0
    assert seen == [False] and (root / "active.json").exists()


def test_a_command_that_started_beside_a_removal_says_so(tmp_path, root, monkeypatch, capsys):
    install(root, bundle(tmp_path))
    real = environments.read_json

    def removed(path, *arguments):
        value = real(path, *arguments)
        shutil.rmtree(root)
        return value

    monkeypatch.setattr(environments, "read_json", removed)
    assert environments.main(["status", "--root", str(root)]) == 2
    assert "were removed while this command started" in capsys.readouterr().err


def test_a_command_that_waited_for_a_removal_says_so(tmp_path, root):
    install(root, bundle(tmp_path))
    with pytest.raises(environments.Refused, match="removed while"):
        (root / "root.json").unlink()
        with environments.locked(root, 1):
            pytest.fail("it went on in a removed root")


def _change(root: Path, name: str) -> None:
    """Other packages in a finished environment, as its own diagnosis reports them."""
    (site,) = (root / "envs" / name).glob("Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages")
    (site / "added-1.0.dist-info").mkdir()
    (site / "added-1.0.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: added\nVersion: 1.0\n")


def test_install_replaces_and_rollback_refuses_an_environment_that_changed(tmp_path, root):
    source = bundle(tmp_path, "1.0")
    first = install(root, source)["active"]
    _change(root, first)
    assert "run 'install'" in run(root, "verify", code=3)
    again = install(root, source)
    assert not again["reused"] and again["active"] != first
    run(root, "verify")
    assert "changed after it was installed" in run(root, "rollback", code=3)
    assert run(root, "status")["slots"]["runtime"]["current"] == again["active"]


def test_an_environment_with_the_right_packages_that_does_not_work_is_not_reused(tmp_path, root):
    """A deleted file changes no RECORD, so only the diagnosis can tell."""
    source = bundle(tmp_path, "1.0")
    first = install(root, source)["active"]
    (behaviour,) = (root / "envs" / first).rglob("behaviour.json")
    behaviour.write_text(json.dumps({"levels": {"loadable": {
        "state": "no", "detail": "a file is gone", "category": "missing_package"}}}))
    again = install(root, source)
    assert not again["reused"] and again["active"] != first


@pytest.mark.parametrize("damage", ["no record", "marked unfinished"])
def test_a_failed_command_never_removes_an_environment_in_use(tmp_path, root, damage):
    source = bundle(tmp_path, "1.0")
    used = install(root, source)["active"]
    if damage == "no record":
        (root / "envs" / used / environments.RECORD).unlink()
    else:
        (root / "envs" / used / environments.INCOMPLETE).write_text("")
    broken = bundle(tmp_path, "2.0")
    next((broken / "wheels").glob("s20dep*")).write_bytes(b"damaged")
    assert "[damaged]" in install(root, broken, code=3)
    assert names(root) == [used] and dependency(root) == "1.0"
    replaced = install(root, source)["active"]
    assert replaced != used and dependency(root) == "1.0" and used in names(root)


def test_an_interruption_says_what_is_active(tmp_path, root, monkeypatch, capsys):
    real = environments.remove_owned

    def interrupted(path, base):
        real(path, base)
        if path.parent.name == "work" and (base / "active.json").exists():
            raise environments.Interrupted

    monkeypatch.setattr(environments, "remove_owned", interrupted)
    arguments = ["install", "--root", str(root), "--bundle", str(bundle(tmp_path))]
    assert environments.main(arguments) == 130
    name = json.loads((root / "active.json").read_text())["slots"]["runtime"]["current"]
    assert f"INTERRUPTED: {name} is the active runtime environment now" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_a_root_others_can_change_is_refused(tmp_path, root, monkeypatch):
    install(root, bundle(tmp_path))
    (root / "envs").chmod(0o777)
    assert "other users can write" in run(root, "status", code=3)
    (root / "envs").chmod(0o755)
    run(root, "status")
    monkeypatch.setattr(environments.os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(environments.Refused, match="belongs to user"):
        environments.open_root(root)


@pytest.mark.parametrize("name", ["../../elsewhere", "/etc", 7, None])
def test_an_active_name_that_is_not_an_environment_is_refused(tmp_path, root, name):
    install(root, bundle(tmp_path))
    environments.write_json(root / "active.json", {"schema": environments.ACTIVE_SCHEMA, "slots": {
        "runtime": {"current": name, "previous": []}}})
    assert "does not name environments" in run(root, "path", code=3)


def test_rollback_can_name_an_older_environment_when_the_last_one_is_damaged(tmp_path, root):
    first, second, third = (install(root, bundle(tmp_path, version))["active"] for version in ("1.0", "2.0", "3.0"))
    _change(root, second)
    assert first in run(root, "rollback", code=3) and dependency(root) == "3.0"
    assert "not an earlier" in run(root, "rollback", "--to", third, code=2)
    assert run(root, "rollback", "--to", first)["active"] == first and dependency(root) == "1.0"


def test_rollback_refuses_an_environment_that_fails_its_checks(tmp_path, root):
    old = install(root, bundle(tmp_path, "1.0"))["active"]
    install(root, bundle(tmp_path, "2.0"))
    next((root / "envs" / old).glob("**/behaviour.json")).write_text(json.dumps(
        {"levels": {"loadable": {"state": "no", "detail": "broken", "category": "damaged"}}}))
    assert "core is not loadable" in run(root, "rollback", code=3) and dependency(root) == "2.0"


def test_an_incomplete_installation_is_not_activated(tmp_path, root, monkeypatch, capsys):
    monkeypatch.setattr(environments, "installed_set", lambda _directory: {"agentorg": "0.1.0"})
    assert environments.main(["install", "--root", str(root), "--bundle", str(bundle(tmp_path))]) == 3
    assert "2 wheels were given and 1" in capsys.readouterr().err
    assert names(root) == [] and not (root / "active.json").exists()


@pytest.fixture
def scanner(monkeypatch):
    """Another program has every new file open for a moment, as on Windows: each replacement is refused twice.

    Measured on Windows Server 2025 and Windows 11 ARM: PermissionError 13 for an open file, and for a directory
    with an open file inside. Returns how often each target was asked for.
    """
    asked, replace, unlink, read = {}, os.replace, os.unlink, Path.read_bytes

    def refused_twice(what, path):
        name = f"{what} {Path(path).name}"
        asked[name] = asked.get(name, 0) + 1
        if asked[name] <= 2:
            raise PermissionError(13, "in use")

    def replace_later(source, target):
        refused_twice("replace", target)
        replace(source, target)

    def unlink_later(path, **options):
        if Path(path).name != "lock":  # Windows keeps it
            refused_twice("delete", path)
        unlink(path, **options)

    def read_later(path):
        refused_twice("read", path)
        return read(path)

    monkeypatch.setattr(environments.os, "replace", replace_later)
    monkeypatch.setattr(environments.os, "unlink", unlink_later)
    monkeypatch.setattr(Path, "read_bytes", read_later)
    monkeypatch.setattr(environments, "PATIENCE", 5)
    return asked


def test_only_windows_waits_and_not_for_ever(monkeypatch):
    assert (5 if os.name == "nt" else 0) == environments.PATIENCE
    for patience, least in ((0, 1), (0.2, 2)):
        calls = []

        def refused(calls=calls):
            calls.append(1)
            raise PermissionError(13, "in use")

        monkeypatch.setattr(environments, "PATIENCE", patience)
        with pytest.raises(PermissionError):
            environments.patiently(refused)
        assert len(calls) == 1 if least == 1 else 2 <= len(calls) <= 6


def test_a_document_is_replaced_though_another_program_has_it_open(tmp_path, scanner):
    path = tmp_path / "active.json"
    environments.write_json(path, {"schema": "s", "n": 1})
    assert environments.read_json(path, "s")["n"] == 1 and scanner == {"replace active.json": 3, "read active.json": 3}


def test_install_and_remove_wait_for_files_another_program_has_open(tmp_path, root, scanner):
    assert environments.main(["install", "--root", str(root), "--bundle", str(bundle(tmp_path))]) == 0
    assert dependency(root) == "1.0" and scanner[f"delete {environments.INCOMPLETE}"] == 3
    store = root / "wheels" / "one"
    store.mkdir()
    wheel(store, "s20dep", "1.0", {})
    assert environments.main(["remove", "--root", str(root), "--yes"]) == 0
    assert not root.exists()
    assert {name for name, times in scanner.items() if name.startswith("delete") and times == 3} >= {
        "delete active.json", "delete root.json", "delete s20dep-1.0-py3-none-any.whl"}


def test_only_what_another_program_holds_is_asked_for_again_when_a_directory_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(environments, "PATIENCE", 5)
    calls = []
    for function, refusal in ((os.unlink, OSError(errno.EIO, "broken")), (calls.append, PermissionError(13, "no"))):
        with pytest.raises(type(refusal)) as told:
            environments.still_there(function, tmp_path / "file", refusal)
        assert told.value is refusal
    assert calls == []


def test_a_document_that_stays_in_use_is_busy_and_not_damaged(tmp_path, monkeypatch):
    def refused(_path):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(Path, "read_bytes", refused)
    for patience, category in ((0.1, "busy"), (0, "damaged")):
        monkeypatch.setattr(environments, "PATIENCE", patience)
        with pytest.raises(environments.Refused) as told:
            environments.read_json(tmp_path / "active.json", "s")
        assert told.value.category == category


def test_a_fetched_bundle_is_put_in_its_place_though_another_program_has_it_open(tmp_path, root, monkeypatch, scanner):
    def made(directory, *_):
        shutil.copytree(bundle(tmp_path), directory)
        return {}

    monkeypatch.setattr(environments, "make_bundle", made)
    assert environments.main(["fetch", "--root", str(root), "--to", str(tmp_path / "carried")]) == 0
    assert scanner["replace carried"] == 3 and (tmp_path / "carried" / "bundle.json").is_file()
    assert not list(tmp_path.glob(".carried*"))


def test_a_document_that_another_program_reads_is_still_replaced(tmp_path):
    """On Windows the first try is refused while the reader has it open; elsewhere it passes at once."""
    path = tmp_path / "active.json"
    environments.write_json(path, {"n": 1})
    reader = open(path, encoding="utf-8")  # noqa: SIM115 - closed by the timer
    timer = threading.Timer(0.5, reader.close)
    timer.start()
    try:
        environments.write_json(path, {"n": 2})
    finally:
        timer.join()
    assert json.loads(path.read_text(encoding="utf-8")) == {"n": 2} and os.listdir(tmp_path) == ["active.json"]


def test_a_document_is_replaced_as_a_whole_or_not_at_all(tmp_path, monkeypatch):
    path = tmp_path / "active.json"
    environments.write_json(path, {"schema": "old"})

    def half(_value, stream, **_options):
        stream.write('{"schema": ')
        assert json.loads(path.read_text()) == {"schema": "old"}
        raise OSError("the disk went away")

    monkeypatch.setattr(environments.json, "dump", half)
    with pytest.raises(OSError, match="went away"):
        environments.write_json(path, {"schema": "new"})
    assert json.loads(path.read_text()) == {"schema": "old"} and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("part", ["wheels", "requirements.txt", "target", "machine", "sha256"])
def test_an_incomplete_bundle_is_refused_by_category(tmp_path, root, part):
    source = bundle(tmp_path)
    if part == "wheels":
        shutil.rmtree(source / "wheels")
    elif part == "requirements.txt":
        (source / part).unlink()
    else:
        document = json.loads((source / "bundle.json").read_text())
        if part == "target":
            del document["target"]
        elif part == "machine":
            del document["target"]["machine"]
        else:
            next(iter(document["wheels"].values())).pop("sha256")
        environments.write_json(source / "bundle.json", document)
    assert "[damaged]" in install(root, source, code=3)


def test_a_state_without_slots_and_a_root_that_cannot_be_made_are_refused_by_category(tmp_path, root):
    source = bundle(tmp_path)
    install(root, source)
    environments.write_json(root / "active.json", {"schema": environments.ACTIVE_SCHEMA})
    assert "[damaged]" in install(root, source, code=3) and len(names(root)) == 1
    (tmp_path / "file").write_text("")
    assert "[policy]" in install(tmp_path / "file" / "root", source, code=3)


def test_a_full_disk_is_named_before_the_helper_pip_is_made(tmp_path, monkeypatch):
    monkeypatch.setattr(environments, "check_disk", lambda *_: (_ for _ in ()).throw(
        environments.Refused("insufficient_disk", "full")))
    with pytest.raises(environments.Refused) as refused:
        environments.pip_tool(sys.executable, tmp_path)
    assert refused.value.category == "insufficient_disk"


def test_an_installation_without_space_makes_no_environment(tmp_path, root, monkeypatch, capsys):
    install(root, bundle(tmp_path, "1.0"))
    before = names(root)
    monkeypatch.setattr(environments.check_disk, "__defaults__", (lambda _path: type("Usage", (), {"free": 10}),))
    monkeypatch.setattr(environments, "install_wheels", lambda *_: pytest.fail("it went on"))
    assert environments.main(["install", "--root", str(root), "--bundle", str(bundle(tmp_path, "2.0"))]) == 3
    assert "[insufficient_disk]" in capsys.readouterr().err and names(root) == before


def _swapped(source: Path, wheels: list[Path]) -> None:
    first, second = (path.read_bytes() for path in wheels)
    wheels[0].write_bytes(second)
    wheels[1].write_bytes(first)


def _replaced(source: Path, wheels: list[Path]) -> None:
    wheels[1].unlink()
    wheel(source / "wheels", "s20dep", "1.0", {"s20dep.py": b"VERSION = 'other'\n"})
    document = json.loads((source / "bundle.json").read_text())
    document["wheels"][wheels[1].name]["sha256"] = environments.sha256_file(wheels[1])
    environments.write_json(source / "bundle.json", document)


def _other_profiles(source: Path, _wheels: list[Path]) -> None:
    with open(source / "profiles.json", "a", encoding="utf-8") as stream:
        stream.write("\n")


@pytest.mark.parametrize(("change", "message"), [
    (_replaced, "its hash is not the locked one"),  # listed as it is, but not what the requirements lock
    (_swapped, "its hash is not the locked one"),  # locked hashes, on the wrong files
    (_other_profiles, "profiles.json of the bundle"),
])
def test_each_statement_of_a_bundle_is_checked_before_an_installer_runs(tmp_path, change, message):
    source, found = bundle(tmp_path), environments.inspect_python(sys.executable)
    environments.check_bundle(source, found)
    change(source, sorted((source / "wheels").iterdir()))
    with pytest.raises(environments.Refused, match=message) as refused:
        environments.check_bundle(source, found)
    assert refused.value.category == "damaged"


@pytest.mark.parametrize("change", ["another wheel", "no hashes"])
@pytest.mark.parametrize("installer", ["uv", "pip"])
def test_the_installer_refuses_what_changed_after_the_check(tmp_path, installer, change):
    if installer == "uv" and not shutil.which("uv"):
        pytest.skip("uv is not on PATH")
    source, found = bundle(tmp_path), environments.inspect_python(sys.executable)
    environments.check_bundle(source, found)
    if change == "another wheel":
        wheel(source / "wheels", "s20dep", "1.0", {"s20dep.py": b"VERSION = 'other'\n"})
    else:
        (source / "requirements.txt").write_text("s20dep==1.0\nagentorg==0.1.0\n")
    directory, work = tmp_path / "environment", tmp_path / "work"
    work.mkdir()
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(directory)], check=True)
    with pytest.raises(environments.Refused, match="(?i)sha256|hash"):
        environments.install_wheels(installer, directory, source, work, found, True)
    assert "s20dep" not in environments.installed_set(directory)


def test_a_download_without_a_locked_hash_never_reaches_the_store(tmp_path, monkeypatch):
    """pip refuses it first; this is the check behind it, with a pip that did not."""
    def stand_in(command, _category, what, _env=None):
        if what == "exporting uv.lock":
            return "s20dep==1.0 \\\n    --hash=sha256:" + "0" * 64 + "\n"
        assert "wheel" in what, "it went on"
        wheel(Path(command[command.index("-d") + 1]), "s20dep", "1.0", {"s20dep.py": b""})
        return ""

    found = environments.inspect_python(sys.executable)
    monkeypatch.setattr(environments, "call", stand_in)
    monkeypatch.setattr(environments, "find_uv", lambda _any=False: "uv")
    monkeypatch.setattr(environments, "pip_tool", lambda *_: ["pip"])
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(environments.Refused, match="does not have a hash of uv.lock"):
        environments.make_bundle(tmp_path / "made", ["core"], found, tmp_path / "store", work)
    assert not list((tmp_path / "store").rglob("*.whl"))


def test_a_damaged_wheel_in_the_store_is_downloaded_again_and_counted(tmp_path, monkeypatch, scanner):
    offered, work, found = tmp_path / "offered", tmp_path / "work", environments.inspect_python(sys.executable)
    offered.mkdir()
    work.mkdir()
    good = wheel(offered, "s20dep", "1.0", {"s20dep.py": b""})
    held = tmp_path / "store" / environments.target_name(environments.target_of(found))
    held.mkdir(parents=True)
    (held / good.name).write_bytes(b"damaged")

    def stand_in(command, category, what, _env=None):
        if what == "exporting uv.lock":
            return f"s20dep==1.0 \\\n    --hash=sha256:{environments.sha256_file(good)}\n"
        if what == "building the ORBIT wheel":
            wheel(Path(command[command.index("--out-dir") + 1]), "agentorg", "0.1.0", {})
        elif environments.sha256_file(held / good.name) != environments.sha256_file(good) and "--no-index" in command:
            raise environments.Refused(category, "a hash differs")
        else:
            shutil.copy(good, command[command.index("-d") + 1])
        return ""

    monkeypatch.setattr(environments, "call", stand_in)
    monkeypatch.setattr(environments, "find_uv", lambda _any=False: "uv")
    monkeypatch.setattr(environments, "pip_tool", lambda *_: ["pip"])
    (work / "built").mkdir()
    counted = [environments.make_bundle(tmp_path / name, ["core"], found, tmp_path / "store", work)["downloaded_bytes"]
               for name in ("first", "second")]
    assert counted == [good.stat().st_size, 0]
    assert environments.sha256_file(held / good.name) == environments.sha256_file(good)
    assert scanner[f"replace {good.name}"] == 3


def test_a_bundle_nobody_vouched_for_is_said_to_be_one(tmp_path, root):
    source = bundle(tmp_path)
    digest = environments.sha256_file(source / "bundle.json")
    for extra, warned in ((["--expect-bundle", digest], False), ([], True)):
        done = subprocess.run(command(root, "install", "--bundle", source, *extra), capture_output=True, text=True,
                              check=True)
        assert ("without --expect-bundle" in done.stderr) is warned


def test_verify_notices_packages_added_after_the_installation(tmp_path, root):
    install(root, bundle(tmp_path))
    assert run(root, "verify")["profiles"] == {"core": "yes"}
    extra = root / "envs" / names(root)[0]
    (site,) = extra.glob("Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages")
    (site / "added-1.0.dist-info").mkdir()
    (site / "added-1.0.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: added\nVersion: 1.0\n")
    assert "changed after it was installed" in run(root, "verify", code=3)


# -- the tool, its pins and its manifest --------------------------------------------------------------------------


def test_the_uv_version_is_the_one_ci_pins():
    action = (ROOT / ".github" / "actions" / "setup-environment" / "action.yml").read_text(encoding="utf-8")
    assert re.search(r'uv-version:.*?default: "([^"]+)"', action, re.DOTALL).group(1) == environments.UV_VERSION


@pytest.mark.skipif(os.name == "nt", reason="a shell script stands in for uv")
def test_another_uv_is_refused_unless_accepted(tmp_path, monkeypatch):
    fake = tmp_path / "uv"
    fake.write_text("#!/bin/sh\necho uv 0.0.1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.defpath}")
    with pytest.raises(environments.Refused, match="--any-uv") as refused:
        environments.find_uv()
    assert refused.value.category == "wrong_version" and environments.find_uv(any_version=True) == str(fake)


def test_every_build_requirement_is_pinned_by_hash():
    text = environments.BUILD_CONSTRAINTS.read_text(encoding="utf-8")
    pinned = re.findall(r"^([a-z0-9-]+)==\S+ \\\n    --hash=sha256:[0-9a-f]{64}", text, re.MULTILINE)
    assert "hatchling" in pinned and len(pinned) == len(re.findall(r"^[a-z0-9-]+==", text, re.MULTILINE))
    build = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["build-system"]["requires"]
    assert [re.match(r"[a-z0-9-]+", item).group() for item in build] == ["hatchling"]


def test_development_tools_never_share_the_users_slot():
    document = json.loads((ROOT / environments.MANIFEST).read_text())
    assert environments.chosen_profiles(document, None)[1] == "runtime"
    assert environments.chosen_profiles(document, ["development", "server"])[1] == "development"
    assert environments.chosen_profiles(document, ["browser"])[0] == ["core", "browser"]
    with pytest.raises(environments.Refused, match="unknown profile nonsense"):
        environments.chosen_profiles(document, ["nonsense"])
