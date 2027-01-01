"""Runs all tests, independent parts at the same time. About half a minute.

Usage: python3 tests/run_all.py [RANDOM_SEED]
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
SEED = int(sys.argv[1]) if len(sys.argv) > 1 else 0
PARTS = [["test_mac.SameAnswerAsDyld"], ["test_mac.SameAnswerAsDyld"], ["test_mac.DiskImages"],
         ["test_mac.SpecialDiskImages"], ["test_mac.RealPrograms"],
         ["test_checks", "test_review", "test_cli", "test_action"]]


def run(number):
    env = dict(os.environ, PYTHONPATH=os.path.join(HERE, "..", "src"), PYTHONDONTWRITEBYTECODE="1",
               RANDOM_SEED=str(SEED + number * 1000), RANDOM_CASES="100")
    start = time.time()
    done = subprocess.run([sys.executable, "-m", "unittest", *PARTS[number]], cwd=HERE, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    return PARTS[number], done.returncode, done.stdout, time.time() - start


def main():
    failed = False
    with ThreadPoolExecutor(len(PARTS)) as pool:
        for names, code, text, seconds in pool.map(run, range(len(PARTS))):
            print("=== %s: %s, %d s" % (" ".join(names), "FAILED" if code else "ok", seconds))
            lines = text.strip().splitlines()
            print("\n".join(lines if code else [x for x in lines if "random" in x or "wrong" in x or x.startswith(("Ran", "OK"))]))
            failed = failed or bool(code)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
