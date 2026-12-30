"""Shared rclone argv projection for launch and running-owner verification."""


def without_log_file(command):
    """DUMB captures file logs itself when a subprocess logger is attached."""
    result = []
    parts = iter(command)
    for part in parts:
        if part == "--log-file":
            next(parts, None)
        elif not part.startswith("--log-file="):
            result.append(part)
    return result
