"""Present the fields needed by one action without duplicating every form."""

from utils.arrangement_catalog import MEDIA_KEYS, silo_protection_fields

AUTH = {
    "api_key",
    "username",
    "password",
    "admin_username",
    "admin_password",
    "settings_session",
    "settings_token",
}
ADOPTION = {"adopt_existing", "adoption_preview_id"}
PROBES = {"workflow_probe", "workflow_preview_id", "workflow_cleanup", "consumer_paths"}
SILO_ACTION_FIELDS = {
    "account": {"admin_username", "admin_email", "admin_password", "api_key"},
    "libraries": {"libraries", "api_key"},
    "protection": {
        "api_key",
        "save_protection_key",
        "disable_empty_trash",
        "disable_autoscan",
    },
}


def silo_protection_proof(action):
    evidence = action.get("evidence")
    if (
        not isinstance(evidence, dict)
        or evidence.get("runtime_verified") is not True
        or evidence.get("restart_required") is not False
        or action.get("pending_protection_restart") is not None
        or not isinstance(evidence.get("setting_changes"), list)
    ):
        return False
    expected = {"scanner.empty_trash_after_scan", "autoscan.enabled"}
    found = set()
    for row in evidence["setting_changes"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("key"), str)
            or row["key"] not in expected
            or row["key"] in found
        ):
            return False
        if (
            row.get("current") is not False
            or row.get("requested") is not False
            or row.get("state") not in {"changed", "unchanged"}
        ):
            return False
        found.add(row["key"])
    return found == expected


def action_fields(action, fields):
    source, name = action["source"], action["action"]
    scoped = [field for field in fields if field.get("resource_id") == source]
    selected = []
    for field in scoped:
        suffix = field["key"].removeprefix(source + "::")
        if action.get("service_key") == "silo" and name in SILO_ACTION_FIELDS:
            keep = suffix in SILO_ACTION_FIELDS[name]
        elif action.get("service_key") == "chaptarr" and name != "consumer_paths":
            keep = (name == "book_roots" and suffix.endswith("_profile")) or (
                name == "book_notifications" and suffix == "audiobookshelf_api_key"
            )
        elif name == "workflow_test":
            keep = suffix in {
                "workflow_probe",
                "workflow_preview_id",
                "workflow_cleanup",
            }
        elif name == "consumer_paths":
            keep = suffix == "consumer_paths"
        elif (
            action.get("service_key") == "riven_backend"
            and name == "backend_connection"
        ):
            keep = suffix == "api_key"
        elif (
            action.get("service_key") == "riven_backend" and name == "media_connection"
        ):
            keep = suffix in AUTH | ADOPTION | {"media_server", "external_media"}
        elif action.get("service_key") == "traefik_proxy_admin" and name == "account":
            keep = suffix in AUTH
        elif (
            action.get("service_key") == "traefik_proxy_admin"
            and name == "proxy_routes"
        ):
            keep = suffix in AUTH | ADOPTION | {
                "route_domains",
                "route_services",
                "authorize_public_exposure",
            }
        elif suffix in PROBES:
            keep = False
        elif name == "external_ready":
            keep = False
        elif name == "nntp":
            keep = suffix in AUTH | {
                "nntp",
                "nntp_source",
                "nntp_connections",
                "allow_private_nntp",
            }
        elif name == "import_layout":
            keep = suffix in AUTH | {"import_strategy", "import_dir"}
        elif name.startswith("provider."):
            provider = name.partition(".")[2]
            keep = suffix in AUTH | ADOPTION | {
                "root_folder",
                "new_root_folder",
                "quality_profile",
                "metadata_profile",
            } or suffix.startswith(provider + "::")
        elif name == "arr_connections":
            keep = suffix in AUTH | {"arr_instances"}
        elif name == "arr_connection":
            keep = suffix in AUTH | ADOPTION | {
                "sync_level",
                "enable_integrations",
            } or suffix.startswith(str(action.get("target")) + "::")
            if (
                action.get("service_key") == "prowlarr"
                and action.get("target") == "chaptarr"
                and suffix in ADOPTION
            ):
                keep = False
            if action.get("service_key") == "bazarr" and suffix in {
                "language_profile",
                "languages",
            }:
                keep = True
        elif name == "indexers":
            keep = suffix in AUTH | ADOPTION | {"indexers"} or suffix.startswith(
                "indexer::"
            )
        elif name == "arr_preferences":
            keep = suffix in AUTH | ADOPTION | {
                "root_folder",
                "quality_profile",
                "metadata_profile",
            }
        elif name == "subtitle_providers":
            keep = suffix in AUTH | ADOPTION | {"providers"} or suffix.startswith(
                "provider::"
            )
        elif action.get("service_key") == "altmount" and name == "account":
            keep = suffix in AUTH | {"create_admin"}
        elif action.get("service_key") == "altmount" and name == "webdav":
            keep = suffix in AUTH | ADOPTION | {
                "webdav_username",
                "webdav_password",
                "restart_after_config",
                "acknowledge_external_consumers",
            }
        elif name == "metadata" and action.get("service_key") == "pulsarr":
            keep = suffix == "tmdb_token"
        elif name in {"runtime", "plex_notifications"}:
            keep = False
        else:
            keep = True
        if keep:
            selected.append(field["key"])
    return selected


def bind_action_fields(record):
    fields = record.get("arrangement_schema", {}).get("fields", [])
    resources = {row["id"]: row for row in record.get("services", [])}
    for resource in resources.values():
        if resource.get("service_key") == "silo" and not resource.get("external"):
            for definition in silo_protection_fields(resource):
                previous = next(
                    (field for field in fields if field["key"] == definition["key"]),
                    None,
                )
                if previous is None:
                    fields.append(definition)
                else:
                    previous.update(definition)
    for field in fields:
        resource = resources.get(field.get("resource_id"), {})
        if (
            field.get("type") == "libraries"
            and resource.get("service_key") in MEDIA_KEYS
        ):
            field["path_browser"] = not bool(resource.get("external"))
            if resource.get("service_key") == "silo":
                field["requires_scan_on_create"] = True
    for action in record.get("actions", []):
        if action.get("service_key") == "silo" and action.get("action") == "protection":
            action.update(
                automation="after_input",
                previewable=True,
                explicit_consent=True,
                requires_runtime_verification=True,
                required_setting_keys=[
                    "scanner.empty_trash_after_scan",
                    "autoscan.enabled",
                ],
                consent_scope="DUMB changes only the settings you agree to. It does not restart Silo, cancel scans or enable DUMB's protection policy.",
            )
            if action.get("verification") == "passed" and not silo_protection_proof(
                action
            ):
                action["verification"] = "stale"
        action["input_fields"] = action_fields(action, fields)
