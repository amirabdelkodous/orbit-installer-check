"""Measure what this machine and its Python allow. Every line is a fact about the machine, not about a product.

A check is 'required' (the run fails without it) or 'observed' (the answer differs between systems and is only told).
"""
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import threading
import time
import venv
from pathlib import Path

WINDOWS = os.name == "nt"
HERE = Path(__file__).resolve().parent
LOCK = """
import os, sys
handle = open(sys.argv[1], "a+b")
handle.seek(0)
try:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("busy", flush=True)
    sys.exit(3)
print("held", flush=True)
sys.stdin.read()
"""
CHECKS = []


def check(kind):
    return lambda function: CHECKS.append((kind, function)) or function


def interpreter(environment):
    return environment / ("Scripts/python.exe" if WINDOWS else "bin/python")


def run(*command, **options):
    return subprocess.run([str(word) for word in command], capture_output=True, text=True, timeout=300, **options)


def attempt(action):
    try:
        action()
    except OSError as error:
        return f"no: {type(error).__name__} {error.errno}"
    return "yes"


@check("required")
def packages_install_by_hash(work):
    """A new environment takes public packages with native code as wheels, by hash, and imports them."""
    environment = work / "environment"
    venv.create(environment, with_pip=True)
    python = interpreter(environment)
    done = run(python, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir", "--only-binary", ":all:",
               "--require-hashes", "-r", HERE / "requirements.txt")
    assert done.returncode == 0, done.stderr[-400:]
    done = run(python, "-I", "-c", "import pydantic_core, rpds, jsonschema, pydantic; print(pydantic_core.__version__)")
    assert done.returncode == 0, done.stderr[-400:]
    return "native modules load, pydantic-core " + done.stdout.strip()


@check("required")
def a_wrong_hash_is_refused(work):
    wrong = work / "wrong.txt"
    wrong.write_text("idna==3.10 --hash=sha256:" + "0" * 64 + "\n", encoding="utf-8")
    done = run(sys.executable, "-m", "pip", "download", "--disable-pip-version-check", "--no-cache-dir", "--no-deps",
               "--require-hashes", "-r", wrong, "-d", work / "wrong")
    assert done.returncode != 0 and "HASH" in (done.stdout + done.stderr).upper(), done.stderr[-400:]
    return "refused"


@check("required")
def a_lock_ends_with_its_holder(work):
    """A second process is kept out, and gets the lock once the first was killed."""
    name = str(work / "lock")
    holder = subprocess.Popen([sys.executable, "-c", LOCK, name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        second = run(sys.executable, "-c", LOCK, name, stdin=subprocess.DEVNULL)
        assert second.stdout.strip() == "busy", second
    finally:
        holder.kill()
        holder.wait()
    start = time.monotonic()
    while run(sys.executable, "-c", LOCK, name, stdin=subprocess.DEVNULL).returncode:
        assert time.monotonic() - start < 20, "still locked"
        time.sleep(0.05)
    return "free again after the holder was killed"


@check("required")
def a_file_is_replaced_as_a_whole(work):
    old, new = work / "record", work / "record.new"
    old.write_text("old", encoding="utf-8")
    new.write_text("new", encoding="utf-8")
    os.replace(new, old)
    assert old.read_text(encoding="utf-8") == "new" and not new.exists()
    return "replaced"


@check("required")
def names_with_spaces_and_letters(work):
    place = work / "a b \u0645\u062b\u0627\u0644 \u00e9"
    venv.create(place, with_pip=False)
    done = run(interpreter(place), "-I", "-c", "print(1)")
    assert done.stdout.strip() == "1", done.stderr[-400:]
    return "an environment runs from there"


@check("observed")
def replacing_a_file_another_program_reads(work):
    old, new = work / "open", work / "open.new"
    old.write_text("old", encoding="utf-8")
    new.write_text("new", encoding="utf-8")
    with open(old, encoding="utf-8"):
        return attempt(lambda: os.replace(new, old))


@check("required")
def replacing_it_again_after_the_reader_closed(work):
    """Trying again for a while is enough: the reader closes the file after half a second."""
    old, new = work / "brief", work / "brief.new"
    old.write_text("old", encoding="utf-8")
    new.write_text("new", encoding="utf-8")
    reader = open(old, encoding="utf-8")
    timer = threading.Timer(0.5, reader.close)
    timer.start()
    start, refused = time.monotonic(), 0
    while True:
        try:
            os.replace(new, old)
            break
        except PermissionError:
            refused += 1
            assert time.monotonic() - start < 5, "still refused after 5 seconds"
            time.sleep(0.05)
    timer.join()
    assert old.read_text(encoding="utf-8") == "new"
    return f"replaced after {refused} refusals"


@check("required")
def renaming_a_directory_after_its_reader_closed(work):
    """A directory with an open file inside: refused at first on some systems, passes once the file is closed."""
    old = work / "directory"
    old.mkdir()
    (old / "file").write_text("x", encoding="utf-8")
    reader = open(old / "file", encoding="utf-8")
    timer = threading.Timer(0.5, reader.close)
    timer.start()
    start, refused = time.monotonic(), 0
    while True:
        try:
            os.replace(old, work / "renamed")
            break
        except PermissionError:
            refused += 1
            assert time.monotonic() - start < 5, "still refused after 5 seconds"
            time.sleep(0.05)
    timer.join()
    assert (work / "renamed" / "file").exists()
    return f"renamed after {refused} refusals"


@check("observed")
def deleting_a_file_another_program_reads(work):
    name = work / "read"
    name.write_text("x", encoding="utf-8")
    with open(name, encoding="utf-8"):
        return attempt(name.unlink)


@check("observed")
def renaming_an_environment_that_runs(work):
    place = work / "running"
    venv.create(place, with_pip=False)
    process = subprocess.Popen([str(interpreter(place)), "-c", "print(1, flush=True); input()"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        process.stdout.readline()
        return attempt(lambda: os.rename(place, work / "moved"))
    finally:
        process.kill()
        process.wait()


@check("observed")
def who_may_enter_a_directory_made_for_its_owner_only(work):
    """os.mkdir with mode 0o700, beside one made without a mode; in the checkout and in a temporary directory."""
    answers = []
    with tempfile.TemporaryDirectory(dir=HERE) as beside:
        plain = Path(beside).parent / "plain-parent"
        plain.mkdir()
        try:
            for name, parent in (("checkout", plain), ("temporary", work)):
                for label, mode in (("0o777", 0o777), ("0o700", 0o700)):
                    path = parent / label
                    path.mkdir(mode=mode)
                    path.chmod(0o755)
                    if WINDOWS:
                        said = " ".join(run("icacls", path).stdout.replace(str(path), "").split("Successfully")[0].split())
                    else:
                        said = oct(path.stat().st_mode & 0o777)
                    answers.append(f"{name} {label}: {said}")
                    path.rmdir()
        finally:
            plain.rmdir()
    return " || ".join(answers)


@check("observed")
def symbolic_links(work):
    return attempt(lambda: os.symlink(work, work / "link", target_is_directory=True))


@check("observed")
def names_differ_by_case(work):
    (work / "Name").write_text("x", encoding="utf-8")
    return "no" if (work / "name").exists() else "yes"


@check("observed")
def paths_over_260_characters(work):
    place = work.joinpath(*["d" * 50] * 6)
    return attempt(lambda: (place.mkdir(parents=True), (place / "file").write_text("x", encoding="utf-8")))


@check("observed")
def ending_a_process_group(work):
    if WINDOWS:
        return "not there: Windows has no process groups with signals"
    script = "import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE); " \
             "print(p.pid, flush=True); p.wait()"
    process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True, start_new_session=True)
    process.stdout.readline()
    os.killpg(process.pid, signal.SIGTERM)
    # the pipe closes only when the parent and its child have both ended
    process.communicate(timeout=20)
    return "yes, with its children"


@check("observed")
def a_limit_on_memory(work):
    """RLIMIT_AS: a process that takes more than its limit is stopped."""
    if WINDOWS:
        return "not there: Windows has no resource limits"
    script = "import resource; resource.setrlimit(resource.RLIMIT_AS, (2**30, 2**30))\n" \
             "try:\n    x = bytearray(2**31); print('no: 2 GB taken under a limit of 1 GB')\n" \
             "except MemoryError:\n    print('yes')"
    done = run(sys.executable, "-c", script)
    return done.stdout.strip() or "no: " + done.stderr.strip().splitlines()[-1][:120]


def main():
    machine = {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
               "python": platform.python_version(), "bits": 64 if sys.maxsize > 2**32 else 32}
    print(json.dumps(machine))
    failed = 0
    for kind, function in CHECKS:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            try:
                state, answer = "ok", function(Path(work).resolve())
            except Exception as error:  # noqa: BLE001 - every check is told, whatever went wrong
                state, answer = "FAILED", f"{type(error).__name__}: {error}"
        failed += state == "FAILED"
        print(f"{state:6} {kind:8} {function.__name__}: {answer}".encode("ascii", "backslashreplace").decode(), flush=True)
    print(f"RESULT {machine['system']} {machine['machine']}: {len(CHECKS) - failed} ok, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
