"""Explicit, singleton Chaptarr setup. Never infer a provider from a running service."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
import threading

import defusedxml.ElementTree as ET
from defusedxml.common import DefusedXmlException

from utils.arrangement_http import ApiClient, ApiError

_LOCK = threading.Lock()
CORES = ("decypharr", "infinidysk", "altmount")
BOOK_OPTIONS = (
    "core_service",
    "audiobook_category",
    "ebook_category",
    "audiobook_root",
    "ebook_root",
    "use_audiobookshelf",
    "use_prowlarr",
)


def native_test_passed(result, body):
    """Chaptarr v1 returns a success envelope, not just the usual empty Arr result."""
    if result in (None, {}, [], "{}"):
        return True
    if (
        not isinstance(result, dict)
        or any(
            result.get(key)
            for key in ("errors", "warnings", "validationFailures", "validationErrors")
        )
        or result.get("success") is False
        or result.get("isValid") is False
    ):
        return False
    resource = result.get("resource")
    if resource is None:
        return result.get("isValid") is True
    return (
        isinstance(result.get("successMessages"), list)
        and isinstance(resource, dict)
        and all(
            resource.get(key) == body.get(key)
            for key in ("id", "name", "implementation", "configContract")
        )
    )


def selected_core(cfg):
    value = cfg.get("core_service")
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    if value not in CORES:
        raise ValueError(
            "Select one supported Chaptarr core service or leave it blank."
        )
    return value


def categories(cfg):
    names = (
        cfg.get("audiobook_category", "chaptarr"),
        cfg.get("ebook_category", "chaptarr-ebooks"),
    )
    if (
        any(
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name)
            for name in names
        )
        or names[0].casefold() == names[1].casefold()
    ):
        raise ValueError("Use distinct safe audiobook and ebook download categories.")
    return names


def validate_options(current, options):
    if "core_services" in options:
        raise ValueError("Use the single Chaptarr core service selector.")
    options = dict(options)
    if "core_service" in options:
        options["core_service"] = selected_core(options)
    cfg = {**current, **options}
    if selected_core(cfg):
        categories(cfg)
        for key in ("use_audiobookshelf", "use_prowlarr"):
            if type(cfg.get(key, False)) is not bool:
                raise ValueError(
                    "Choose whether to connect each optional book service."
                )
        for key in ("audiobook_root", "ebook_root"):
            path = cfg.get(key, "")
            if (
                not isinstance(path, str)
                or len(path) > 1024
                or (
                    path
                    and (
                        not path.startswith("/")
                        or path.startswith("//")
                        or path == "/"
                        or ".." in Path(path).parts
                        or any(ord(char) < 32 for char in path)
                    )
                )
            ):
                raise ValueError(
                    "Use an absolute book directory or leave the root blank."
                )
    return options


def managed_book_root(config, cfg):
    """Keep the library separate from completed downloads and private appdata."""
    core = selected_core(cfg)
    if not core:
        return ""
    if core == "infinidysk":
        from utils.nzbdav_settings import _infinidysk_symlink_root

        parent = _infinidysk_symlink_root(config.get(core) or {})
    else:
        parent = f"/mnt/debrid/{core}_symlinks"
    return f"{parent}/chaptarr"


class ChaptarrNotReady(ValueError):
    """Transient readiness issue with credential-free guidance for bounded retries."""


def chaptarr_endpoint(cfg):
    """Use the managed listener, not a user- or application-supplied URL."""
    port = cfg.get("port", 8789)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid Chaptarr listener.")
    overrides = {
        str(name): value
        for env in (os.environ, cfg.get("env") or {})
        for name, value in env.items()
        if str(name).replace("__", ":").casefold() == "chaptarr:auth:apikey"
    }
    if (
        any(not isinstance(v, str) for v in overrides.values())
        or len(set(overrides.values())) > 1
    ):
        raise ValueError("Review conflicting Chaptarr API key settings.")
    key = next(iter(overrides.values()), "")
    if not key:
        path = Path(cfg.get("config_dir") or "/chaptarr/config") / "config.xml"
        try:
            fd = os.open(
                path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
            )
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_size > 65536
                ):
                    raise ValueError("Unsafe Chaptarr configuration file.")
                raw = os.read(fd, 65537)
                if len(raw) > 65536 or not os.path.samestat(info, path.lstat()):
                    raise ValueError("Chaptarr configuration changed during setup.")
            finally:
                os.close(fd)
            xml = ET.fromstring(raw)
            if xml.tag != "Config" or len(xml.findall("ApiKey")) > 1:
                raise ValueError("Ambiguous Chaptarr native identity.")
            key = xml.findtext("ApiKey", "").strip()
        except (FileNotFoundError, ET.ParseError):
            raise ChaptarrNotReady(
                "Waiting for native Chaptarr configuration."
            ) from None
        except (OSError, DefusedXmlException):
            raise ValueError(
                "Wait for Chaptarr to create a readable native configuration."
            ) from None
    if not key:
        raise ChaptarrNotReady("Waiting for a Chaptarr API key.")
    if not key.isascii() or not key.isprintable() or len(key) > 4096:
        raise ValueError("Wait for the Chaptarr API key.")
    return f"http://127.0.0.1:{port}/chaptarr", key


@contextmanager
def _book_admission(config, read_only):
    """Coordinate with the native settings worker and database/namespace transitions."""
    from utils.arrangement_connections import InputNeeded
    from utils.infinidysk_migration_admission import (
        INFINIDYSK_NATIVE_SETTINGS_LOCK,
        InfiniDyskMigrationAdmissionError,
        reserve_infinidysk_external_mutation,
        release_infinidysk_external_mutation,
    )

    with _LOCK:
        book = config.get("chaptarr") or {}
        if (
            read_only
            or book.get("core_service") != "infinidysk"
            or not book.get("enabled")
        ):
            yield
            return
        if not INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(blocking=False):
            raise ChaptarrNotReady(
                "Wait for the InfiniDysk settings operation to complete."
            )
        token = None
        try:
            from utils.infinidysk_v2_arr_sync import _admission_recovery_pending
            from utils.infinidysk_v2_update import native_update_state

            token = reserve_infinidysk_external_mutation("Chaptarr book setup")
            service = config.get("infinidysk") or {}
            if _admission_recovery_pending() or (
                str(service.get("runtime_generation")) == "2"
                and (
                    native_update_state(service, Path("/config/updates/infinidysk-v2"))
                    or {}
                ).get("recovery_required")
            ):
                raise InputNeeded(
                    "Complete InfiniDysk recovery before setting up books."
                )
            yield
        except InfiniDyskMigrationAdmissionError:
            raise ChaptarrNotReady(
                "Wait for the InfiniDysk operation to complete."
            ) from None
        finally:
            release_infinidysk_external_mutation(token)
            INFINIDYSK_NATIVE_SETTINGS_LOCK.release()


def reconcile(action, config, proposed, payload, *, read_only):
    """Only an accepted book action can use its matching, still-enabled route."""
    import copy
    from utils.arrangement_connections import _failure, InputNeeded, _outcome
    from utils.chaptarr_downloads import reconcile_downloads
    from utils.infinidysk_v2_arr_clients import ArrClientReconciliationError
    from utils.chaptarr_library import reconcile_roots, reconcile_audiobookshelf

    kind = action.get("action", "")
    if not (
        kind.startswith("provider.") or kind in {"book_roots", "book_notifications"}
    ):
        return _outcome(
            "waiting_input",
            action.get("instructions") or "Complete this step in Chaptarr.",
            automation="manual",
        )

    try:
        with _book_admission(config, read_only):
            cfg = copy.deepcopy(config.get("chaptarr") or {})
            core = selected_core(cfg)
            if (
                not core
                or cfg.get("enabled") is not True
                or action.get("source") != "chaptarr"
            ):
                raise InputNeeded(
                    "Chaptarr connections are manual. Select a core service to use guided setup."
                )
            if kind.startswith("provider.") and (
                kind != f"provider.{core}" or action.get("target") != core
            ):
                raise InputNeeded(
                    "The selected download service changed. Create a fresh Chaptarr plan."
                )
            planned = proposed.get("chaptarr") or {}
            if any(cfg.get(name) != planned.get(name) for name in BOOK_OPTIONS):
                raise InputNeeded(
                    "Book settings changed. Review the current setup and create a fresh plan."
                )
            validate_options(cfg, {})
            provider = copy.deepcopy(config.get(core) or {})
            if provider.get("enabled") is not True:
                raise InputNeeded(
                    "Enable the selected book download service or leave the Chaptarr core blank."
                )
            endpoint = chaptarr_endpoint(cfg)
            playback = (
                copy.deepcopy(config.get("audiobookshelf"))
                if kind == "book_notifications"
                else None
            )

            def check():
                cancelled = action.get("_cancel_requested")
                if (
                    (cancelled and cancelled())
                    or config.get("chaptarr") != cfg
                    or config.get(core) != provider
                    or (
                        kind == "book_notifications"
                        and config.get("audiobookshelf") != playback
                    )
                    or chaptarr_endpoint(cfg) != endpoint
                ):
                    raise InputNeeded(
                        "The Chaptarr setup was cancelled or changed. Review the current settings before retrying."
                    )

            url, key = endpoint
            client = ApiClient(
                url + "/api/v1", headers={"X-Api-Key": key}, managed=True
            )
            response = client.get("/system/status")
            response.raise_for_status()
            status = response.json()
            if (
                not isinstance(status, dict)
                or not isinstance(status.get("appData"), str)
                or os.path.realpath(status["appData"])
                != os.path.realpath(cfg.get("config_dir") or "/chaptarr/config")
                or not isinstance(status.get("startupPath"), str)
                or os.path.realpath(status["startupPath"])
                != os.path.realpath(cfg.get("runtime_dir") or "/opt/chaptarr")
            ):
                raise InputNeeded(
                    "Verify the managed Chaptarr runtime and data directory before connecting it."
                )
            check()
            values = (payload.get("arrangement") or {}).get("values") or {}
            if kind == "book_roots":
                return reconcile_roots(
                    client, cfg, values, read_only=read_only, config=config, check=check
                )
            if kind == "book_notifications":
                return reconcile_audiobookshelf(
                    client, cfg, config, values, read_only=read_only, check=check
                )
            return reconcile_downloads(
                client, config, payload, endpoint, read_only=read_only, check=check
            )
    except ChaptarrNotReady as exc:
        return _outcome("waiting_dependency", str(exc), retryable=True)
    except ArrClientReconciliationError as exc:
        from utils.infinidysk_v2_arr_sync import _review_result

        # Use the same transient/permanent classification as native Arr sync.
        retry = _review_result({"process_name": "Chaptarr"}, exc)["retryable"]
        return _outcome(
            "waiting_dependency" if retry else "waiting_input",
            str(exc),
            retryable=retry,
        )
    except (InputNeeded, ApiError) as exc:
        return _failure(exc)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return _outcome(
            "waiting_input",
            "Check the selected provider, native API credentials, Chaptarr configuration and category settings. Existing clients were not overwritten.",
        )


def schedule_book_setup(config, handler, logger):
    """Support explicit config-file opt-in after boot; never block controller startup."""
    from utils.service_lifecycle import service_start_admission, ServiceLifecycleBusy
    from utils.integration_result import BoundedIntegrationRetry

    cfg = config.get("chaptarr") or {}
    if cfg.get("enabled") is not True or cfg.get("core_service") not in CORES:
        return
    core = cfg["core_service"]
    if (config.get(core) or {}).get("enabled") is not True:
        logger.warning("Chaptarr setup is waiting for its selected core service.")
        return
    retry = BoundedIntegrationRetry(max_attempts=4)

    def stopped():
        return bool(
            handler.shutting_down
            or not cfg.get("enabled")
            or cfg.get("core_service") != core
            or config.get("chaptarr") is not cfg
        )

    def attempt():
        if stopped():
            return
        from api.routers.setup import _mutation_guard, SetupConflict

        pending = False
        try:
            with (
                _mutation_guard(),
                service_start_admission(handler, cfg.get("process_name") or "Chaptarr"),
            ):
                for kind in ("book_roots", f"provider.{core}"):
                    if stopped():
                        return
                    result = reconcile(
                        {
                            "action": kind,
                            "source": "chaptarr",
                            "target": core,
                            "_cancel_requested": stopped,
                        },
                        config,
                        config,
                        {},
                        read_only=False,
                    )
                    if result.get("verification") != "passed":
                        logger.warning("Chaptarr %s setup: %s", kind, result["reason"])
                        pending |= result.get("retryable", False)
        except (ServiceLifecycleBusy, SetupConflict):
            pending = True
        except Exception:
            logger.warning(
                "Chaptarr connection setup was incomplete. Review its setup checklist."
            )
        if pending:
            retry.schedule(attempt, stopped)

    retry.schedule(attempt, stopped, delay_s=1)
