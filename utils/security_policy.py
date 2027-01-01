"""Bounded operator policy and the optional, assertion-only sensor protocol."""

import ipaddress
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Severity = Literal["info", "low", "medium", "high", "critical"]
RANK = {
    label: n for n, label in enumerate(("info", "low", "medium", "high", "critical"))
}
SECTIONS = ("processes", "network", "accounts", "posture", "integrity", "files")


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    profile: Literal["disabled", "minimal", "standard", "enhanced", "custom"] = (
        "disabled"
    )
    processes_sec: int = Field(default=0, ge=0, le=604800)
    network_sec: int = Field(default=0, ge=0, le=604800)
    accounts_sec: int = Field(default=0, ge=0, le=604800)
    posture_sec: int = Field(default=0, ge=0, le=604800)
    integrity_sec: int = Field(default=0, ge=0, le=604800)
    files_sec: int = Field(default=0, ge=0, le=604800)
    integrity_hour: int = Field(default=-1, ge=-1, le=23)
    lxc_guest: bool = False
    provider_dns: bool = False
    expanded: bool = False
    audit: bool = False
    baseline: bool = False
    sensors: bool = False
    sensitivity: Literal["balanced", "strict", "high_only"] = "balanced"
    notify: Literal["off", "medium", "high", "critical"] = "off"
    cooldown_min: int = Field(default=30, ge=1, le=1440)
    history_days: int = Field(default=0, ge=0, le=365)
    audit_days: int = Field(default=90, ge=1, le=365)
    findings_days: int = Field(default=90, ge=1, le=365)
    max_mb: int = Field(default=150, ge=1)

    @model_validator(mode="after")
    def intervals(self):
        # The integer request may fit the runtime's decimal conversion limit
        # while the larger byte count in the JSON overview would not.
        try:
            str(self.max_mb * 1024 * 1024)
        except ValueError:
            raise ValueError("Storage budget cannot be represented in bytes") from None
        if self.lxc_guest and not self.enabled:
            raise ValueError("Disabled monitoring cannot include the guest")
        if self.provider_dns and (
            self.profile in {"disabled", "minimal"}
            or (self.profile == "custom" and not self.network_sec)
        ):
            raise ValueError("Provider checks need scheduled network monitoring")
        if self.sensors and not self.processes_sec:
            raise ValueError("Sensor scope requires process monitoring")
        for section, minimum in zip(SECTIONS, (2, 2, 60, 60, 300, 15)):
            if 0 < self.interval(section) < minimum:
                raise ValueError("Below minimum interval")
        return self

    def interval(self, section):
        return getattr(self, section + "_sec")

    @property
    def enabled(self):
        return self.profile != "disabled"


PRESETS = {
    "disabled": Policy(),
    "minimal": Policy(
        profile="minimal",
        processes_sec=30,
        accounts_sec=900,
        posture_sec=21600,
        audit=True,
        audit_days=30,
        findings_days=30,
        max_mb=25,
    ),
    "standard": Policy(
        profile="standard",
        processes_sec=5,
        network_sec=10,
        accounts_sec=300,
        posture_sec=3600,
        integrity_sec=86400,
        audit=True,
        baseline=True,
        history_days=7,
    ),
    "enhanced": Policy(
        profile="enhanced",
        processes_sec=2,
        network_sec=2,
        accounts_sec=60,
        posture_sec=900,
        integrity_sec=21600,
        files_sec=15,
        audit=True,
        baseline=True,
        expanded=True,
        history_days=30,
        audit_days=180,
        findings_days=180,
        max_mb=500,
    ),
}


def parse_policy(data):
    if not isinstance(data, dict) or "profile" not in data:
        raise ValueError("Specify an explicit profile")
    policy = Policy.model_validate(data)
    if policy.profile == "custom":
        return policy
    options = {"lxc_guest": policy.lxc_guest, "provider_dns": policy.provider_dns}
    # A storage budget is independent of collection cadence. Omission must
    # keep each preset's own default, not the model's Standard default.
    if policy.enabled and "max_mb" in data:
        options["max_mb"] = policy.max_mb
    preset = PRESETS[policy.profile].model_copy(update=options)
    if set(data) - {"profile", *options} and policy != preset:
        raise ValueError("Use custom for overrides")
    return preset


class SensorEvent(BaseModel):
    """Never accept a caller-defined message, path, command, rule or URL."""

    model_config = ConfigDict(extra="forbid", strict=True)
    installation_id: str
    event_id: str
    timestamp: int
    service: str = Field(min_length=1, max_length=128)
    kind: Literal[
        "execution", "file_access", "connection", "advisory", "reputation", "heartbeat"
    ]
    severity: Severity
    indicator: str | None = Field(default=None, max_length=48)
    pid: int | None = Field(default=None, ge=1, le=2**31 - 1)
    operation: Literal["open", "read", "write", "execute", "connect"] | None = None
    target: (
        Literal["configuration", "credential", "executable", "media", "other"] | None
    ) = None

    def observation(self, now, installation_id, services):
        if (
            self.installation_id != installation_id
            or self.service not in services
            or abs(self.timestamp - now) > 300
            or str(UUID(self.event_id)) != self.event_id
        ):
            raise ValueError("Invalid scope or stale sensor event")
        if self.kind == "reputation":
            if "%" in (self.indicator or ""):
                raise ValueError("Unexpected zone")
            ipaddress.ip_address(self.indicator or "")
        elif self.kind == "advisory":
            if not re.fullmatch(r"CVE-[0-9]{4}-[0-9]{4,12}", self.indicator or ""):
                raise ValueError("Expected CVE identifier")
        elif self.indicator is not None:
            raise ValueError("Unexpected indicator")
        return {
            **self.model_dump(
                exclude={"installation_id", "event_id"}, exclude_none=True
            ),
            "key": self.event_id,
            "rule": "sensor." + self.kind if self.kind != "heartbeat" else "",
            "summary": "External sensor reported " + self.kind.replace("_", " "),
            "source": "external sensor",
            "confidence": "external assertion, not independently verified",
            "remediation": "Confirm the affected instance, version and evidence at the sensor before taking action.",
        }
