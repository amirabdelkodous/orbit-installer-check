"""How can a program that takes too much memory be stopped on this machine? Not for Windows."""
import platform
import resource
import subprocess
import sys
import time

MB = 2**20
GREEDY = """
import sys, time
held = []
for _ in range(20):
    held.append(bytearray(b"x") * (100 * 2**20))
    time.sleep(float(sys.argv[1]))
print("took 2000 MB")
"""


def limited(name):
    script = f"import resource\nhard = resource.getrlimit(resource.{name})[1]\n" \
             f"resource.setrlimit(resource.{name}, (500 * 2**20, hard))\n" + GREEDY
    done = subprocess.run([sys.executable, "-c", script, "0"], capture_output=True, text=True, timeout=120)
    return (done.stdout + done.stderr).strip().splitlines()[-1][:150] if done.stdout + done.stderr else done.returncode


def watched(pause):
    """The parent asks the system for the size of its child and ends it above 500 MB."""
    child = subprocess.Popen([sys.executable, "-c", GREEDY, str(pause)], stdout=subprocess.PIPE, text=True)
    most, start = 0, time.monotonic()
    while child.poll() is None:
        answer = subprocess.run(["ps", "-o", "rss=", "-p", str(child.pid)], capture_output=True, text=True).stdout
        most = max(most, int(answer.strip() or 0) // 1024)
        if most > 500:
            child.kill()
            break
        time.sleep(0.02)
    said = child.communicate()[0].strip()
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // (MB if sys.platform == "darwin" else 1024)
    return f"{'ended' if not said else 'too late: ' + said}, seen {most} MB, real peak {peak} MB, " \
           f"{time.monotonic() - start:.2f} s"


print("MACHINE", platform.system(), platform.release(), platform.machine())
# the watched ones first: the peak is the highest of all children so far
print("MEMORY watched by the parent, slow growth:", watched(0.1))
print("MEMORY watched by the parent, as fast as it can:", watched(0))
for name in ("RLIMIT_AS", "RLIMIT_DATA", "RLIMIT_RSS"):
    print(f"MEMORY {name} of 500 MB:", limited(name))
