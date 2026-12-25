"""Does the public package onnxruntime report home on this machine, and does its switch stop that?

Needs administrator rights. The address it reports to is pointed at this machine, so nothing leaves it: a listener counts
the connections and reads the name asked for, never a content. On Windows its event provider is recorded as well: there
the system may pass on what a program tells that provider.
"""
import csv
import json
import os
import platform
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

WINDOWS = os.name == "nt"
NAME = "mobile.events.data.microsoft.com"
HOSTS = Path(os.environ["SystemRoot"], "System32/drivers/etc/hosts") if WINDOWS else Path("/etc/hosts")
PROVIDER = "{3a26b1ff-7484-7484-7484-15261f42614d}"  # Microsoft.ML.ONNXRuntime, from its public source
SECONDS = 40
SCRIPT = """
import sys, time
import onnxruntime
if sys.argv[1] == "disabled after the import":
    onnxruntime.disable_telemetry_events()
def field(number, value):
    if isinstance(value, int):
        return bytes([number << 3, value])
    return bytes([number << 3 | 2, len(value)]) + value
def tensor(name):
    return field(1, name) + field(2, field(1, field(1, 1) + field(2, field(1, field(1, 1)))))
node = field(1, b"x") + field(2, b"y") + field(4, b"Identity")
graph = field(1, node) + field(2, b"g") + field(11, tensor(b"x")) + field(12, tensor(b"y"))
session = onnxruntime.InferenceSession(field(1, 8) + field(7, graph) + field(8, field(2, 13)),
                                       providers=["CPUExecutionProvider"])
import numpy
assert session.run(None, {"x": numpy.ones(1, numpy.float32)})[0][0] == 1
print("ran", onnxruntime.__version__, flush=True)
time.sleep(float(sys.argv[2]))
"""
asked = []


def listen(server):
    while True:
        connection, _ = server.accept()
        with connection:
            connection.settimeout(3)
            try:
                hello = connection.recv(4096)
            except OSError:
                hello = b""
            asked.append("control" if hello == b"control" else NAME if NAME.encode() in hello else "another name")


def tool(*command):
    return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=120)


def events(record, work):
    """How many events of each name the provider wrote."""
    table = work / "events.csv"
    done = tool("tracerpt", str(record), "-o", str(table), "-of", "CSV", "-y")
    if not table.exists():
        return "not readable: " + (done.stdout + done.stderr).strip()[-200:]
    counted = {}
    with open(table, encoding="utf-8", errors="replace", newline="") as stream:
        for row in csv.reader(stream):
            # the first row of a record is about the record itself
            if row and row[0].strip() not in ("Event Name", "EventTrace"):
                counted[row[0].strip()] = counted.get(row[0].strip(), 0) + 1
    return counted


def once(case):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        work = Path(directory).resolve()
        home = work / "home"
        home.mkdir()
        environment = {name: value for name, value in os.environ.items() if name != "ORT_DISABLE_TELEMETRY"
                       and not name.lower().endswith("_proxy")}  # it would connect to the proxy instead
        environment.update({name: str(home) for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                                                       "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")})
        if case == "variable set":
            environment["ORT_DISABLE_TELEMETRY"] = "1"
        record, recording = work / "events.etl", False
        if WINDOWS:
            done = tool("logman", "start", "platform-check", "-p", PROVIDER, "0xffffffffffffffff", "0xff",
                        "-o", str(record), "-ets")
            recording = done.returncode == 0
        asked.clear()
        done = subprocess.run([sys.executable, "-c", SCRIPT, case, str(SECONDS)], env=environment, cwd=work,
                              capture_output=True, text=True, timeout=300)
        time.sleep(1)
        found = {"case": case, "ran": done.stdout.strip() or done.stderr.strip()[-300:], "connections": list(asked),
                 "files_left_at_home": sorted(str(path.relative_to(home)) for path in home.rglob("*") if path.is_file())}
        if WINDOWS:
            tool("logman", "stop", "platform-check", "-ets")
            found["events_told_to_windows"] = events(record, work) if recording else "not recorded"
        return found


def main():
    before = HOSTS.read_bytes()
    server = socket.create_server(("0.0.0.0", 443))
    threading.Thread(target=listen, args=(server,), daemon=True).start()
    try:
        HOSTS.write_bytes(before.rstrip() + f"\n127.0.0.1 {NAME}\n".encode())
        with socket.create_connection((NAME, 443), timeout=5) as control:
            control.sendall(b"control")
        time.sleep(1)
        assert asked == ["control"], f"the listener does not work here: {asked}"
        print("MACHINE", platform.system(), platform.release(), platform.machine(), "control connection seen")
        for case in ("as installed", "variable set", "disabled after the import"):
            print("TELEMETRY", json.dumps(once(case)), flush=True)
    finally:
        HOSTS.write_bytes(before)


if __name__ == "__main__":
    main()
