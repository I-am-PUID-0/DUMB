"""Target-only compatibility for the newly declared managed bind selector."""

from __future__ import annotations

import copy
import re

from utils.integration_ownership import fingerprint

_HASH = re.compile(r"[a-f0-9]{64}")


def _legacy_binding_variants(settings):
    # A legacy digest must prove the *entire* old object lacked this field.
    # Explicit loopback selectors and all other listener choices stay strict.
    if not isinstance(settings, dict) or settings.get("bind_address") != "0.0.0.0":
        return
    legacy = copy.deepcopy(settings)
    legacy.pop("bind_address")
    yield legacy
    environment = legacy.get("env")
    if isinstance(environment, dict) and environment.get("BIND_ADDRESS") == "0.0.0.0":
        # Old managed launches always rendered loopback. Early failed attempts
        # had not rendered that key yet. Neither variant touches native files.
        previous_launch = copy.deepcopy(legacy)
        previous_launch["env"]["BIND_ADDRESS"] = "127.0.0.1"
        yield previous_launch
        before_launch = copy.deepcopy(legacy)
        before_launch["env"].pop("BIND_ADDRESS")
        yield before_launch


def target_identity_matches(settings, expected):
    if (
        not isinstance(settings, dict)
        or not isinstance(expected, str)
        or not _HASH.fullmatch(expected)
    ):
        return False
    if fingerprint(settings) == expected:
        return True
    return any(
        fingerprint(legacy) == expected for legacy in _legacy_binding_variants(settings)
    )


def legacy_target_identity_matches(settings, expected):
    return isinstance(expected, str) and any(
        fingerprint(legacy) == expected for legacy in _legacy_binding_variants(settings)
    )


def _target_node(path):
    return len(path) == 3 and tuple(path[:2]) == ("cleanuparr", "instances")


def configuration_identity_matches(path, value, expected):
    if fingerprint(value) == expected:
        return True
    return _target_node(path) and target_identity_matches(value, expected)


def target_state_identity_matches(path, state, expected):
    if fingerprint(state) == expected:
        return True
    if not _target_node(path) or state.get("present") is not True:
        return False
    for legacy in _legacy_binding_variants(state.get("value")):
        projected = {**state, "value": legacy}
        if fingerprint(projected) == expected:
            return True
    return False
