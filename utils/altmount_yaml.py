"""Keep AltMount's RFC 3339 timestamps intact across native YAML edits."""

import re
from datetime import datetime

import yaml
from ruamel.yaml import YAML

_TIMESTAMP = "tag:yaml.org,2002:timestamp"


class _AltMountLoader(yaml.SafeLoader):
    """Do not convert timestamps to datetimes: that loses nanoseconds and 'T'."""


_AltMountLoader.add_constructor(_TIMESTAMP, _AltMountLoader.construct_scalar)


def load_altmount_yaml(stream):
    return yaml.load(stream, Loader=_AltMountLoader)


def altmount_yaml_parser(*, round_trip=False):
    """Give the service editor and WebDAV setup the same scalar policy."""
    parser = YAML(typ="rt" if round_trip else "safe")

    # Register on a subclass, never on ruamel's shared constructor.
    class AltMountConstructor(parser.Constructor):
        pass

    AltMountConstructor.add_constructor(
        _TIMESTAMP, AltMountConstructor.construct_scalar
    )
    parser.Constructor = AltMountConstructor
    return parser


def repair_provider_times(data: dict) -> bool:
    """Repair only the datetime format emitted by earlier PyYAML syncs."""
    providers = data.get("providers")
    if not isinstance(providers, list):
        return False

    changed = False
    for provider in providers:
        if not isinstance(provider, dict):
            continue
        value = provider.get("last_speed_test_time")
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{6})?[+-][0-9]{2}:[0-5][0-9]",
            value,
        ):
            continue
        try:
            datetime.fromisoformat(value)
        except ValueError:
            continue
        provider["last_speed_test_time"] = value.replace(" ", "T")
        changed = True
    return changed
