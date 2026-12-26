"""Isolated descriptor reader for configured unprivileged DUMB processes.

Launched by Inventory as the service UID/GID with no extra groups or controller
environment. Requests describe already scoped PIDs and generation stamps, never
commands, filenames to open, ports or addresses to query. Keep the dependency
surface minimal: this can run on each network sample when Docker denies root
access to another UID's proc links.
"""

import json
import os
import sys


def _generation(directory):
    with open(directory + "/stat", "rb") as stream:
        fields = stream.read(16384).rsplit(b")", 1)[1].split()
    return int(fields[1]), int(fields[19])


def read_links(request):
    output = {}
    budget = 32768
    sensitive = set(request["sensitive"])
    for pid, expected in request["targets"].items():
        if not pid.isdecimal():
            continue
        directory = "/proc/" + pid
        try:
            if _generation(directory) != tuple(expected):
                continue
            image = os.readlink(directory + "/exe")
            links = {}
            if request["fds"]:
                with os.scandir(directory + "/fd") as descriptors:
                    for entry in descriptors:
                        if not budget:
                            break
                        budget -= 1
                        try:
                            link = os.readlink(entry.path).removesuffix(" (deleted)")
                        except FileNotFoundError:
                            continue
                        if link in sensitive or link.startswith("socket:["):
                            links[entry.name] = link
            if _generation(directory) == tuple(expected):
                output[pid] = [image, links]
        except (OSError, ValueError, IndexError):
            continue
    return output, budget


if __name__ == "__main__":
    json.dump(read_links(json.load(sys.stdin)), sys.stdout)
