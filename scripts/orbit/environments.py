#!/usr/bin/env python3
"""Provision, check, activate and roll back ORBIT's own Python environments.

    python scripts/orbit/environments.py install  [--profiles NAME,...] [--python PY] [--bundle DIR]
    python scripts/orbit/environments.py fetch    --to DIR [--profiles NAME,...] [--python PY]
    python scripts/orbit/environments.py status | path | rollback | verify | prune [--yes] | remove [--yes]

An environment is built next to the active one, checked (``python -m agentorg.install_profiles``) and only then
made active. A build that fails, is interrupted or does not pass its checks changes nothing about the active one.

* **What is installed** is what ``uv.lock`` pins, by hash, for the chosen profiles
  (``src/agentorg/install_profiles/profiles.json``), plus the wheel built from this checkout. Installation itself
  never uses an index: it takes a *bundle*, a directory of wheels whose every file has a locked hash.
* **Network** is used by ``fetch``, and by ``install`` without ``--bundle``, for the wheels not already in the
  store. Browsers, models, database servers and Python itself are never downloaded.
* **uv** exports the lock and builds the wheel, in the version CI pins. Installing a bundle needs only Python: pip
  is the fallback (``--installer pip``) where uv is absent.
* **The root** (``--root``, ``ORBIT_ENVIRONMENTS`` or the per-user data folder) belongs to this command. It holds
  ``wheels/``, ``envs/`` and ``active.json``; nothing outside it is written or removed, the system's Python included.

Exit codes: 0 done, 2 usage, 3 refused or failed (the category is printed), 130 interrupted.
Runs on the standard library alone. See docs/development/ENVIRONMENTS.md.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]
MANIFEST = Path("src/agentorg/install_profiles/profiles.json")
BUILD_CONSTRAINTS = Path(__file__).resolve().parent / "build-constraints.txt"
UV_VERSION = "0.11.32"  # the version .github/actions/setup-environment pins (a test keeps them equal)
ROOT_SCHEMA = "orbit-environments-root/v1"
BUNDLE_SCHEMA = "orbit-environment-bundle/v1"
ENVIRONMENT_SCHEMA = "orbit-environment/v1"
ACTIVE_SCHEMA = "orbit-active-environments/v1"
BUNDLE_NEEDS = {"profiles": list, "slot": str, "target": dict, "wheels": dict, "project": dict, "lock_sha256": str,
                "requirements_sha256": str, "profiles_sha256": str}
ENVIRONMENT_NEEDS = {"profiles": list, "slot": str, "installation_sha256": str, "installer": str}
RECORD = "orbit-environment.json"
VERIFICATION = "orbit-verification.json"
INCOMPLETE = ".incomplete"
DIRECTORIES = ("envs", "wheels", "work")
ENV_NAME = re.compile(r"^[0-9a-f]{16}-[0-9]+$")
KEEP_PREVIOUS = 3
# measured: bytecode adds about half of the unpacked size; the rest is a margin
DISK_FACTOR, DISK_MARGIN = 1.6, 64 * 1024 * 1024


class Refused(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


class Interrupted(BaseException):
    pass


def say(text):
    print(f"ORBIT environments | {text}", file=sys.stderr, flush=True)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


PATIENCE = 5 if os.name == "nt" else 0  # seconds


def patiently(action, *arguments):
    """On Windows a file that another program reads for a moment (a virus scanner, another command) can be neither
    replaced, deleted nor read, nor can its directory be renamed: ask again for a short while. Elsewhere, and after
    that, the refusal is the answer."""
    end = time.monotonic() + PATIENCE
    while True:
        try:
            return action(*arguments)
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.05)


def write_json(path, value):
    """Replace a file as a whole: a reader or a crash sees the old or the new one."""
    handle, name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        patiently(os.replace, name, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def read_json(path, schema, needs=()):
    try:
        value = json.loads(patiently(Path(path).read_bytes).decode("utf-8"))
    except (OSError, ValueError) as exc:
        if PATIENCE and isinstance(exc, PermissionError):
            raise Refused("busy", f"another program has {path} open, or you may not read it: try again") from None
        raise Refused("damaged", f"{path} cannot be read ({type(exc).__name__})") from None
    if not isinstance(value, dict) or value.get("schema") != schema:
        raise Refused("damaged", f"{path} is not a {schema} document")
    for name, kind in dict(needs).items():
        if not isinstance(value.get(name), kind):
            raise Refused("damaged", f"{path} has no valid '{name}'")
    return value


_held: list[int] = []  # the descriptor of the lock this process holds
_changed: list[str] = []  # what this command has already changed, for the message of an interruption


def run_child(command, env=None):
    """Run a command to its end. When this process is interrupted, end the command and everything it started.

    The command inherits the lock: when this process alone is killed, the next command waits for it to end instead
    of working in the same directory.
    """
    child = subprocess.Popen([str(part) for part in command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env,
                             start_new_session=os.name != "nt", pass_fds=() if os.name == "nt" else tuple(_held))
    try:
        out, err = child.communicate()
    except BaseException:
        if os.name == "nt":
            child.kill()
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
        child.communicate()
        raise
    return subprocess.CompletedProcess(command, child.returncode, out, err)


def call(command, category, what, env=None):
    done = run_child(command, env)
    if done.returncode != 0:
        if "No space left on device" in done.stderr or "not enough space on the disk" in done.stderr:
            raise Refused("insufficient_disk", f"{what} ran out of disk space")
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-6:])
        raise Refused(category, f"{what} failed (exit code {done.returncode}):\n{tail}")
    return done.stdout


# -- profiles and the interpreter ----------------------------------------------------------------------------


def chosen_profiles(document, names):
    known = {item["id"]: item for item in document["profiles"]}
    wanted = list(names or document["default_profiles"])
    unknown = [name for name in wanted if name not in known]
    if unknown:
        raise Refused("usage", f"unknown profile {', '.join(unknown)} (known: {', '.join(known)})")
    ordered = [name for name in known if name in {"core", *wanted}]
    slot = "development" if any(known[name]["slot"] == "development" for name in ordered) else "runtime"
    return ordered, slot, sorted({extra for name in ordered for extra in known[name]["extras"]})


def inspect_python(python):
    code = ("import json,platform,sys,sysconfig;print(json.dumps({'version':platform.python_version(),"
            "'implementation':sys.implementation.name,'abi':sysconfig.get_config_var('SOABI') or "
            "sys.implementation.cache_tag,'platform':sys.platform,'machine':platform.machine().lower(),"
            "'bits':64 if sys.maxsize>2**32 else 32,'executable':sys.executable}))")
    located = shutil.which(python) if python else sys.executable
    if not located:
        raise Refused("incompatible_python", f"no Python at {python}")
    found = json.loads(call([located, "-I", "-c", code], "incompatible_python", f"asking {located} for its version"))
    found["minor"] = ".".join(found["version"].split(".")[:2])
    return found


def check_python(found, document):
    number = tuple(int(part) for part in found["minor"].split("."))
    minimum = document["python"]["minimum"]
    if number < tuple(int(part) for part in minimum.split(".")):
        raise Refused("incompatible_python", f"{found['executable']} is Python {found['version']}: ORBIT needs "
                                             f"{minimum} or newer. Pass --python with one that is")
    if found["implementation"] != "cpython" or found["bits"] != 64:
        raise Refused("incompatible_python", f"{found['executable']} is {found['bits']}-bit {found['implementation']}: "
                                             "the locked wheels are for 64-bit CPython")
    if found["minor"] not in document["python"]["tested"]:
        say(f"WARNING: Python {found['minor']} is not one ORBIT is tested with "
            f"({', '.join(document['python']['tested'])})")


def target_of(found):
    return {name: found[name] for name in ("implementation", "minor", "platform", "machine")}


def target_name(target):
    return "-".join((target["implementation"], target["minor"], target["platform"], target["machine"]))


# -- the bundle: locked wheels in a directory ------------------------------------------------------------------


def find_uv(any_version=False):
    uv = shutil.which("uv")
    if uv is None:
        return None
    version = call([uv, "--version"], "missing_binary", "uv --version").split()[1]
    if version != UV_VERSION and not any_version:
        raise Refused("wrong_version", f"uv {version} is on PATH, and this checkout is tested with uv {UV_VERSION}: "
                                       "install that one, or accept yours with --any-uv")
    return uv


def uv_environment():
    # no project or user configuration, and never a Python download
    return {**os.environ, "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never", "UV_NO_PROGRESS": "1"}


def requirement_hashes(text):
    return set(re.findall(r"--hash=sha256:([0-9a-f]{64})", text))


def pip_tool(python, work):
    """pip in a helper environment, from the wheel Python itself carries."""
    helper = work / "pip"
    if not helper.exists():
        check_disk(work, DISK_MARGIN)
        call([python, "-I", "-m", "venv", helper], "missing_package",
             "creating a helper environment with pip (on Debian and Ubuntu, install the python3-venv package)")
    return [environment_python(helper), "-I", "-m", "pip", "--disable-pip-version-check", "--no-input"]


def git_state(checkout):
    git = shutil.which("git")
    if git is None:
        return {"commit": None, "dirty": None}
    answers = [subprocess.run([git, "-C", str(checkout), *arguments], capture_output=True, text=True, check=False)
               for arguments in (("rev-parse", "HEAD"), ("status", "--porcelain", "--untracked-files=normal"))]
    if any(item.returncode for item in answers):
        return {"commit": None, "dirty": None}
    return {"commit": answers[0].stdout.strip(), "dirty": bool(answers[1].stdout.strip())}


def make_bundle(directory, names, found, store, work, any_uv=False, checkout=CHECKOUT):
    """Fill an empty directory with the wheels of the chosen profiles, each checked against ``uv.lock``."""
    if not (checkout / "uv.lock").is_file():
        raise Refused("usage", f"{checkout} is not a source checkout with a uv.lock: pass --bundle")
    document = read_json(checkout / MANIFEST, "orbit-install-profiles/v1")
    ordered, slot, extras = chosen_profiles(document, names)
    check_python(found, document)
    uv = find_uv(any_uv)
    if uv is None:
        raise Refused("missing_binary", f"uv {UV_VERSION} is needed to read uv.lock and is not on PATH. Install it, "
                                        "or install a bundle made elsewhere (--bundle), which needs only Python")
    export = [uv, "export", "--quiet", "--frozen", "--no-emit-project", "--no-header", "--no-annotate",
              "--project", checkout]
    for extra in extras:
        export += ["--extra", extra]
    requirements = call(export, "damaged", "exporting uv.lock", uv_environment())
    if any(line and not line.startswith((" ", "#")) and "==" not in line for line in requirements.splitlines()):
        raise Refused("policy", "uv.lock has a requirement that is not a pinned version")
    wheels = directory / "wheels"
    wheels.mkdir(parents=True)
    (work / "locked.txt").write_text(requirements, encoding="utf-8")
    pip = pip_tool(found["executable"], work)
    held = store / target_name(target_of(found))
    held.mkdir(parents=True, exist_ok=True)
    download = [*pip, "download", "--quiet", "--no-deps", "--only-binary=:all:", "--require-hashes",
                "-r", work / "locked.txt", "-d", wheels]
    before = {path.name for path in held.iterdir()}
    started = time.monotonic()
    try:
        call([*download, "--no-index", "--find-links", held], "missing_package", "reading the wheel store")
        say("every locked wheel is already in the store: no download")
    except Refused:
        for path in wheels.iterdir():
            patiently(path.unlink)
        say("downloading locked wheels from the configured package index")
        call([*download, "--find-links", held], "missing_package", "downloading the locked wheels")
    allowed = requirement_hashes(requirements)
    downloaded = 0
    for path in sorted(wheels.iterdir()):
        if sha256_file(path) not in allowed:
            raise Refused("damaged", f"{path.name} does not have a hash of uv.lock")
        if path.name not in before or sha256_file(held / path.name) not in allowed:
            downloaded += path.stat().st_size
            partial = held / f".{path.name}.part"
            shutil.copyfile(path, partial)
            patiently(os.replace, partial, held / path.name)
    fetched = time.monotonic() - started
    built = work / "built"
    call([uv, "build", "--quiet", "--wheel", "--no-create-gitignore", "--python", found["executable"],
          "--build-constraints", BUILD_CONSTRAINTS, "--require-hashes", "--out-dir", built, checkout],
         "defect", "building the ORBIT wheel", uv_environment())
    (project,) = built.glob("*.whl")
    shutil.copyfile(project, wheels / project.name)
    digest = sha256_file(project)
    version = project.name.split("-")[1]
    requirements += f"agentorg=={version} \\\n    --hash=sha256:{digest}\n"
    (directory / "requirements.txt").write_text(requirements, encoding="utf-8", newline="\n")
    shutil.copyfile(checkout / MANIFEST, directory / "profiles.json")
    write_json(directory / "bundle.json", {
        "schema": BUNDLE_SCHEMA, "profiles": ordered, "slot": slot, "extras": extras, "target": target_of(found),
        "lock_sha256": sha256_file(checkout / "uv.lock"),
        "requirements_sha256": sha256_file(directory / "requirements.txt"),
        "profiles_sha256": sha256_file(directory / "profiles.json"),
        "project": {"wheel": project.name, "sha256": digest, **git_state(checkout)},
        "wheels": {path.name: {"sha256": sha256_file(path), "size": path.stat().st_size}
                   for path in sorted(wheels.iterdir())},
    })
    return {"downloaded_bytes": downloaded, "fetch_seconds": round(fetched, 2)}


def check_bundle(directory, found, expected=None):
    """Everything the bundle says about itself, and that it is for this interpreter. Returns its description."""
    if not (directory / "bundle.json").is_file():
        raise Refused("usage", f"{directory} is not an environment bundle (no bundle.json)")
    if expected is not None and sha256_file(directory / "bundle.json") != expected.lower():
        raise Refused("damaged", "bundle.json is not the one --expect-bundle names")
    bundle = read_json(directory / "bundle.json", BUNDLE_SCHEMA, BUNDLE_NEEDS)
    for name in ("requirements.txt", "profiles.json", "wheels"):
        if not (directory / name).exists():
            raise Refused("damaged", f"the bundle has no {name}")
    if not all(isinstance(bundle["target"].get(name), str) for name in ("implementation", "minor", "platform",
                                                                       "machine")) \
            or not all(isinstance(entry, dict) and "sha256" in entry for entry in bundle["wheels"].values()):
        raise Refused("damaged", "bundle.json is incomplete")
    for name in ("requirements.txt", "profiles.json"):
        if sha256_file(directory / name) != bundle[f"{name.split('.')[0]}_sha256"]:
            raise Refused("damaged", f"{name} of the bundle is not the file it was made with")
    document = read_json(directory / "profiles.json", "orbit-install-profiles/v1")
    check_python(found, document)
    if bundle["target"] != target_of(found):
        category = "incompatible_python" if bundle["target"]["minor"] != found["minor"] else "incompatible_abi"
        raise Refused(category, f"the bundle is for {target_name(bundle['target'])} and {found['executable']} is "
                                f"{target_name(target_of(found))}: make one on such a machine with 'fetch'")
    present = {path.name for path in (directory / "wheels").iterdir()}
    if present != set(bundle["wheels"]):
        changed = sorted(present ^ set(bundle["wheels"]))
        raise Refused("missing_package" if set(bundle["wheels"]) - present else "damaged",
                      f"the bundle's wheels are not the ones it lists: {', '.join(changed[:5])}")
    allowed = requirement_hashes((directory / "requirements.txt").read_text(encoding="utf-8"))
    for name, entry in bundle["wheels"].items():
        digest = sha256_file(directory / "wheels" / name)
        if digest != entry["sha256"] or digest not in allowed:
            raise Refused("damaged", f"{name} is damaged or was replaced: its hash is not the locked one")
    return bundle


# -- the root and its lock -------------------------------------------------------------------------------------


def default_root():
    if os.environ.get("ORBIT_ENVIRONMENTS"):
        return Path(os.environ["ORBIT_ENVIRONMENTS"])
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "orbit" / "environments"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "orbit" / "environments"


def holds_other_files(root):
    """Asked only once root.json is not there, which 'remove' deletes last."""
    try:
        return any(path.name != "lock" and not path.name.startswith(".root.json.")
                   # empty directories with these names: a command that ran beside 'remove' can leave them
                   and not (path.name in DIRECTORIES and not path.is_symlink() and path.is_dir()
                            and not any(path.iterdir())) for path in root.iterdir())
    except FileNotFoundError:  # no root, or one that is being removed
        return False
    except NotADirectoryError:
        return True


def make_directories(root):
    for name in DIRECTORIES:
        try:
            (root / name).mkdir(exist_ok=True, mode=0o755)
        except FileExistsError:
            if os.path.lexists(root / name):
                raise Refused("policy", f"{root / name} is not a directory") from None
            raise FileNotFoundError(root / name) from None  # a removal took it at this moment
        check_owner(root / name)


def is_foreign(root):
    """Somebody else's directory stays one; what other commands make and remove here meanwhile does not."""
    for wait in (0.05, 0.1, 0.2, 0):
        if (root / "root.json").is_file() or not holds_other_files(root):
            return False
        time.sleep(wait)
    return True


def open_root(path, create=False):
    root = Path(path).expanduser().resolve()
    try:
        return _open_root(root, create)
    except FileNotFoundError:
        raise Refused("usage", f"the environments at {root} were removed while this command started") from None


def _open_root(root, create):
    marker = root / "root.json"
    if not marker.is_file():
        if is_foreign(root):
            raise Refused("policy", f"{root} holds files this command did not make: choose an empty or new directory")
        if not marker.is_file():  # none came while looking
            if not create:
                raise Refused("usage", f"no ORBIT environments at {root}: run 'install' first")
            _make_root(root, marker)
    for item in (root, marker, *(root / name for name in ("active.json", *DIRECTORIES))):
        if item.exists():
            check_owner(item)
    try:
        read_json(marker, ROOT_SCHEMA)  # also when it came just now: it can be somebody else's
    except Refused:
        if not marker.exists():
            raise FileNotFoundError(marker) from None  # it was removed just then
        raise
    make_directories(root)
    return root


def _make_root(root, marker):
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o755)
    except FileNotFoundError as exc:  # no removal: a missing drive, or a place like /proc
        raise Refused("policy", f"{root} cannot be made ({exc.strerror}): choose another --root") from None
    check_owner(root)
    with locked(root, 60, new=True) as held:
        if held and not marker.is_file():
            for path in root.glob(".root.json.*"):  # from a command that was killed here
                path.unlink()
            write_json(marker, {"schema": ROOT_SCHEMA})


def lock_file(handle, take):
    """Take the lock, or give it back; False while another command has it."""
    try:
        _lock_file(handle, take)
    except OSError as exc:
        if exc.errno not in (errno.ENOLCK, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EINVAL,
                             errno.EIO):
            return False
        handle.close()
        raise Refused("policy", f"files cannot be locked at {handle.name} ({exc.strerror}): choose a --root on a local "
                                "disk") from None
    return True


def _lock_file(handle, take):
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK if take else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB if take else fcntl.LOCK_UN)


@contextlib.contextmanager
def locked(root, wait, new=False):
    """One writer at a time. The operating system drops the lock when its holder, and what it had running, ends.

    With `new` the lock is for making the root: it is not taken (False) if another command makes it meanwhile, since
    that one can go on to hold the lock for as long as an installation takes.
    """
    path = root / "lock"
    removed = Refused("usage", f"the environments at {root} were removed while this command waited")
    deadline, told = time.monotonic() + wait, False
    while True:
        if not new and not (root / "root.json").is_file():
            raise removed
        try:
            handle = open(path, "a+b")  # noqa: SIM115 - it stays open while the lock is held
        except FileNotFoundError:
            raise removed from None
        with contextlib.suppress(FileNotFoundError):
            if lock_file(handle, True) and os.path.samestat(os.fstat(handle.fileno()), path.stat()):
                break
        handle.close()
        if new and (root / "root.json").is_file():
            yield False
            return
        if time.monotonic() >= deadline:
            raise Refused("busy", f"another command is changing {root}; it had {wait:g} seconds")
        if not told:
            say("waiting for another command that is changing these environments")
            told = True
        time.sleep(0.1)
    with handle:
        _held.append(handle.fileno())
        try:
            if not new:
                if not (root / "root.json").is_file():
                    raise removed
                make_directories(root)  # another root may have been made here since this command looked
            yield True
        finally:
            _held.clear()
            lock_file(handle, False)


def still_there(function, path, refusal):
    """What rmtree could not remove: asked for again on Windows, the reason to stop elsewhere."""
    if not isinstance(refusal, PermissionError) or function not in (os.unlink, os.rmdir):
        raise refusal
    patiently(function, path)


def remove_owned(path, root):
    """Remove one environment or work directory of this root, and nothing a link points to."""
    if path.parent not in (root / "envs", root / "work") or path.is_symlink() or not path.is_dir():
        raise Refused("policy", f"{path} is not a directory of this root")
    try:
        shutil.rmtree(path, onexc=still_there)
    except OSError as exc:
        raise Refused("busy", f"{path.name} is still in use ({exc.strerror}): try again when it is not") from None


def referred(root):
    return {name for entry in active(root)["slots"].values() for name in [entry["current"], *entry["previous"]]}


def recover(root):
    """Remove what an earlier command left when it was killed. The caller holds the lock, so none is running.

    An environment is named in active.json only after it was finished. One that is named there and looks unfinished
    was damaged later: it may be all the user has, so it stays until another one has taken its place.
    """
    kept = referred(root)
    for path in (root / "work").iterdir():
        if path.is_dir() and not path.is_symlink():
            remove_owned(path, root)
    for path in (root / "envs").iterdir():
        if ENV_NAME.match(path.name) and ((path / INCOMPLETE).exists() or not (path / RECORD).is_file()):
            if path.name in kept:
                say(f"WARNING: {path.name} is in use and damaged; it is left as it is until another one is active")
                continue
            say(f"removing {path.name}, which an interrupted installation left unfinished")
            remove_owned(path, root)


def active(root):
    path = root / "active.json"
    if not path.exists():
        return {"schema": ACTIVE_SCHEMA, "slots": {}}
    state = read_json(path, ACTIVE_SCHEMA)
    try:
        good = all(isinstance(name, str) and ENV_NAME.match(name) for entry in state["slots"].values()
                   for name in [entry["current"], *entry["previous"]])
    except (AttributeError, KeyError, TypeError):
        good = False
    if not good:
        raise Refused("damaged", f"{path} does not name environments of this root")
    return state


def check_owner(path):
    """Who can write here decides which code runs: that must be the caller alone (not checked on Windows)."""
    if os.name == "nt":
        return
    found = path.stat()
    if found.st_uid != os.geteuid():
        raise Refused("policy", f"{path} belongs to user {found.st_uid}, and this command runs as {os.geteuid()}: "
                                "use it as its owner, or choose another --root")
    if found.st_mode & 0o022:
        raise Refused("policy", f"other users can write to {path}: remove that permission (chmod go-w) after you "
                                "have checked what is in it")


def close_to_others(directory):
    """venv copies its scripts with the permissions they have in the Python it belongs to, whatever the umask says."""
    if os.name == "nt":
        return
    for folder, _, files in os.walk(directory):
        for path in [Path(folder), *(Path(folder, name) for name in files)]:
            mode = path.lstat().st_mode
            if mode & 0o022 and not stat.S_ISLNK(mode):
                path.chmod(stat.S_IMODE(mode) & ~0o022)


def activate(root, slot, name):
    if hasattr(os, "sync"):  # an environment is named only when its files would survive a power cut
        os.sync()
    state = active(root)
    entry = state["slots"].get(slot, {"current": None, "previous": []})
    if entry["current"] != name:
        earlier = [item for item in [entry["current"], *entry["previous"]] if item and item != name]
        state["slots"][slot] = {"current": name, "previous": earlier[:KEEP_PREVIOUS]}
        _changed.append(f"{name} is the active {slot} environment now")
        try:
            write_json(root / "active.json", state)
        except BaseException:
            if active(root)["slots"].get(slot, {}).get("current") != name:
                _changed.clear()
            raise


def current(root, slot):
    name = active(root)["slots"].get(slot, {}).get("current")
    if name is None:
        raise Refused("usage", f"no active {slot} environment at {root}: run 'install' first")
    return root / "envs" / name


# -- building and checking an environment ----------------------------------------------------------------------


def environment_python(directory):
    return Path(directory) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def unpacked_size(wheels):
    total = 0
    for path in wheels.iterdir():
        try:
            with zipfile.ZipFile(path) as archive:
                total += sum(item.file_size for item in archive.infolist())
        except (OSError, zipfile.BadZipFile):
            raise Refused("damaged", f"{path.name} is not a readable wheel") from None
    return total


def check_disk(path, needed, usage=shutil.disk_usage):
    free = usage(path).free
    if free < needed:
        raise Refused("insufficient_disk", f"{needed / 1e6:.0f} MB are needed at {path} and {free / 1e6:.0f} MB are "
                                           "free. Nothing was changed; free some space, or see 'prune'")


def identity(bundle, found):
    """What the environment consists of: the same inputs on the same Python give the same name."""
    value = {"requirements": bundle["requirements_sha256"], "profiles": bundle["profiles"],
             "python": {name: found[name] for name in ("implementation", "version", "abi", "platform", "machine")}}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def install_wheels(installer, directory, bundle_directory, work, found, any_uv):
    python = environment_python(directory)
    common = ["install", "--quiet", "--no-deps", "--no-index", "--find-links", bundle_directory / "wheels",
              "--require-hashes", "-r", bundle_directory / "requirements.txt"]
    uv = None
    if installer != "pip":
        try:
            uv = find_uv(any_uv)
        except Refused:
            if installer == "uv":
                raise
    if uv is not None:
        call([uv, "pip", *common, "--no-build", "--no-cache", "--compile-bytecode", "--python", python],
             "incompatible_abi", "installing the bundle with uv", uv_environment())
        return f"uv {call([uv, '--version'], 'defect', 'uv --version').split()[1]}"
    if installer == "uv":
        raise Refused("missing_binary", "uv is not on PATH (use --installer pip)")
    pip = pip_tool(found["executable"], work)
    env = {name: value for name, value in os.environ.items() if not name.startswith("PIP_")}
    env["PIP_CONFIG_FILE"] = os.devnull
    call([*pip, "--python", python, *common, "--only-binary=:all:", "--no-cache-dir"],
         "incompatible_abi", "installing the bundle with pip", env)
    return "pip " + call([*pip, "--version"], "defect", "pip --version").split()[1]


def doctor(directory, names, dsn_env=None):
    """The environment's own diagnosis, with ORBIT's runtime checks."""
    command = [environment_python(directory), "-I", "-m", "agentorg.install_profiles", ",".join(names), "--verify",
               "--json"]
    if dsn_env:
        command += ["--postgres-dsn-env", dsn_env]
    done = run_child(command)
    try:
        return json.loads(done.stdout)
    except ValueError:
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-4:])
        raise Refused("defect", f"the environment cannot run ORBIT (exit code {done.returncode}):\n{tail}") from None


def judge(report):
    """Refuse an environment that is wrong in itself. A service or program missing outside it is only told."""
    for item in report["profiles"]:
        for level in ("installed", "loadable", "runnable", "verified"):
            state = item[level]
            if state["state"] == "no":
                raise Refused(state["category"] or "defect", f"{item['id']} is not {level}: {state['detail']}")
            if state["state"] == "blocked":
                say(f"{item['id']} is installed but cannot be used yet: [{state['category']}] {state['detail']}")
                break


def same_packages(directory, record, report):
    if report["installation_sha256"] != record["installation_sha256"]:
        raise Refused("damaged", f"the packages of {directory.name} changed after it was installed: run 'install'")


def verification(report):
    return {"schema": "orbit-environment-verification/v1", "at": now(),
            "installation_sha256": report["installation_sha256"],
            "profiles": {item["id"]: item["verified"] for item in report["profiles"]}}


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017 - older Pythons


def installed_set(directory):
    code = ("import json,re;from importlib import metadata as m;print(json.dumps({re.sub(r'[-_.]+','-',"
            "d.metadata['Name']).lower():d.version for d in m.distributions()}))")
    return json.loads(call([environment_python(directory), "-I", "-c", code], "defect", "listing the environment"))


def build(root, bundle_directory, bundle, found, installer="auto", any_uv=False, dsn_env=None, work=None):
    """Build and check one environment; returns its directory and record. On any failure it leaves nothing."""
    name = identity(bundle, found)[:16]
    for path in sorted((root / "envs").iterdir()):
        if path.name.startswith(f"{name}-") and (path / RECORD).is_file() and not (path / INCOMPLETE).exists():
            try:
                record = read_json(path / RECORD, ENVIRONMENT_SCHEMA, ENVIRONMENT_NEEDS)
                report = doctor(path, bundle["profiles"], dsn_env)
                same_packages(path, record, report)
                judge(report)
            except Refused as exc:
                say(f"{path.name} already exists but fails its checks ({exc.category}); building a new one")
                continue
            write_json(path / VERIFICATION, verification(report))
            say(f"{path.name} already has exactly these packages and passes its checks: reused")
            return path, record, True
    check_disk(root, int(unpacked_size(bundle_directory / "wheels") * DISK_FACTOR) + DISK_MARGIN)
    number = 1
    while (root / "envs" / f"{name}-{number}").exists():
        number += 1
    # built where it will stay (scripts name their interpreter by path); the marker says it is not finished
    directory = root / "envs" / f"{name}-{number}"
    # opened for reading below, once nobody else may write to what is in it; on Windows 0o700 would close it for good
    directory.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    started = time.monotonic()
    try:
        (directory / INCOMPLETE).write_text("being built\n", encoding="utf-8")
        call([found["executable"], "-I", "-m", "venv", "--without-pip", directory], "defect",
             "creating the environment")
        close_to_others(directory)
        directory.chmod(stat.S_IMODE((root / "envs").stat().st_mode) & 0o755)  # as the umask has it
        used = install_wheels(installer, directory, bundle_directory, work, found, any_uv)
        installed = time.monotonic() - started
        packages = installed_set(directory)
        if len(packages) != len(bundle["wheels"]):
            raise Refused("missing_package", f"{len(bundle['wheels'])} wheels were given and {len(packages)} "
                                             "packages are installed")
        say("checking the new environment")
        report = doctor(directory, bundle["profiles"], dsn_env)
        judge(report)
        record = {
            "schema": ENVIRONMENT_SCHEMA, "identity": identity(bundle, found), "created_at": now(),
            "profiles": bundle["profiles"], "slot": bundle["slot"], "python": found, "installer": used,
            "packages": packages, "bundle": {name: bundle[name] for name in (
                "lock_sha256", "requirements_sha256", "profiles_sha256", "project")},
            "installation_sha256": report["installation_sha256"], "install_seconds": round(installed, 2),
            "check_seconds": round(time.monotonic() - started - installed, 2),
        }
        write_json(directory / VERIFICATION, verification(report))
        write_json(directory / RECORD, record)
        patiently((directory / INCOMPLETE).unlink)
        return directory, record, False
    except OSError as exc:
        remove_owned(directory, root)
        category = "insufficient_disk" if exc.errno == errno.ENOSPC else "policy"
        raise Refused(category, f"writing failed: {exc.strerror}") from None
    except BaseException:
        remove_owned(directory, root)
        raise


# -- commands --------------------------------------------------------------------------------------------------


def command_fetch(args):
    target = Path(args.to).expanduser().resolve()
    if target.exists() and any(target.iterdir()):
        raise Refused("policy", f"{target} is not empty")
    root = open_root(args.root, create=True)
    with locked(root, args.wait):
        recover(root)
        work = Path(tempfile.mkdtemp(dir=str(root / "work")))
        try:
            measured = make_bundle(work / "bundle", args.profiles, inspect_python(args.python), root / "wheels", work,
                                   args.any_uv)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target.rmdir()
            partial = target.with_name(f".{target.name}.part-{os.getpid()}")
            shutil.copytree(work / "bundle", partial)
            patiently(os.replace, partial, target)
        finally:
            remove_owned(work, root)
    return {"bundle": str(target), "bundle_sha256": sha256_file(target / "bundle.json"), **measured}


def command_install(args):
    root = open_root(args.root, create=True)
    with locked(root, args.wait):
        recover(root)
        found = inspect_python(args.python)
        work = Path(tempfile.mkdtemp(dir=str(root / "work")))
        try:
            measured = {"downloaded_bytes": 0}
            if args.bundle:
                if args.profiles:
                    raise Refused("usage", "a bundle already says which profiles it holds: leave out --profiles")
                source = Path(args.bundle).expanduser().resolve()
                if not args.expect_bundle:
                    say("WARNING: without --expect-bundle this bundle is checked only against itself. Whoever made it "
                        "decides which code is installed")
            else:
                source = work / "bundle"
                measured = make_bundle(source, args.profiles, found, root / "wheels", work, args.any_uv)
            bundle = check_bundle(source, found, args.expect_bundle)
            directory, record, reused = build(root, source, bundle, found, args.installer, args.any_uv,
                                              args.postgres_dsn_env, work)
            activate(root, bundle["slot"], directory.name)
        finally:
            remove_owned(work, root)
    return {"active": directory.name, "slot": record["slot"], "profiles": record["profiles"], "reused": reused,
            "python": str(environment_python(directory)), "installer": record["installer"], **measured,
            "install_seconds": 0 if reused else record["install_seconds"],
            "check_seconds": None if reused else record["check_seconds"]}


def command_status(args):
    root = open_root(args.root)
    state = active(root)
    found = []
    for path in sorted((root / "envs").iterdir()):
        complete = (path / RECORD).is_file() and not (path / INCOMPLETE).exists()
        record = read_json(path / RECORD, ENVIRONMENT_SCHEMA, ENVIRONMENT_NEEDS) if complete else {}
        roles = [f"{slot}:{'current' if entry['current'] == path.name else 'previous'}"
                 for slot, entry in state["slots"].items() if path.name in [entry["current"], *entry["previous"]]]
        found.append({"name": path.name, "complete": complete, "roles": roles, "profiles": record.get("profiles"),
                      "python": record.get("python", {}).get("version"), "created_at": record.get("created_at"),
                      "commit": record.get("bundle", {}).get("project", {}).get("commit")})
    return {"root": str(root), "slots": state["slots"], "environments": found}


def command_path(args):
    directory = current(open_root(args.root), args.slot)
    if not environment_python(directory).exists():
        raise Refused("damaged", f"{directory} has no interpreter: run 'install' or 'rollback'")
    return str(environment_python(directory))


def command_verify(args):
    root = open_root(args.root)
    with locked(root, args.wait):
        directory = current(root, args.slot)
        record = read_json(directory / RECORD, ENVIRONMENT_SCHEMA, ENVIRONMENT_NEEDS)
        report = doctor(directory, record["profiles"], args.postgres_dsn_env)
        same_packages(directory, record, report)
        judge(report)
        write_json(directory / VERIFICATION, verification(report))
    return {"verified": directory.name, "profiles": {item["id"]: item["verified"]["state"]
                                                     for item in report["profiles"]}}


def command_rollback(args):
    root = open_root(args.root)
    with locked(root, args.wait):
        state = active(root)
        entry = state["slots"].get(args.slot)
        if not entry or not entry["previous"]:
            raise Refused("usage", f"there is no earlier {args.slot} environment to go back to")
        name, left = args.to or entry["previous"][0], entry["current"]
        if name not in entry["previous"]:
            raise Refused("usage", f"{name} is not an earlier {args.slot} environment: {', '.join(entry['previous'])}")
        others = [item for item in entry["previous"] if item != name]
        if others:
            say(f"checking {name}; --to can name another one: {', '.join(others)}")
        record = read_json(root / "envs" / name / RECORD, ENVIRONMENT_SCHEMA, ENVIRONMENT_NEEDS)
        report = doctor(root / "envs" / name, record["profiles"], args.postgres_dsn_env)
        same_packages(root / "envs" / name, record, report)
        judge(report)
        state["slots"][args.slot] = {"current": name, "previous": others}
        _changed.append(f"{name} is the active {args.slot} environment now")
        write_json(root / "active.json", state)
    return {"active": name, "left": left, "python": str(environment_python(root / "envs" / name))}


def command_prune(args):
    root = open_root(args.root)
    with locked(root, args.wait):
        kept = referred(root)
        unused = [path for path in sorted((root / "envs").iterdir())
                  if ENV_NAME.match(path.name) and path.name not in kept and not path.is_symlink()]
        for path in list(unused):
            if running := users_of(path):  # after a rollback, until ORBIT is restarted
                say(f"{path.name} stays: these processes run from it: {', '.join(map(str, running))}")
                unused.remove(path)
        if args.yes:
            for path in unused:
                remove_owned(path, root)
    return {"removed" if args.yes else "would_remove": [path.name for path in unused]}


def script_of(arguments):
    """What a shell or Python was given to run, if that is a file: the first word that is no option or its value."""
    value, found = b"", []
    for word in arguments:
        if value and not (value.endswith(b"O") and word.startswith((b"-", b"+"))):
            if value.endswith(b"O"):  # a shell's -O has a value, Python's has none: this may be the script
                found.append(word)
            value = b""
            continue
        value = b""
        if not word.startswith((b"-", b"+")):
            return [*found, word]
        if re.match(rb"-[^-WXO]*c", word):  # the program itself follows, as text
            return found
        if re.fullmatch(rb"-[WX]|[-+][A-Za-z]*[oO]|--rcfile|--init-file|--check-hash-based-pycs", word):
            value = word
    return found


def users_of(directory):
    """Processes that run from this directory. Linux only; elsewhere None, for 'cannot tell'.

    Found by the program they were started as, or by a compiled module they loaded from here, which no process can
    rename. Not found: one that did both hide its name or directory and load nothing compiled; and other users' ones.
    """
    if not sys.platform.startswith("linux"):
        return None
    found, inside = [], os.fsencode(str(directory)) + b"/"

    def read(path):
        try:
            return path.read_bytes()
        except OSError:  # it ended, or belongs to somebody else
            return b""

    for path in Path("/proc").glob("[0-9]*"):
        words = read(path / "cmdline").split(b"\0")
        words = words[:1] + script_of(words[1:])
        bare = words[0] if b"/" not in words[0] else b""
        relative = [word for word in words if word not in (b"", bare) and not word.startswith(b"/")]
        if relative or bare:
            variables = dict(item.partition(b"=")[::2] for item in read(path / "environ").split(b"\0"))
            if bare:  # found on its PATH, as after 'activate'
                words.append(shutil.which(bare, path=variables.get(b"PATH", b"")) or b"")
            places = [variables.get(b"PWD", b"")]  # from where a shell started it, or from where it is
            with contextlib.suppress(OSError):
                places.append(os.readlink(os.fsencode(path / "cwd")))
            words += [found_at for place in places for word in relative  # PWD can be out of date
                      if os.path.lexists(found_at := os.path.join(place, word))]
        # through a link to the root too; the program itself is a link, to the interpreter outside
        words = [os.path.join(os.path.realpath(os.path.dirname(word)), b"") for word in words if word.startswith(b"/")]
        if any(word.startswith(inside) for word in words) or b" " + inside in read(path / "maps"):
            found.append(int(path.name))
    return sorted(found)


def command_remove(args):
    """Uninstall: everything this command made at the root, and nothing else. ORBIT's own data is not there."""
    root = open_root(args.root)
    with locked(root, args.wait):
        environments = [path for path in sorted((root / "envs").iterdir())
                        if ENV_NAME.match(path.name) and path.is_dir() and not path.is_symlink()]
        stores = [path for path in (root / "wheels").iterdir() if path.is_dir() and not path.is_symlink()]
        wheels = [path for store in stores for path in store.glob("*.whl") if path.is_file()]
        listed = {"environments": [path.name for path in environments], "wheels": len(wheels)}
        if not args.yes:
            return {"root": str(root), "would_remove": listed}
        running = users_of(root / "envs")
        if running:
            raise Refused("busy", f"these processes run from an environment here: {', '.join(map(str, running))}. "
                                  "Stop ORBIT first")
        # nothing is active from here on; root.json goes last, so an interrupted removal can be repeated
        _changed.append("the removal had begun and nothing is active: run 'remove --yes' again to finish it")
        patiently((root / "active.json").unlink, True)
        for path in [*environments, *(item for item in (root / "work").iterdir()
                                       if item.is_dir() and not item.is_symlink())]:
            remove_owned(path, root)
        for path in wheels:
            patiently(path.unlink)
        for path in [*stores, *(root / name for name in DIRECTORIES)]:
            with contextlib.suppress(OSError):  # it holds something this command did not make
                path.rmdir()
        patiently((root / "root.json").unlink)
        if os.name != "nt":  # while it is held: afterwards it may be another command's
            (root / "lock").unlink()
    with contextlib.suppress(OSError):
        if os.name == "nt":  # it deletes no file that a command has open
            (root / "lock").unlink()
        root.rmdir()
    return {"root": str(root), "removed": listed, "left": sorted(path.name for path in root.iterdir())
            if root.exists() else []}


def parser():
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)

    def add(name, text):
        found = commands.add_parser(name, help=text)
        found.add_argument("--root", default=str(default_root()), help="where the environments live")
        found.add_argument("--wait", type=float, default=600, metavar="SECONDS",
                           help="how long to wait for another command on the same root")
        found.add_argument("--postgres-dsn-env", metavar="NAME", help="variable that holds a PostgreSQL DSN to check")
        return found

    for name, text in (("fetch", "download the locked wheels into a bundle"),
                       ("install", "build, check and activate an environment")):
        item = add(name, text)
        item.add_argument("--profiles", type=lambda value: [part for part in value.split(",") if part])
        item.add_argument("--python", help="the interpreter the environment is for (default: this one)")
        item.add_argument("--any-uv", action="store_true", help=f"accept a uv other than {UV_VERSION}")
        if name == "fetch":
            item.add_argument("--to", required=True, metavar="DIR")
        else:
            item.add_argument("--bundle", metavar="DIR", help="install from this bundle, without any network")
            item.add_argument("--expect-bundle", metavar="SHA256", help="the bundle_sha256 that 'fetch' printed")
            item.add_argument("--installer", choices=("auto", "uv", "pip"), default="auto")
    add("status", "list the environments")
    for name, text in (("path", "print the active environment's interpreter"),
                       ("verify", "check the active environment again"),
                       ("rollback", "make the previous environment active")):
        item = add(name, text)
        item.add_argument("--slot", choices=("runtime", "development"), default="runtime")
        if name == "rollback":
            item.add_argument("--to", metavar="NAME", help="an earlier one by name, when the last one is damaged")
    add("prune", "list environments nothing refers to").add_argument("--yes", action="store_true", help="remove them")
    add("remove", "uninstall: list everything at the root").add_argument("--yes", action="store_true",
                                                                         help="remove all of it")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    os.umask(os.umask(0o022) | 0o022)  # nobody else may write to what this command makes
    _changed.clear()

    def stop(_signal, _frame):
        raise Interrupted

    earlier = {number: signal.signal(number, stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        result = globals()[f"command_{args.command}"](args)
    except Refused as exc:
        print(f"REFUSED [{exc.category}] {exc}", file=sys.stderr)
        return 2 if exc.category == "usage" else 3
    except OSError as exc:
        category = "insufficient_disk" if exc.errno == errno.ENOSPC else "policy"
        print(f"REFUSED [{category}] {exc.strerror}: {exc.filename or args.root}", file=sys.stderr)
        return 3
    except Interrupted:
        print(f"INTERRUPTED: {'; '.join(_changed) or 'the active environment was not changed'}", file=sys.stderr)
        return 130
    finally:
        for number, handler in earlier.items():
            signal.signal(number, handler)
    print(result if isinstance(result, str) else json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
