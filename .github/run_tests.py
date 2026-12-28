"""The whole test suite, one process per test file, as many at once as the
computer has cores. Same tests as `python -m unittest`, several times faster.

Usage: python .github/run_tests.py [--skip NAME ...] [--job N/JOBS]

--skip leaves a file out (CI: the real mpv tests, which have their own job).
--job runs only this CI job's share, N counted from 0.
"""

import argparse
import os
import pathlib
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_files(skip=()):
    """Test modules, the ones with most tests first: a long one started last
    would keep a single core busy at the end."""
    files = [f for f in (ROOT / "tests").glob("test_*.py") if f.stem not in skip]
    return [f.stem for f in sorted(files, key=lambda f: (-f.read_text("utf-8").count("def test_"), f.stem))]


def run(name):
    start = time.monotonic()
    p = subprocess.run([sys.executable, "-m", "unittest", f"tests.{name}"], cwd=ROOT, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return name, p.returncode, time.monotonic() - start, p.stdout.decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip", action="append", default=[])
    ap.add_argument("--job", default="0/1")
    args = ap.parse_args()
    job, jobs = map(int, args.job.split("/"))
    files = test_files(args.skip)[job::jobs]
    sys.stdout.reconfigure(errors="replace")  # Windows' cp1252 can't print every title
    workers = os.cpu_count() or 2
    start, count, skipped, failed = time.monotonic(), 0, 0, []
    print(f"{len(files)} test files, {workers} at a time", flush=True)
    with ThreadPoolExecutor(workers) as pool:
        for done in as_completed([pool.submit(run, f) for f in files]):
            name, code, seconds, out = done.result()
            ran = re.search(r"^Ran (\d+) tests? in", out, re.M)
            count += int(ran[1]) if ran else 0
            skips = re.search(r"skipped=(\d+)", out)
            skipped += int(skips[1]) if skips else 0
            # No "Ran" line: the file died before its end, whatever it returned.
            ok = code == 0 and ran
            print(f"{'ok  ' if ok else 'FAIL'} {seconds:6.1f}s  {name}", flush=True)
            if not ok:
                failed.append(name)
                print(out, flush=True)
    print(f"\nRan {count} tests in {time.monotonic() - start:.1f}s (skipped {skipped})")
    if failed:
        print("FAILED: " + " ".join(sorted(failed)))
    return 1 if failed or not count else 0


if __name__ == "__main__":
    sys.exit(main())
