"""Serialize only receipt I/O; retain every underlying private-file guard."""

from __future__ import annotations

import threading

from utils.integration_ownership import read_ownership, write_ownership

_RECEIPT_IO_LOCK = threading.RLock()


def read_receipt(path, *, owner_ids=()):
    with _RECEIPT_IO_LOCK:
        return read_ownership(path, owner_ids=owner_ids)


def write_receipt(path, record):
    with _RECEIPT_IO_LOCK:
        write_ownership(path, record)
