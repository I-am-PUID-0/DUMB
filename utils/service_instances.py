"""Read-only service identities. Setup selections are not registrations."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum, auto


class Provider(Enum):
    LOCAL = auto()
    EXTERNAL_API = auto()


class Action(Enum):
    INSPECT = auto()
    CONFIGURE = auto()
    PROCESS_CONTROL = auto()
    UPDATE = auto()


@dataclass(frozen=True, slots=True)
class ServiceInstance:
    """A reference, never a config, display label, credential or endpoint.

    Local keys are native instance names scoped to the family. External keys
    are opaque registry IDs, unique across families. Neither is a process name.
    """

    provider: Provider
    service_key: str
    key: str

    def __post_init__(self):
        # Preserve native map keys verbatim, including blank legacy names.
        # Only enrolled services require a nonblank opaque registry key.
        if (
            not isinstance(self.provider, Provider)
            or not isinstance(self.service_key, str)
            or not self.service_key.strip()
            or not isinstance(self.key, str)
            or (self.provider is Provider.EXTERNAL_API and not self.key.strip())
        ):
            raise ValueError("Invalid service identity.")

    def actions(
        self, *, supported: Iterable[Action], granted: Iterable[Action]
    ) -> frozenset[Action]:
        """Intersect explicit provider support and caller grants, never infer access."""
        ceiling = (
            {Action.INSPECT, Action.CONFIGURE}
            if self.provider is not Provider.LOCAL
            else set(Action)
        )
        return frozenset(ceiling.intersection(supported, granted))


def inventory(
    config: Mapping,
    families: Iterable[str],
    *,
    enrolled: Iterable[ServiceInstance] = (),
) -> tuple[ServiceInstance, ...]:
    """Collect enabled local instances in config order, then explicitly enrolled peers.

    Callers supply the supported family order. Never walk arbitrary config
    branches for services: those can include setup-only references.
    """
    allowed = dict.fromkeys(families)
    result = []
    for family in allowed:
        block = config.get(family)
        instances = block.get("instances") if isinstance(block, dict) else None
        if not isinstance(instances, dict):
            continue
        for name, settings in instances.items():
            if isinstance(settings, dict) and settings.get("enabled"):
                result.append(ServiceInstance(Provider.LOCAL, family, name))

    seen = set()
    for instance in enrolled:
        if instance.provider is not Provider.EXTERNAL_API or instance.key in seen:
            raise ValueError("Conflicting external service identity.")
        seen.add(instance.key)
        if instance.service_key in allowed:
            result.append(instance)
    return tuple(result)


def local_arr_options(config: Mapping, families: Iterable[str]) -> list[dict[str, str]]:
    """Keep the legacy setup wire format. Enrollment alone never selects a target."""
    return [
        {
            "value": f"{row.service_key}.{row.key}",
            "label": f"{row.service_key.capitalize()} — {row.key}",
        }
        for row in inventory(config, families)
    ]
