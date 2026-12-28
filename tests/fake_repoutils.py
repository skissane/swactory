"""Stands in for repoutils in the worker's tests. The job's model says what it does."""

import json
import os
import signal
import subprocess
import sys
import time


def main() -> int:
    model = next((arg.removeprefix("--model=") for arg in sys.argv if arg.startswith("--model=")), "")
    print("Starting é", file=sys.stderr, flush=True)
    if model == "wait":
        try:
            time.sleep(60)
        except KeyboardInterrupt:
            print("Cleaned up", file=sys.stderr)
            return 130
    if model == "stubborn":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        print("Ignoring", file=sys.stderr, flush=True)
        time.sleep(60)
    if model == "fail":
        print("Failed", file=sys.stderr)
        return 3
    if model == "long":
        print("x" * 5_000, file=sys.stderr)
        sys.stderr.buffer.write(b"\xff\n")
        print("y" * 300_000)
        return 0
    if model == "many":
        for number in range(1_200):
            print(number, file=sys.stderr)
    if model == "leak":
        # Something that outlives it, with its output still open.
        subprocess.Popen(["sleep", "60"])
    secrets = ("SWACTORY_WORKER_TOKEN", "SWACTORY_CF_ACCESS_CLIENT_SECRET")
    token = any(name in os.environ for name in secrets)
    print(json.dumps({"args": sys.argv[1:], "token": token, "stdin": sys.stdin.read()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
