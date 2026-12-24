#!/venv/bin/python -I
"""Bounded, local resource samples. Never print service names or error details."""

import argparse
import json
import os
from pathlib import Path
import time

import psutil

PHASES = (
    "initializing",
    "preinstalling",
    "starting_services",
    "stabilizing",
    "ready",
    "degraded",
    "recovery_required",
    "shutting_down",
)


def startup(path):
    # Read only the startup state, never the config or the detailed log.
    try:
        with path.open("rb") as stream:
            data = json.loads(stream.read(1024 * 1024))
        if not isinstance(data, dict):
            return {}
        return data
    except (OSError, ValueError, RecursionError):
        return {}


def snapshot(path=Path("/healthcheck/startup_state.json")):
    state = startup(path)
    phase = state.get("phase")
    expected = state.get("expected_services")
    failures = state.get("failures")
    count = threads = rss = skipped = 0
    # The normal image uses tini as PID 1. Restrict sampling to its tree.
    for process in psutil.Process(1).children(recursive=True):
        if process.pid == os.getpid():
            continue
        try:
            memory = process.memory_info().rss
            thread_count = process.num_threads()
        except psutil.Error:
            skipped += 1
            continue
        count += 1
        threads += thread_count
        rss += memory
    return {
        "unix_time": int(time.time()),
        "phase": phase if phase in PHASES else "unknown",
        "expected": len(expected) if isinstance(expected, list) else None,
        "failures": len(failures) if isinstance(failures, dict) else None,
        "processes": count,
        "threads": threads,
        "skipped": skipped,
        "rss_mib": round(rss / 1024**2, 1),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--samples", type=int, default=1, choices=range(1, 61), metavar="1-60"
    )
    parser.add_argument(
        "--interval", type=int, default=5, choices=range(1, 61), metavar="1-60"
    )
    args = parser.parse_args()
    for index in range(args.samples):
        if index:
            time.sleep(args.interval)
        print(json.dumps(snapshot()), flush=True)
