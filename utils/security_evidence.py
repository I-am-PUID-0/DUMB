"""Project findings against the latest committed samples, not the review queue."""

_EVENTS = frozenset(
    {
        "connection-burst",
        "listener-widened",
        "first-seen-network",
        "first-seen-processes",
        "account-change",
        "privileged-group-change",
        "account-removal",
        "settings-changed",
        "repeated-signin-failure",
    }
)


def annotate_findings(rows, samples, inventory, *, guest, listeners_only, now):
    """Annotate detached response rows only. Never infer absence from lost coverage."""
    indexes = {}
    for finding in rows:
        if finding["section"] != "findings":
            continue
        rule = finding["rule"]
        if rule in _EVENTS or rule.startswith("sensor."):
            finding["observation_state"] = "event"
            continue
        finding["observation_state"] = "unknown"
        section = finding.get("evidence_section")
        key = finding.get("evidence_key")
        if not key or section not in samples or section not in inventory:
            continue
        if not guest and (
            finding.get("guest_process") or finding["service"] == "LXC guest"
        ):
            continue
        if (
            section == "network"
            and listeners_only
            and finding.get("direction") not in {"listener", "bound"}
        ):
            continue
        stamp, deadline, complete = samples[section]
        if now >= deadline or stamp < finding["last_seen"]:
            continue
        if section not in indexes:
            indexes[section] = {(r["service"], r["key"]): r for r in inventory[section]}
        item = indexes[section].get((finding["service"], key))
        # The same measured bytes can disagree with one reference, or both.
        # A separately reported baseline change must not hide a package match.
        if rule == "controller-package-mismatch":
            if (
                not item
                or item.get("state") != "present"
                or not item.get("fingerprint")
            ):
                continue
            if item.get("package_state") == "mismatch":
                state = "current"
            elif complete and item.get("package_state") == "matched":
                state = "historical"
            else:
                continue
        elif (
            rule == "executable-integrity"
            and item
            and item.get("rule") == "controller-package-mismatch"
            and item.get("fingerprint")
            and type(item.get("baseline_changed")) is bool
        ):
            if item["baseline_changed"]:
                state = "current"
            elif complete:
                state = "historical"
            else:
                continue
        elif item and item.get("rule") == rule:
            state = "current"
        elif item and (
            # A row exposes one rule. A different rule can hide a
            # simultaneous condition rather than disproving it.
            item.get("rule")
            or item.get("result") == "unknown"
            or item.get("state") == "unavailable"
            or (
                rule == "executable-integrity"
                and item.get("state") == "present"
                and not item.get("fingerprint")
            )
        ):
            continue
        elif section == "posture" and item and item.get("result") == "pass":
            state = "historical"
        elif not complete or (section in {"posture", "integrity"} and not item):
            continue
        else:
            state = "historical"
        finding["observation_state"] = state
        finding["observation_at"] = stamp
