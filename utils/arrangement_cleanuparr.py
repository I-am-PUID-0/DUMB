"""Setup-action adapter for exact Cleanuparr Arr connections and opt-outs."""

from __future__ import annotations

import copy

from utils.arrangement_http import ApiClient, ApiError
from utils.arrangement_external import resolve_target, target_family
from utils.cleanuparr_settings import (
    ARR_TYPES,
    CleanuparrSetupError,
    NATIVE_SECRET_PLACEHOLDER,
    _arr_instances,
    _object,
    _request,
    _rows,
    authenticated_client,
    arr_connection,
    reconcile_connection,
    retire_connections,
)
from utils.integration_ownership import write_ownership


def apply_cleanuparr_action(
    action,
    config,
    payload,
    operation="apply",
    *,
    client_factory=ApiClient,
    target_ids=None,
    manager=None,
):
    source = action.get("source", "")
    if not source.startswith("cleanuparr."):
        return None
    instance = source.partition(".")[2]
    settings = ((config.get("cleanuparr") or {}).get("instances") or {}).get(
        instance
    ) or {}
    values = (payload.get("arrangement") or {}).get("values") or {}
    selected = values.get(source + "::arr_instances", settings.get("arr_instances"))
    if (
        not isinstance(selected, list)
        or len(selected) > 50
        or any(not isinstance(item, str) for item in selected)
    ):
        return {
            "execution": "waiting_input",
            "verification": "not_checked",
            "reason": "Choose exact Arr assignments or an explicit empty selection.",
            "missing_inputs": [source + "::arr_instances"],
            "retryable": False,
        }
    read_only = operation in {"preview", "inspect", "verify", "recheck"}
    try:
        client, path, state = authenticated_client(
            instance, settings, bootstrap=not read_only, client_factory=client_factory
        )
        chosen = (
            [action["target"]]
            if action.get("target")
            else [item for item in selected if target_ids is None or item in target_ids]
        )
        outcomes, changed = [], False
        for identity in chosen:
            if identity not in selected:
                if read_only:
                    owned = (state.get("connections") or {}).get(identity) or {}
                    rows = _rows(
                        _object(
                            _request(
                                client,
                                "GET",
                                f"/api/configuration/{owned.get('app', '')}",
                            )
                        ).get("instances")
                    )
                    current = next(
                        (row for row in rows if row.get("id") == owned.get("id")), None
                    )
                    if current and current.get("enabled"):
                        raise CleanuparrSetupError(
                            "Apply the removed assignment to disable its verified owned connection."
                        )
                else:
                    retire_connections(
                        client, state, set(selected), target_ids={identity}
                    )
                    write_ownership(path, state)
                outcomes.append({"target": identity, "retired": True})
                continue
            if identity.startswith("external_arr."):
                target = resolve_target(
                    payload,
                    identity,
                    client_factory=client_factory,
                    require_write=not read_only,
                )
                family = target_family(payload, identity)
                if family not in ARR_TYPES:
                    raise CleanuparrSetupError(
                        "The selected external Arr type is not supported by Cleanuparr."
                    )
                app, version = ARR_TYPES[family]
                body = {
                    "name": "DUMB " + identity,
                    "url": target["url"],
                    "apiKey": target["key"],
                    "version": version,
                    "enabled": values.get(source + "::enable_integrations") is True,
                    "externalUrl": None,
                }
            else:
                target = next(
                    (
                        item
                        for item in _arr_instances(config)
                        if item[0] == identity and item[3].get("enabled")
                    ),
                    None,
                )
                if target is None:
                    raise CleanuparrSetupError(
                        "The selected managed Arr is unavailable."
                    )
                app, body = arr_connection(*target)
            native, modified = reconcile_connection(
                client, state, identity, app, body, apply=not read_only
            )
            changed |= modified
            if not read_only:
                write_ownership(path, state)
            if operation not in {"preview", "inspect"}:
                _request(
                    client,
                    "POST",
                    f"/api/configuration/{app}/instances/test",
                    {
                        **body,
                        "apiKey": NATIVE_SECRET_PLACEHOLDER,
                        "instanceId": native["id"],
                    },
                )
            outcomes.append(
                {
                    "target": identity,
                    "configuration_readback": "passed",
                    "enabled": bool(native.get("enabled")),
                    "native_test": (
                        "not_checked"
                        if operation in {"preview", "inspect"}
                        else "passed"
                    ),
                }
            )
        if not read_only and manager is not None:
            before = copy.deepcopy(settings.get("arr_instances"))
            settings["arr_instances"] = list(selected)
            try:
                manager.save_config()
            except Exception:
                settings["arr_instances"] = before
                raise
        return {
            "execution": "applied" if changed else "already_present",
            "verification": (
                "not_checked" if operation in {"preview", "inspect"} else "passed"
            ),
            "reason": "Exact native connection fields were inspected; native policy and intentionally disabled links were retained.",
            "retryable": False,
            "evidence": outcomes,
        }
    except (CleanuparrSetupError, ValueError) as error:
        return {
            "execution": "waiting_input",
            "verification": "not_checked",
            "reason": str(error),
            "retryable": False,
        }
    except (ApiError, OSError, TypeError):
        return {
            "execution": "waiting_dependency",
            "verification": "not_checked",
            "reason": "Waiting for initialized authenticated native APIs; existing connection fields and policies were retained.",
            "retryable": True,
        }
