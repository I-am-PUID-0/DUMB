"""Shared lock for serialized mutations of the live configuration."""

import threading

# Config API updates and onboarding both mutate CONFIG_MANAGER.config in place.
# Keep one reentrant lock so their validation, mutation, and persistence cannot
# interleave and overwrite each other's changes.
CONFIGURATION_WRITE_LOCK = threading.RLock()
