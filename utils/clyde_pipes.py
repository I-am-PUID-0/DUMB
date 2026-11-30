"""Capture a demoted Clyde supervisor without reopening controller-owned pipes."""

import io
import os
import subprocess


def clyde_popen(command, *, capture_uid, capture_gid, **kwargs):
    """Preserve Popen capture semantics and transfer pipe ownership before exec.

    Supervisor opens /dev/stdout and /dev/stderr for its application child.
    A root-created mode-0600 pipe cannot be reopened by the demoted service,
    although its inherited descriptor remains writable. Only root-to-service
    PIPE captures need this adapter; explicit file targets remain caller-owned.
    """
    uid, gid = int(capture_uid), int(capture_gid)
    captured = [
        name for name in ("stdout", "stderr") if kwargs.get(name) == subprocess.PIPE
    ]
    if os.geteuid() != 0 or uid == 0 or not captured:
        return subprocess.Popen(command, **kwargs)
    text_mode = bool(
        kwargs.get("text")
        or kwargs.get("universal_newlines")
        or kwargs.get("encoding") is not None
        or kwargs.get("errors") is not None
    )
    buffering = kwargs.get("bufsize", -1)
    if buffering is None or (text_mode and buffering == 1):
        buffering = -1
    descriptors = set()
    readers = {}
    try:
        for name in captured:
            read_fd, write_fd = os.pipe()
            descriptors.update((read_fd, write_fd))
            os.fchmod(write_fd, 0o600)
            os.fchown(write_fd, uid, gid)
            binary = io.open(read_fd, "rb", buffering=buffering)
            descriptors.remove(read_fd)
            try:
                reader = (
                    io.TextIOWrapper(
                        binary,
                        encoding=kwargs.get("encoding"),
                        errors=kwargs.get("errors"),
                    )
                    if text_mode
                    else binary
                )
            except BaseException:
                binary.close()
                raise
            readers[name] = reader
            kwargs[name] = write_fd
        process = subprocess.Popen(command, **kwargs)
        for name, reader in readers.items():
            setattr(process, name, reader)
        return process
    except BaseException:
        for reader in readers.values():
            reader.close()
        raise
    finally:
        # Includes every parent writer and any read descriptor whose wrapping
        # failed. Closing writers here is necessary for normal EOF detection.
        for descriptor in descriptors:
            try:
                os.close(descriptor)
            except OSError:
                pass
