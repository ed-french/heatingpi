"""Run every tests/test_*.py, each in its own process, and report which passed.

Usage, from the repo root, on the dev machine or on the Pi (with the service stopped
or not; the tests use mock GPIO pins, fake HTTP servers and never touch the relays):
    .venv/bin/python tests/run_all.py           # Pi / Linux
    .venv/Scripts/python.exe tests/run_all.py   # Windows

Each test exits 0 if all its checks pass. The tests never send real notifications:
they set settings.NOTIFY_URL to "" or to a fake local server.
"""
import glob
import os
import subprocess
import sys

TIMEOUT_S = 180

here = os.path.dirname(os.path.abspath(__file__))
env = dict(os.environ, GPIOZERO_PIN_FACTORY="mock", PYTHONUNBUFFERED="1")
failed = []
for path in sorted(glob.glob(os.path.join(here, "test_*.py"))):
    name = os.path.basename(path)
    try:
        r = subprocess.run([sys.executable, "-u", path], env=env, capture_output=True,
                           text=True, timeout=TIMEOUT_S)
        ok = r.returncode == 0
        out = r.stdout + r.stderr
    except subprocess.TimeoutExpired as e:
        ok = False
        out = f"timed out after {TIMEOUT_S} s\n{e.stdout or ''}"
    summary = [line for line in out.splitlines() if line.endswith("passed")]
    print(f"{'PASS' if ok else 'FAIL'}  {name:22} {summary[-1] if summary else ''}", flush=True)
    if not ok:
        failed.append(name)
        print("".join(f"      {line}\n" for line in out.splitlines() if not line.startswith("PASS")))

print(f"\n{'All tests passed' if not failed else 'FAILED: ' + ', '.join(failed)}")
sys.exit(1 if failed else 0)
