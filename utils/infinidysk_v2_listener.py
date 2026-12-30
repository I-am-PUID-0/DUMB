"""Check socket ownership without adding host inspection privileges to DUMB."""

import os
from pathlib import Path
import subprocess
import sys

import psutil


def listens(child, port, loopback):
    allowed = {"127.0.0.1"} if loopback else {"127.0.0.1", "0.0.0.0"}
    addresses = [
        conn.laddr.ip
        for conn in child.net_connections(kind="tcp")
        if conn.status == psutil.CONN_LISTEN and conn.laddr.port == port
    ]
    return len(addresses) == 1 and addresses[0] in allowed


def owns_listener(child, port, loopback):
    try:
        return listens(child, port, loopback)
    except psutil.AccessDenied:
        # An ordinary container root cannot inspect another UID's descriptors.
        # Drop to the actual child identity, never elevate or request ptrace.
        if os.geteuid() != 0:
            return False
    uid, gid = child.uids().effective, child.gids().effective
    if uid <= 0 or gid < 0:
        return False
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).absolute()),
                str(child.pid),
                str(child.create_time()),
                str(port),
                str(int(loopback)),
            ],
            env={},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
            user=uid,
            group=gid,
            extra_groups=[],
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout == b"owned\n"


if __name__ == "__main__":
    process = psutil.Process(int(sys.argv[1]))
    if process.create_time() == float(sys.argv[2]) and listens(
        process, int(sys.argv[3]), bool(int(sys.argv[4]))
    ):
        print("owned")
