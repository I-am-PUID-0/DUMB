from __future__ import annotations

from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any, Optional
import json
import os
import re
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict
import requests

from api.routers.logs import find_log_file
from api.routers.process import _collect_process_entries, dependency_graph
from utils.config_loader import CONFIG_MANAGER
from utils.ai_model_catalog import (
    GEMINI_MODEL_LIFECYCLE,
    model_compatibility,
    model_lifecycle,
)
from utils.ai_diagnostics import (
    DiagnosticEventStore,
    build_recommendation_context,
    build_runtime_comparison,
    build_stack_runtime_comparison,
    collect_native_diagnostics,
    record_config_change as record_ai_config_change,
    resolve_windows,
    scan_retained_logs,
    strip_private_fields,
)
from utils.dependencies import (
    get_api_state,
    get_logger,
    get_metrics_collector,
    get_metrics_history_manager,
    get_optional_current_user,
)
from utils.logger import redact_sensitive_log_data

ai_router = APIRouter()

DEFAULT_AI_CONFIG = {
    "enabled": False,
    "provider": "ollama",
    "base_url": "http://127.0.0.1:11434",
    "model": "",
    "api_key": "",
    "active_profile_id": "",
    "profiles": [],
    "timeout_sec": 60,
    "temperature": 0.2,
    "max_log_chars": 20000,
    "include_logs": True,
    "include_service_config": True,
    "include_dependency_graph": True,
    "include_docs_context": True,
    "include_process_list": False,
    "max_docs_chars": 12000,
    "diagnostic_window_hours": 24,
    "comparison_mode": "previous_period",
    "deep_log_scan": True,
    "max_log_scan_mb": 128,
    "include_metrics": True,
    "include_change_history": True,
    "include_native_diagnostics": True,
}

GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_API_BASE_URL = "https://api.openai.com/v1"
ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
AI_PROVIDER_PROFILE_FIELDS = (
    "provider",
    "base_url",
    "model",
    "api_key",
    "timeout_sec",
    "temperature",
)
AI_PROVIDER_NAMES = {
    "ollama",
    "openai",
    "openai_compatible",
    "compatible",
    "litellm",
    "open_webui",
    "anthropic",
    "claude",
    "gemini",
    "google_gemini",
}


def _normalized_provider_base_url(provider: str, base_url: str = "") -> str:
    normalized_provider = str(provider or "").strip().lower()
    managed_urls = {
        "gemini": GEMINI_API_BASE_URL,
        "google_gemini": GEMINI_API_BASE_URL,
        "openai": OPENAI_API_BASE_URL,
        "anthropic": ANTHROPIC_MESSAGES_URL,
        "claude": ANTHROPIC_MESSAGES_URL,
    }
    if normalized_provider in managed_urls:
        return managed_urls[normalized_provider]
    return str(base_url or "").strip()


def _gemini_model_lifecycle(model: str, as_of: str | None = None) -> dict | None:
    return model_lifecycle("gemini", model, as_of)


def _reject_unavailable_model(provider: str, model: str) -> None:
    lifecycle = model_lifecycle(provider, model)
    if not lifecycle or lifecycle["status"] != "retired":
        compatibility = model_compatibility(provider, model)
        if not compatibility or compatibility["status"] != "unsupported":
            return
        raise HTTPException(status_code=400, detail=compatibility["reason"])
    normalized_provider = str(provider or "").lower()
    if normalized_provider in {"gemini", "google_gemini"}:
        retired_label = "Google retired Gemini model"
    elif normalized_provider in {"anthropic", "claude"}:
        retired_label = "Anthropic retired model"
    elif normalized_provider == "openai":
        retired_label = "OpenAI retired model"
    else:
        retired_label = "AI provider retired model"
    raise HTTPException(
        status_code=400,
        detail=(
            f"{retired_label} {lifecycle['model']} on "
            f"{lifecycle['shutdown_date']}, although it may still appear in "
            f"the provider's model list. Use {lifecycle['replacement']} instead."
        ),
    )


SECRET_KEY_HINTS = (
    "api_key",
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "cookie",
    "authorization",
    "client_secret",
    "plex_token",
    "github_token",
    "tunnel_token",
)

DOCS_BASE_URL = "https://dumbarr.com"

DOCS_CONTEXT_INDEX = [
    {
        "path": "features/ai-assistant.md",
        "title": "AI Assistant",
        "keywords": [
            "ai",
            "assistant",
            "provider",
            "ollama",
            "openai",
            "litellm",
            "claude",
            "gemini",
            "google",
        ],
    },
    {
        "path": "frontend/service-pages.md",
        "title": "Frontend Service Pages",
        "keywords": ["service", "config", "logs", "embedded", "dependency", "restart"],
    },
    {
        "path": "architecture/backend.md",
        "title": "Backend Architecture",
        "keywords": ["stack", "startup", "orchestration", "backend", "api"],
    },
    {
        "path": "features/index.md",
        "title": "Features Overview",
        "keywords": [
            "stack",
            "overview",
            "features",
            "whole",
            "services",
            "usenet",
            "workflow",
            "use",
        ],
    },
    {
        "path": "getting-started/index.md",
        "title": "Getting Started",
        "keywords": ["getting started", "workflow", "usenet", "debrid", "both", "use"],
    },
    {
        "path": "frontend/onboarding.md",
        "title": "Guided Onboarding",
        "keywords": ["onboarding", "usenet", "workflow", "debrid", "both", "arrs"],
    },
    {
        "path": "reference/core-service.md",
        "title": "Core Service Routing",
        "keywords": [
            "core_service",
            "workflow",
            "usenet",
            "debrid",
            "infinidysk",
            "altmount",
            "decypharr",
            "arr",
        ],
    },
    {
        "path": "services/core/index.md",
        "title": "Core Services",
        "keywords": [
            "core",
            "services",
            "workflow",
            "usenet",
            "debrid",
            "infinidysk",
            "altmount",
            "decypharr",
        ],
    },
    {
        "path": "services/core/infinidysk.md",
        "title": "InfiniDysk",
        "keywords": ["usenet", "infinidysk", "nzb", "webdav", "sabnzbd", "arr"],
    },
    {
        "path": "services/core/altmount.md",
        "title": "AltMount",
        "keywords": ["usenet", "altmount", "webdav", "sabnzbd", "arr"],
    },
    {
        "path": "services/core/decypharr.md",
        "title": "Decypharr",
        "keywords": [
            "usenet",
            "debrid",
            "decypharr",
            "hybrid",
            "sabnzbd",
            "arr",
        ],
    },
    {
        "path": "api/process.md",
        "title": "Process Management API",
        "keywords": ["process", "start", "stop", "restart", "dependency", "capability"],
    },
    {
        "path": "features/embedded-ui.md",
        "title": "Embedded UI",
        "keywords": ["embedded", "iframe", "proxy", "ui", "routing", "websocket"],
    },
    {
        "path": "features/auto-restart.md",
        "title": "Auto Restart",
        "keywords": ["restart", "crash", "loop", "unhealthy", "recovery"],
    },
    {
        "path": "features/auto-update.md",
        "title": "Auto Update",
        "keywords": ["update", "install", "version", "branch", "release"],
    },
    {
        "path": "features/symlinks.md",
        "title": "Symlink Operations",
        "keywords": ["symlink", "manifest", "repair", "restore", "migration"],
    },
    {
        "path": "features/seerr-sync.md",
        "title": "Seerr Sync",
        "keywords": ["seerr", "overseerr", "jellyseerr", "sync", "request"],
    },
    {
        "path": "architecture/traefik.md",
        "title": "Traefik Architecture",
        "keywords": ["traefik", "proxy", "router", "middleware", "tls"],
    },
    {
        "path": "services/dependent/postgres.md",
        "title": "PostgreSQL",
        "keywords": ["postgres", "postgresql", "database", "pgadmin", "5432"],
    },
    {
        "path": "services/dependent/rclone.md",
        "title": "rclone",
        "keywords": ["rclone", "mount", "webdav", "fuse", "debrid"],
    },
    {
        "path": "services/dependent/zurg.md",
        "title": "Zurg",
        "keywords": ["zurg", "realdebrid", "webdav"],
    },
    {
        "path": "services/optional/cloudflared.md",
        "title": "Cloudflared",
        "keywords": ["cloudflared", "cloudflare", "tunnel", "zero trust", "502"],
    },
    {
        "path": "services/optional/traefik-proxy-admin.md",
        "title": "Traefik Proxy Admin",
        "keywords": ["traefik_proxy_admin", "tpa", "auth", "sso", "domain"],
    },
]

SERVICE_DOC_PATHS = {
    "altmount": "services/core/altmount.md",
    "cli_battery": "services/dependent/cli-battery.md",
    "cli_debrid": "services/core/cli-debrid.md",
    "cloudflared": "services/optional/cloudflared.md",
    "decypharr": "services/core/decypharr.md",
    "dumb_api": "services/dumb/api.md",
    "dumb_frontend": "services/dumb/dumb-frontend.md",
    "emby": "services/core/emby.md",
    "jellyfin": "services/core/jellyfin.md",
    "sportarr": "services/core/sportarr.md",
    "lidarr": "services/core/lidarr.md",
    "neutarr": "services/core/neutarr.md",
    "infinidysk": "services/core/infinidysk.md",
    "pgadmin": "services/optional/pgadmin.md",
    "plex": "services/core/plex-media-server.md",
    "postgres": "services/dependent/postgres.md",
    "profilarr": "services/core/profilarr.md",
    "prowlarr": "services/core/prowlarr.md",
    "radarr": "services/core/radarr.md",
    "rclone": "services/dependent/rclone.md",
    "riven_backend": "services/core/riven-backend.md",
    "riven_frontend": "services/optional/riven-frontend.md",
    "seerr": "services/core/seerr.md",
    "sonarr": "services/core/sonarr.md",
    "tautulli": "services/optional/tautulli.md",
    "bazarr": "services/optional/bazarr.md",
    "traefik_proxy_admin": "services/optional/traefik-proxy-admin.md",
    "whisparr": "services/core/whisparr.md",
    "zilean": "services/optional/zilean.md",
    "zurg": "services/dependent/zurg.md",
}

DUMB_SERVICE_CATALOG = {
    "usenet_workflows": [
        {
            "service": "InfiniDysk",
            "config_key": "infinidysk",
            "role": "Usenet WebDAV gateway and Arr download-client integration.",
            "use_when": "You want a dedicated Usenet workflow with WebDAV-backed access and DUMB-managed Arr integration.",
            "docs": "https://dumbarr.com/services/core/infinidysk/",
        },
        {
            "service": "AltMount",
            "config_key": "altmount",
            "role": "Alternative Usenet WebDAV and SABnzbd-compatible workflow.",
            "use_when": "You want the AltMount Usenet workflow instead of, or alongside, InfiniDysk.",
            "docs": "https://dumbarr.com/services/core/altmount/",
        },
        {
            "service": "Decypharr",
            "config_key": "decypharr",
            "role": "Debrid and native Usenet workflow service with Arr integrations.",
            "use_when": "You want a hybrid Debrid plus Usenet workflow, or Decypharr's native Usenet support.",
            "docs": "https://dumbarr.com/services/core/decypharr/",
        },
    ],
    "arr_apps": [
        {
            "service": "Sonarr",
            "role": "TV automation; set core_service to the selected workflow.",
        },
        {
            "service": "Radarr",
            "role": "Movie automation; set core_service to the selected workflow.",
        },
        {
            "service": "Lidarr",
            "role": "Music automation; set core_service to the selected workflow.",
        },
        {
            "service": "Whisparr",
            "role": "Adult-content automation; set core_service to the selected workflow.",
        },
    ],
    "indexers_and_support": [
        {
            "service": "Prowlarr",
            "role": "Indexer management and sync to Arr apps.",
        },
        {
            "service": "rclone",
            "role": "Mounts WebDAV/debrid-backed storage for workflows that need it.",
        },
    ],
    "guidance": [
        "For DUMB Usenet planning, prefer Decypharr, InfiniDysk, and/or AltMount as workflow services.",
        "SABnzbd-compatible means a DUMB service can expose an Arr download-client API; do not recommend external SABnzbd/NZBGet as the primary DUMB service unless the user explicitly asks for external clients.",
        "Use core_service on Arr instances to wire Sonarr/Radarr/Lidarr/Whisparr to decypharr, infinidysk, altmount, or a list for combined workflows. Legacy nzbdav values remain accepted.",
    ],
}

DUMB_WORKFLOW_RULES = {
    "authority": "This is a DUMB-specific answer. DUMB docs and dumb_service_catalog override generic media-stack knowledge.",
    "usenet_primary_dumb_services": ["Decypharr", "InfiniDysk", "AltMount"],
    "usenet_support_services": [
        "Sonarr",
        "Radarr",
        "Lidarr",
        "Whisparr",
        "Prowlarr",
        "rclone",
    ],
    "not_primary_dumb_services": ["SABnzbd", "NZBGet", "NZBHydra"],
    "rules": [
        "Recommend Decypharr, InfiniDysk, and/or AltMount for DUMB Usenet workflow selection.",
        "Describe Arr apps as automation clients that should be wired to the selected DUMB workflow using core_service.",
        "Describe Prowlarr as indexer management for Arr apps.",
        "Describe rclone only when the selected workflow needs mount support.",
        "Do not recommend SABnzbd, NZBGet, or NZBHydra as primary DUMB services unless the operator explicitly asks for external/non-DUMB clients.",
    ],
}

DUMB_PRODUCT_FACTS = {
    "name": "DUMB",
    "expansion": "Distributed Unlimited Media Bridge",
    "description": (
        "An all-in-one Docker-oriented media automation stack for Debrid and Usenet "
        "workflows, Arr automation, media servers, request/watchlist tools, service "
        "management, logs, metrics, updates, and embedded service UIs."
    ),
    "do_not_expand_as": [
        "Docker Universal Media Box",
        "Docker Unified Media Box",
        "Download Unified Media Box",
    ],
}


class AiSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    active_profile_id: Optional[str] = None
    provider: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    timeout_sec: Optional[int] = None
    temperature: Optional[float] = None
    max_log_chars: Optional[int] = None
    include_logs: Optional[bool] = None
    include_service_config: Optional[bool] = None
    include_dependency_graph: Optional[bool] = None
    include_docs_context: Optional[bool] = None
    include_process_list: Optional[bool] = None
    max_docs_chars: Optional[int] = None
    diagnostic_window_hours: Optional[float] = None
    comparison_mode: Optional[str] = None
    deep_log_scan: Optional[bool] = None
    max_log_scan_mb: Optional[int] = None
    include_metrics: Optional[bool] = None
    include_change_history: Optional[bool] = None
    include_native_diagnostics: Optional[bool] = None
    model_config = ConfigDict(extra="forbid")


class AiDiagnosticOptions(BaseModel):
    question: Optional[str] = None
    preset: Optional[str] = None
    include_logs: Optional[bool] = None
    include_service_config: Optional[bool] = None
    include_dependency_graph: Optional[bool] = None
    include_docs_context: Optional[bool] = None
    include_process_list: Optional[bool] = None
    max_log_chars: Optional[int] = None
    max_docs_chars: Optional[int] = None
    window_hours: Optional[float] = None
    comparison: Optional[str] = None
    deep_log_scan: Optional[bool] = None
    max_log_scan_mb: Optional[int] = None
    include_metrics: Optional[bool] = None
    include_change_history: Optional[bool] = None
    include_native_diagnostics: Optional[bool] = None
    dry_run: Optional[bool] = False
    model_config = ConfigDict(extra="forbid")


class AiDiagnosticRequest(AiDiagnosticOptions):
    process_name: str


class AiStackDiagnosticRequest(AiDiagnosticOptions):
    include_service_config: Optional[bool] = False
    include_process_list: Optional[bool] = True
    max_services: Optional[int] = 60


class AiFollowUpRequest(BaseModel):
    session_id: str
    question: str
    model_config = ConfigDict(extra="forbid")


class AiProviderRequest(AiSettingsUpdate):
    prompt: Optional[str] = None


class AiProviderProfileRequest(BaseModel):
    id: Optional[str] = None
    name: str
    provider: str
    base_url: str = ""
    model: str = ""
    api_key: Optional[str] = None
    timeout_sec: int = 60
    temperature: float = 0.2
    model_config = ConfigDict(extra="forbid")


AI_PRESETS = {
    "service": [
        {
            "id": "health",
            "label": "Health check",
            "question": (
                "How has this service been running in the selected window? "
                "Identify failures, restarts, new errors, and the most useful next action."
            ),
        },
        {
            "id": "performance",
            "label": "Performance",
            "question": (
                "Has performance improved or regressed versus the baseline? "
                "Use measured changes, explain evidence coverage, and suggest optimizations."
            ),
        },
        {
            "id": "since_change",
            "label": "Since a change",
            "question": (
                "What changed after the most recent recorded configuration change? "
                "Separate measured effects from correlations."
            ),
        },
        {
            "id": "errors",
            "label": "Errors and recovery",
            "question": (
                "Summarize recurring and newly introduced errors, whether the service "
                "recovered, and any unresolved impact."
            ),
        },
    ],
    "stack": [
        {
            "id": "stack_health",
            "label": "Stack health",
            "question": (
                "How has the stack been running? Find unhealthy services, restart loops, "
                "dependency problems, and the highest-value next actions."
            ),
        },
        {
            "id": "stack_performance",
            "label": "Performance",
            "question": (
                "Which services changed most in CPU, memory, disk activity, errors, or "
                "throughput versus the baseline, and what should be optimized first?"
            ),
        },
        {
            "id": "stack_changes",
            "label": "Recent changes",
            "question": (
                "Correlate recent recorded configuration changes with service health and "
                "performance. State where evidence is insufficient."
            ),
        },
        {
            "id": "stack_dependencies",
            "label": "Dependencies",
            "question": (
                "Review startup order and dependency health. Identify broken or risky "
                "chains and provide safe remediation steps."
            ),
        },
    ],
}
_AI_SESSION_TTL_SECONDS = 3600
_AI_SESSION_LIMIT = 50
_ai_sessions: dict[str, dict] = {}
_ai_sessions_lock = threading.Lock()


def _prune_ai_sessions(now: float) -> None:
    expired = [
        session_id
        for session_id, session in _ai_sessions.items()
        if now - session["updated_at"] > _AI_SESSION_TTL_SECONDS
    ]
    for session_id in expired:
        _ai_sessions.pop(session_id, None)
    while len(_ai_sessions) >= _AI_SESSION_LIMIT:
        oldest = min(
            _ai_sessions,
            key=lambda session_id: _ai_sessions[session_id]["updated_at"],
        )
        _ai_sessions.pop(oldest, None)


def _create_ai_session(bundle: dict, question: str, answer: str) -> str:
    now = time.time()
    session_id = uuid.uuid4().hex
    with _ai_sessions_lock:
        _prune_ai_sessions(now)
        _ai_sessions[session_id] = {
            "bundle": bundle,
            "turns": [{"question": question, "answer": answer}],
            "updated_at": now,
        }
    return session_id


def _get_ai_session(session_id: str) -> dict | None:
    now = time.time()
    with _ai_sessions_lock:
        _prune_ai_sessions(now)
        session = _ai_sessions.get(session_id)
        if session:
            session["updated_at"] = now
        return session


def _append_ai_session_turn(session_id: str, question: str, answer: str) -> None:
    with _ai_sessions_lock:
        session = _ai_sessions.get(session_id)
        if not session:
            return
        session["turns"].append({"question": question, "answer": answer})
        session["turns"] = session["turns"][-8:]
        session["updated_at"] = time.time()


def _find_service_config_with_path(
    config: dict, process_name: str, parent_path: str = ""
) -> tuple[dict | None, str | None]:
    for key, value in (config or {}).items():
        path = f"{parent_path}.{key}" if parent_path else str(key)
        if isinstance(value, dict) and value.get("process_name") == process_name:
            return value, path
        if isinstance(value, dict) and isinstance(value.get("instances"), dict):
            for instance_name, instance in value["instances"].items():
                instance_path = f"{path}.instances.{instance_name}"
                if (
                    isinstance(instance, dict)
                    and instance.get("process_name") == process_name
                ):
                    return instance, instance_path
        if isinstance(value, dict):
            found, found_path = _find_service_config_with_path(
                value, process_name, path
            )
            if found:
                return found, found_path
    return None, None


def _ai_config() -> dict:
    configured = CONFIG_MANAGER.config.get("dumb", {}).get("ai", {}) or {}
    merged = dict(DEFAULT_AI_CONFIG)
    if isinstance(configured, dict):
        merged.update(configured)
    merged["base_url"] = _normalized_provider_base_url(
        merged.get("provider"), merged.get("base_url")
    )
    normalized_profiles = []
    for profile in merged.get("profiles") or []:
        if not isinstance(profile, dict):
            continue
        normalized_profile = dict(profile)
        normalized_profile["base_url"] = _normalized_provider_base_url(
            normalized_profile.get("provider"), normalized_profile.get("base_url")
        )
        normalized_profiles.append(normalized_profile)
    merged["profiles"] = normalized_profiles
    active_profile_id = str(merged.get("active_profile_id") or "").strip()
    if active_profile_id:
        active_profile = next(
            (
                profile
                for profile in normalized_profiles
                if str(profile.get("id") or "") == active_profile_id
            ),
            None,
        )
        if active_profile is None:
            merged["active_profile_id"] = ""
        else:
            for field in AI_PROVIDER_PROFILE_FIELDS:
                merged[field] = active_profile.get(field, DEFAULT_AI_CONFIG[field])
            merged["base_url"] = _normalized_provider_base_url(
                merged.get("provider"), merged.get("base_url")
            )
    return merged


def _public_settings(config: dict) -> dict:
    public = dict(config)
    api_key = str(public.pop("api_key", "") or "")
    public["api_key_configured"] = bool(api_key.strip())
    provider = str(public.get("provider") or "").strip().lower()
    public["model_lifecycle"] = model_lifecycle(provider, public.get("model"))
    public["model_compatibility"] = model_compatibility(provider, public.get("model"))
    public_profiles = []
    for profile in public.get("profiles") or []:
        if not isinstance(profile, dict):
            continue
        public_profile = dict(profile)
        profile_key = str(public_profile.pop("api_key", "") or "")
        public_profile["api_key_configured"] = bool(profile_key.strip())
        profile_provider = str(public_profile.get("provider") or "").strip().lower()
        public_profile["model_lifecycle"] = model_lifecycle(
            profile_provider, public_profile.get("model")
        )
        public_profile["model_compatibility"] = model_compatibility(
            profile_provider, public_profile.get("model")
        )
        public_profiles.append(public_profile)
    public["profiles"] = public_profiles
    return public


def _provider_profiles(config: dict) -> list[dict]:
    return [
        dict(profile)
        for profile in config.get("profiles") or []
        if isinstance(profile, dict) and str(profile.get("id") or "").strip()
    ]


def _apply_provider_profile(config: dict, profile: dict) -> None:
    for field in AI_PROVIDER_PROFILE_FIELDS:
        config[field] = profile.get(field, DEFAULT_AI_CONFIG[field])
    config["base_url"] = _normalized_provider_base_url(
        config.get("provider"), config.get("base_url")
    )
    config["active_profile_id"] = str(profile.get("id") or "")


def _sync_active_provider_profile(config: dict) -> None:
    config["base_url"] = _normalized_provider_base_url(
        config.get("provider"), config.get("base_url")
    )
    active_profile_id = str(config.get("active_profile_id") or "").strip()
    if not active_profile_id:
        return
    profiles = _provider_profiles(config)
    for profile in profiles:
        if str(profile.get("id") or "") != active_profile_id:
            continue
        for field in AI_PROVIDER_PROFILE_FIELDS:
            profile[field] = config.get(field, DEFAULT_AI_CONFIG[field])
        config["profiles"] = profiles
        return
    config["active_profile_id"] = ""
    config["profiles"] = profiles


def _profile_from_request(
    request: AiProviderProfileRequest, existing: dict | None = None
) -> dict:
    name = str(request.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Provider profile name is required")
    if len(name) > 80:
        raise HTTPException(
            status_code=400,
            detail="Provider profile name must be 80 characters or fewer",
        )
    provider = str(request.provider or "").strip().lower()
    if provider not in AI_PROVIDER_NAMES:
        raise HTTPException(
            status_code=400, detail=f"Unsupported AI provider: {provider or 'empty'}"
        )
    existing = existing or {}
    requested_key = request.api_key
    api_key = (
        str(existing.get("api_key") or "")
        if requested_key in (None, "")
        else str(requested_key).strip()
    )
    return {
        "id": str(existing.get("id") or uuid.uuid4()),
        "name": name,
        "provider": provider,
        "base_url": _normalized_provider_base_url(provider, request.base_url),
        "model": str(request.model or "").strip(),
        "api_key": api_key,
        "timeout_sec": max(5, min(int(request.timeout_sec or 60), 300)),
        "temperature": max(0.0, min(float(request.temperature), 2.0)),
    }


def _is_secret_key(key: str) -> bool:
    normalized = str(key or "").lower().replace("-", "_")
    return any(hint in normalized for hint in SECRET_KEY_HINTS)


def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        redacted = {}
        for key, child in value.items():
            if _is_secret_key(str(key)):
                redacted[key] = "[REDACTED]" if child not in ("", None) else child
            else:
                redacted[key] = _redact_value(child)
        return redacted
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_sensitive_log_data(value)
    return value


def _redact_diagnostic_paths(value: Any) -> Any:
    private_path_keys = {
        "path",
        "db_path",
        "config_dir",
        "data_dir",
        "mount_point",
        "connection_string",
        "database_url",
    }
    if isinstance(value, dict):
        return {
            key: (
                "[PATH REDACTED]"
                if str(key).lower() in private_path_keys and child not in ("", None)
                else _redact_diagnostic_paths(child)
            )
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_redact_diagnostic_paths(item) for item in value]
    return _redact_value(value)


def _tail_log(path: Path, max_chars: int) -> str:
    max_chars = max(1000, min(int(max_chars or 20000), 200000))
    # UTF-8 chars can span bytes; read a little extra and trim decoded text.
    read_bytes = max_chars * 2
    size = path.stat().st_size
    with open(path, "rb") as log_file:
        log_file.seek(max(0, size - read_bytes))
        text = log_file.read().decode("utf-8", "replace")
    return redact_sensitive_log_data(text[-max_chars:])


def _docs_root_candidates() -> list[Path]:
    candidates = []
    configured_path = os.environ.get("DUMB_DOCS_PATH")
    if configured_path:
        candidates.append(Path(configured_path))
    repo_root = Path(__file__).resolve().parents[2]
    candidates.extend(
        [
            Path("/usr/share/dumb/docs"),
            Path("/docs"),
            Path("/DUMB_docs/docs"),
            Path("/workspace/DUMB_docs/docs"),
            repo_root.parent / "DUMB_docs" / "docs",
            Path("/home/id10t/VSCode/DUMB_docs/docs"),
        ]
    )
    return candidates


def _find_docs_root() -> Path | None:
    for candidate in _docs_root_candidates():
        if candidate and candidate.exists() and (candidate / "index.md").exists():
            return candidate
    return None


def _docs_url(path: str) -> str:
    route = path[:-3] if path.endswith(".md") else path
    if route.endswith("/index"):
        route = route[: -len("/index")]
    return f"{DOCS_BASE_URL}/{route.strip('/')}/"


def _extract_rendered_doc_content(text: str) -> str:
    text = re.sub(
        r"<(script|style|noscript|svg|template)\b[^>]*>.*?</\1>",
        "",
        text,
        flags=re.DOTALL | re.I,
    )
    for tag in ("article", "main"):
        matches = re.findall(
            rf"<{tag}\b[^>]*>(.*?)</{tag}>",
            text,
            flags=re.DOTALL | re.I,
        )
        if matches:
            text = max(matches, key=len)
            break
    text = re.sub(
        r"<(nav|header|footer|aside)\b[^>]*>.*?</\1>",
        "",
        text,
        flags=re.DOTALL | re.I,
    )
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(
        r"</?(?:address|blockquote|div|dl|dt|dd|figure|figcaption|h[1-6]|hr|"
        r"li|ol|p|pre|section|table|tbody|td|tfoot|th|thead|tr|ul)\b[^>]*>",
        "\n",
        text,
        flags=re.I,
    )
    return re.sub(r"<[^>]+>", " ", text)


def _normalize_doc_text(text: str, *, rendered_html: bool = False) -> str:
    text = re.sub(r"^---\r?\n.*?\r?\n---\r?\n", "", text, flags=re.DOTALL)
    if rendered_html:
        text = _extract_rendered_doc_content(text)
    text = re.sub(r"!\[[^\]]*]\([^)]+\)", "", text)
    text = unescape(text).replace("\xa0", " ")

    normalized_lines = []
    previous_blank = False
    for line in text.splitlines():
        if rendered_html:
            line = re.sub(r"[ \t]+", " ", line).strip()
        else:
            line = line.rstrip()
        if not line:
            if normalized_lines and not previous_blank:
                normalized_lines.append("")
            previous_blank = True
            continue
        normalized_lines.append(line)
        previous_blank = False
    return "\n".join(normalized_lines).strip()


def _read_local_doc(docs_root: Path, path: str) -> str:
    doc_path = docs_root / path
    if not doc_path.exists():
        return ""
    try:
        return _normalize_doc_text(
            doc_path.read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return ""


def _fetch_public_doc(path: str, timeout: int = 8) -> str:
    url = _docs_url(path)
    try:
        response = requests.get(
            url,
            headers={"accept": "text/html, text/plain;q=0.9"},
            timeout=timeout,
        )
    except requests.RequestException:
        return ""
    if response.status_code >= 400:
        return ""
    return _normalize_doc_text(response.text, rendered_html=True)


def _read_doc_context_source(docs_root: Path | None, path: str) -> tuple[str, str]:
    if docs_root:
        text = _read_local_doc(docs_root, path)
        if text:
            return text, "local"
    text = _fetch_public_doc(path)
    return (text, "web") if text else ("", "")


def _service_doc_path(config_key: str | None, process_name: str) -> str | None:
    key = str(config_key or "").lower()
    if key in SERVICE_DOC_PATHS:
        return SERVICE_DOC_PATHS[key]
    normalized_name = str(process_name or "").lower()
    for service_key, path in SERVICE_DOC_PATHS.items():
        if service_key.replace("_", " ") in normalized_name:
            return path
    return None


def _score_doc(entry: dict, haystack: str, service_doc_path: str | None) -> int:
    score = 0
    if entry["path"] == service_doc_path:
        score += 80
    for keyword in entry.get("keywords", []):
        if keyword.lower() in haystack:
            score += 10
    path_bits = entry["path"].replace("-", " ").replace("_", " ").replace("/", " ")
    for bit in path_bits.split():
        if len(bit) > 3 and bit.lower() in haystack:
            score += 2
    return score


def _build_docs_context(
    bundle: dict,
    ai_config: dict,
    request: AiDiagnosticRequest | AiStackDiagnosticRequest,
) -> dict:
    docs_root = _find_docs_root()
    max_chars = max(
        1000,
        min(
            int(request.max_docs_chars or ai_config.get("max_docs_chars") or 12000),
            60000,
        ),
    )

    haystack = " ".join(
        [
            str(bundle.get("process_name") or ""),
            str(bundle.get("scope") or ""),
            str(bundle.get("config_key") or ""),
            str(bundle.get("service_path") or ""),
            str(bundle.get("question") or ""),
            json.dumps(bundle.get("service_status") or {}, sort_keys=True),
            json.dumps(bundle.get("stack_summary") or {}, sort_keys=True)[:4000],
            json.dumps(bundle.get("processes") or [], sort_keys=True)[:4000],
            json.dumps(bundle.get("logs") or {}, sort_keys=True)[:4000],
        ]
    ).lower()
    service_doc_path = _service_doc_path(
        bundle.get("config_key"), bundle.get("process_name")
    )

    entries_by_path = {entry["path"]: dict(entry) for entry in DOCS_CONTEXT_INDEX}
    if service_doc_path:
        entries_by_path.setdefault(
            service_doc_path,
            {
                "path": service_doc_path,
                "title": service_doc_path.rsplit("/", 1)[-1].removesuffix(".md"),
                "keywords": [],
            },
        )

    scored = []
    for entry in entries_by_path.values():
        if docs_root and not (docs_root / entry["path"]).exists():
            continue
        score = _score_doc(entry, haystack, service_doc_path)
        if score > 0 or entry["path"] in {
            "frontend/service-pages.md",
            "api/process.md",
            "architecture/backend.md",
        }:
            scored.append((score, entry))

    scored.sort(key=lambda item: (-item[0], item[1]["path"]))

    sources = []
    remaining = max_chars
    for score, entry in scored[:6]:
        if remaining <= 0:
            break
        text, source = _read_doc_context_source(docs_root, entry["path"])
        if not text:
            continue
        excerpt = text[:remaining].strip()
        if not excerpt:
            continue
        sources.append(
            {
                "title": entry.get("title") or entry["path"],
                "path": entry["path"],
                "url": _docs_url(entry["path"]),
                "source": source,
                "score": score,
                "excerpt": excerpt,
            }
        )
        remaining -= len(excerpt)

    return {
        "available": bool(sources),
        "source": "local" if docs_root else "web",
        "docs_root": str(docs_root) if docs_root else "",
        "note": (
            ""
            if sources
            else "No matching DUMB docs context could be loaded from local files or dumbarr.com."
        ),
        "max_chars": max_chars,
        "sources": sources,
    }


def _build_diagnostic_bundle(
    request: AiDiagnosticRequest,
    ai_config: dict,
    api_state,
    logger,
    current_user: str,
    history_manager=None,
    metrics_collector=None,
) -> dict:
    process_name = str(request.process_name or "").strip()
    if not process_name:
        raise HTTPException(status_code=400, detail="process_name is required")

    service_config, service_path = _find_service_config_with_path(
        CONFIG_MANAGER.config, process_name
    )
    if not service_config:
        raise HTTPException(status_code=404, detail="Service not found")

    include_logs = (
        ai_config.get("include_logs", True)
        if request.include_logs is None
        else request.include_logs
    )
    include_service_config = (
        ai_config.get("include_service_config", True)
        if request.include_service_config is None
        else request.include_service_config
    )
    include_dependency_graph = (
        ai_config.get("include_dependency_graph", True)
        if request.include_dependency_graph is None
        else request.include_dependency_graph
    )
    include_docs_context = (
        ai_config.get("include_docs_context", True)
        if request.include_docs_context is None
        else request.include_docs_context
    )
    include_process_list = (
        ai_config.get("include_process_list", False)
        if request.include_process_list is None
        else request.include_process_list
    )
    include_metrics = (
        ai_config.get("include_metrics", True)
        if request.include_metrics is None
        else request.include_metrics
    )
    include_change_history = (
        ai_config.get("include_change_history", True)
        if request.include_change_history is None
        else request.include_change_history
    )
    include_native_diagnostics = (
        ai_config.get("include_native_diagnostics", True)
        if request.include_native_diagnostics is None
        else request.include_native_diagnostics
    )
    deep_log_scan = (
        ai_config.get("deep_log_scan", True)
        if request.deep_log_scan is None
        else request.deep_log_scan
    )
    max_log_chars = request.max_log_chars or ai_config.get("max_log_chars", 20000)
    window_hours = request.window_hours or ai_config.get("diagnostic_window_hours", 24)
    comparison = request.comparison or ai_config.get(
        "comparison_mode", "previous_period"
    )
    max_log_scan_mb = request.max_log_scan_mb or ai_config.get("max_log_scan_mb", 128)

    key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
    all_events = (
        DiagnosticEventStore().list(
            process_name=process_name,
            since=time.time() - (90 * 86400),
            limit=500,
        )
        if include_change_history
        else []
    )
    windows = resolve_windows(
        window_hours=float(window_hours),
        comparison=str(comparison),
        events=all_events,
    )
    bundle = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dumb_product": DUMB_PRODUCT_FACTS,
        "process_name": process_name,
        "config_key": key,
        "instance_name": instance_name,
        "service_path": service_path,
        "service_status": (
            api_state.get_status_details(process_name, include_health=True)
            if api_state
            else {}
        ),
        "question": request.question or "",
        "preset": request.preset or "",
        "diagnostic_window": {
            "current": {
                "start": datetime.fromtimestamp(
                    windows["current"]["since"], tz=timezone.utc
                ).isoformat(),
                "end": datetime.fromtimestamp(
                    windows["current"]["until"], tz=timezone.utc
                ).isoformat(),
            },
            "baseline": (
                {
                    "start": datetime.fromtimestamp(
                        windows["baseline"]["since"], tz=timezone.utc
                    ).isoformat(),
                    "end": datetime.fromtimestamp(
                        windows["baseline"]["until"], tz=timezone.utc
                    ).isoformat(),
                }
                if windows.get("baseline")
                else None
            ),
            "comparison": windows["comparison"],
            "boundary_event": strip_private_fields(windows.get("boundary_event")),
        },
    }

    if include_service_config:
        bundle["service_config"] = _redact_value(service_config)

    if include_dependency_graph:
        try:
            bundle["dependency_graph"] = dependency_graph(
                process_name=process_name,
                scope="runtime",
                api_state=api_state,
                logger=logger,
                current_user=current_user,
            )
        except Exception as exc:
            logger.debug("AI diagnostic dependency graph unavailable: %s", exc)
            bundle["dependency_graph_error"] = "Dependency graph unavailable."

    if include_process_list:
        bundle["processes"] = [
            _redact_value(
                {
                    "name": entry.get("name"),
                    "process_name": entry.get("process_name"),
                    "config_key": entry.get("config_key"),
                    "enabled": entry.get("enabled"),
                    "status": (
                        api_state.get_status(entry.get("process_name"))
                        if api_state and entry.get("process_name")
                        else "unknown"
                    ),
                }
            )
            for entry in _collect_process_entries()
        ]

    log_scan = None
    if include_logs:
        log_path = find_log_file(process_name, logger)
        if log_path and log_path.exists():
            bundle["logs"] = {
                "file": log_path.name,
                "tail_chars": int(max_log_chars),
                "content": _tail_log(log_path, int(max_log_chars)),
            }
            if deep_log_scan:
                log_scan = scan_retained_logs(
                    log_path,
                    since=windows["current"]["since"],
                    until=windows["current"]["until"],
                    question=request.question or "",
                    max_scan_mb=int(max_log_scan_mb),
                )
                bundle["log_analysis"] = strip_private_fields(log_scan)
                if windows.get("baseline"):
                    baseline_scan = scan_retained_logs(
                        log_path,
                        since=windows["baseline"]["since"],
                        until=windows["baseline"]["until"],
                        question=request.question or "",
                        max_scan_mb=int(max_log_scan_mb),
                        max_excerpts=20,
                    )
                    bundle["log_analysis"]["baseline"] = strip_private_fields(
                        baseline_scan
                    )
        else:
            bundle["logs"] = {"content": "", "note": "No log file found."}

    if include_change_history:
        bundle["change_history"] = [
            strip_private_fields(event)
            for event in all_events
            if event.get("timestamp", 0)
            >= ((windows.get("baseline") or windows["current"])["since"])
        ][:100]

    if include_metrics and history_manager is not None:
        baseline = windows.get("baseline")
        bundle["runtime_metrics"] = build_runtime_comparison(
            history_manager,
            process_name,
            since=windows["current"]["since"],
            until=windows["current"]["until"],
            comparison_since=baseline["since"] if baseline else None,
            comparison_until=baseline["until"] if baseline else None,
        )
        if metrics_collector is not None:
            try:
                database_health = metrics_collector.database_health.snapshot(
                    CONFIG_MANAGER.config,
                    details=True,
                    refresh_if_stale=False,
                    process_name=process_name,
                )
                bundle["database_health"] = _redact_diagnostic_paths(database_health)
            except Exception as exc:
                logger.debug("AI database health evidence unavailable: %s", exc)
                bundle["database_health"] = {
                    "available": False,
                    "reason": "Database health evidence is unavailable.",
                }

    if include_native_diagnostics:
        bundle["native_diagnostics"] = collect_native_diagnostics(
            key,
            service_config,
            windows=windows,
            log_scan=log_scan,
        )

    bundle["recommendations"] = build_recommendation_context(
        {
            "logs": bundle.get("log_analysis") or {},
            "runtime_metrics": bundle.get("runtime_metrics") or {},
            "native": bundle.get("native_diagnostics") or {},
        }
    )
    bundle["diagnostic_coverage"] = {
        "status": True,
        "config": bool(include_service_config),
        "dependency_graph": bool(include_dependency_graph),
        "retained_logs": bool(log_scan),
        "metrics_history": bool((bundle.get("runtime_metrics") or {}).get("available")),
        "database_health": bool(bundle.get("database_health")),
        "change_history": bool(include_change_history),
        "native_collector": bool(
            (bundle.get("native_diagnostics") or {}).get("available")
        ),
        "docs": bool((bundle.get("docs_context") or {}).get("available")),
    }

    if include_docs_context:
        bundle["docs_context"] = _build_docs_context(bundle, ai_config, request)
        bundle["diagnostic_coverage"]["docs"] = bool(
            bundle["docs_context"].get("available")
        )
    evidence_sources = sum(
        bool(value)
        for key, value in bundle["diagnostic_coverage"].items()
        if key != "status"
    )
    bundle["diagnostic_coverage"]["confidence_hint"] = (
        "high"
        if evidence_sources >= 5
        else "medium" if evidence_sources >= 3 else "low"
    )

    return bundle


def _compact_process_entry(entry: dict, api_state) -> dict:
    process_name = entry.get("process_name")
    status_details = (
        api_state.get_status_details(process_name, include_health=True)
        if api_state and process_name
        else {}
    )
    return _redact_value(
        {
            "name": entry.get("name"),
            "process_name": process_name,
            "config_key": entry.get("config_key"),
            "enabled": entry.get("enabled"),
            "version": entry.get("version"),
            "status": status_details.get("status")
            or (
                api_state.get_status(process_name)
                if api_state and process_name
                else "unknown"
            ),
            "healthy": status_details.get("healthy"),
            "health_reason": status_details.get("health_reason"),
        }
    )


def _summarize_stack_processes(processes: list[dict], api_state) -> dict:
    services = [_compact_process_entry(entry, api_state) for entry in processes]
    enabled = [service for service in services if service.get("enabled") is True]
    unhealthy = [service for service in enabled if service.get("healthy") is False]
    stopped = [
        service
        for service in enabled
        if str(service.get("status") or "").lower() == "stopped"
    ]
    unknown = [
        service
        for service in enabled
        if str(service.get("status") or "").lower() in {"", "unknown", "none"}
    ]
    running = [
        service
        for service in enabled
        if str(service.get("status") or "").lower() == "running"
    ]
    return {
        "counts": {
            "total": len(services),
            "enabled": len(enabled),
            "running": len(running),
            "stopped": len(stopped),
            "unhealthy": len(unhealthy),
            "unknown": len(unknown),
        },
        "attention": {
            "unhealthy": unhealthy,
            "stopped": stopped,
            "unknown": unknown,
        },
    }


def _build_stack_dependency_graph(
    processes: list[dict],
    api_state,
    logger,
    current_user: str,
    max_services: int,
) -> dict:
    nodes_by_id = {}
    edges_by_key = {}
    errors = []
    enabled_processes = [
        entry
        for entry in processes
        if entry.get("enabled") is True and entry.get("process_name")
    ][:max_services]

    for entry in enabled_processes:
        process_name = entry.get("process_name")
        try:
            graph = dependency_graph(
                process_name=process_name,
                scope="runtime",
                api_state=api_state,
                logger=logger,
                current_user=current_user,
            )
        except Exception as exc:
            errors.append({"process_name": process_name, "error": str(exc)})
            continue
        for node in graph.get("nodes") or []:
            node_id = node.get("id") or node.get("process_name")
            if node_id:
                nodes_by_id[node_id] = node
        for edge in graph.get("edges") or []:
            edge_key = (
                edge.get("source"),
                edge.get("target"),
                edge.get("strength"),
                tuple(edge.get("signals") or []),
            )
            edges_by_key[edge_key] = edge

    return {
        "scope": "runtime",
        "partial": bool(errors),
        "nodes": list(nodes_by_id.values()),
        "edges": list(edges_by_key.values()),
        "errors": errors[:10],
    }


def _stack_log_targets(stack_summary: dict) -> list[str]:
    targets = []
    for group in ("unhealthy", "stopped", "unknown"):
        for service in stack_summary.get("attention", {}).get(group, []) or []:
            process_name = service.get("process_name")
            if process_name and process_name not in targets:
                targets.append(process_name)
    return targets[:12]


def _stack_evidence_targets(
    processes: list[dict],
    stack_summary: dict,
    question: str,
    limit: int = 12,
) -> list[str]:
    targets = _stack_log_targets(stack_summary)
    lowered_question = str(question or "").lower()
    enabled = [
        entry
        for entry in processes
        if entry.get("enabled") is True and entry.get("process_name")
    ]
    for entry in enabled:
        names = (
            entry.get("process_name"),
            entry.get("name"),
            entry.get("config_key"),
        )
        if any(name and str(name).lower() in lowered_question for name in names):
            process_name = entry["process_name"]
            if process_name not in targets:
                targets.append(process_name)
    if any(
        term in lowered_question
        for term in ("performance", "running", "health", "optimiz", "change")
    ):
        for entry in enabled:
            if entry["process_name"] not in targets:
                targets.append(entry["process_name"])
            if len(targets) >= limit:
                break
    return targets[:limit]


def _is_workflow_planning_question(question: str) -> bool:
    text = str(question or "").lower()
    planning_terms = (
        "what services",
        "which services",
        "what should i use",
        "which should i use",
        "recommend",
        "setup",
        "set up",
        "workflow",
        "usenet",
        "debrid",
    )
    return any(term in text for term in planning_terms)


def _is_usenet_question(question: str) -> bool:
    return "usenet" in str(question or "").lower()


def _is_product_identity_question(question: str) -> bool:
    text = str(question or "").lower()
    if "dumb" not in text:
        return False
    identity_terms = (
        "stand for",
        "stands for",
        "what is dumb",
        "what's dumb",
        "define dumb",
        "acronym",
        "expansion",
        "full name",
        "meaning",
    )
    return any(term in text for term in identity_terms)


def _authoritative_product_identity_answer() -> str:
    product = DUMB_PRODUCT_FACTS
    return "\n".join(
        [
            "## Direct Answer",
            "",
            f"DUMB stands for **{product['expansion']}**.",
            "",
            "## Why",
            "",
            "This is a fixed DUMB product fact included in the diagnostic bundle. Do not use other acronym expansions for DUMB.",
        ]
    )


def _process_lookup(bundle: dict) -> dict[str, dict]:
    lookup = {}
    for process in bundle.get("processes") or []:
        if not isinstance(process, dict):
            continue
        names = {
            str(process.get("name") or "").lower(),
            str(process.get("process_name") or "").lower(),
            str(process.get("config_key") or "").lower(),
        }
        for name in names:
            if name:
                lookup[name] = process
    return lookup


def _service_state(processes: dict[str, dict], *keys: str) -> str:
    for key in keys:
        process = processes.get(key.lower())
        if process:
            status = process.get("status") or process.get("state") or "configured"
            healthy = process.get("healthy")
            if healthy is False:
                return f"{status}, unhealthy"
            return str(status)
    return "not currently enabled/listed"


def _authoritative_usenet_answer(bundle: dict) -> str:
    processes = _process_lookup(bundle)
    decypharr_state = _service_state(processes, "decypharr")
    nzbdav_state = _service_state(processes, "infinidysk")
    altmount_state = _service_state(processes, "altmount")
    prowlarr_state = _service_state(processes, "prowlarr", "Prowlarr")
    rclone_state = _service_state(processes, "rclone")

    return "\n".join(
        [
            "## Direct Answer",
            "",
            "For Usenet inside DUMB, choose one of the DUMB-native workflow services: **Decypharr**, **InfiniDysk**, or **AltMount**. Do not add SABnzbd, NZBGet, or NZBHydra as the primary recommendation unless you intentionally want an external/non-DUMB download-client workflow.",
            "",
            "## Recommended DUMB Path",
            "",
            "1. **Decypharr**: best fit if you want one workflow that can cover debrid plus native Usenet-style Arr integration.",
            "2. **InfiniDysk**: best fit if you want a dedicated Usenet WebDAV/SABnzbd-compatible workflow managed by DUMB.",
            "3. **AltMount**: best fit if you prefer the AltMount Usenet workflow or want to compare it alongside InfiniDysk.",
            "",
            "## Support Services",
            "",
            "- **Prowlarr**: use it for indexer management and syncing indexers to Sonarr/Radarr/Lidarr/Whisparr.",
            "- **Sonarr/Radarr/Lidarr/Whisparr**: keep these as automation clients, then wire their `core_service` to the selected DUMB workflow service.",
            "- **rclone**: use it only when the selected workflow needs mount support.",
            "- **PostgreSQL/pgAdmin**: support database/admin services; they are not the Usenet workflow itself.",
            "",
            "## Current Stack Signal",
            "",
            f"- Decypharr: {decypharr_state}",
            f"- InfiniDysk: {nzbdav_state}",
            f"- AltMount: {altmount_state}",
            f"- Prowlarr: {prowlarr_state}",
            f"- rclone: {rclone_state}",
            "",
            "## Next Steps",
            "",
            "1. Pick **Decypharr**, **InfiniDysk**, or **AltMount** as the Usenet workflow service.",
            "2. Start or enable **Prowlarr** if you want indexer management.",
            "3. Point Arr apps at the chosen workflow with `core_service`.",
            "4. Use the selected service page's AI Assist for service-specific setup or log troubleshooting.",
        ]
    )


def _looks_like_external_usenet_recommendation(analysis: str) -> bool:
    text = str(analysis or "").lower()
    forbidden = ("sabnzbd", "nzbget", "nzbhydra")
    primary_language = (
        "recommend",
        "choose",
        "install",
        "add one",
        "primary",
        "download client",
        "set up",
    )
    return any(term in text for term in forbidden) and any(
        term in text for term in primary_language
    )


def _finalize_stack_analysis(bundle: dict, analysis: str) -> str:
    question = bundle.get("question") or ""
    if _is_product_identity_question(question):
        return _authoritative_product_identity_answer()
    if not (_is_workflow_planning_question(question) and _is_usenet_question(question)):
        return analysis
    authoritative = _authoritative_usenet_answer(bundle)
    if _looks_like_external_usenet_recommendation(analysis):
        return authoritative
    if not analysis:
        return authoritative
    return f"{authoritative}\n\n## Provider Notes\n\n{analysis}"


def _build_stack_diagnostic_bundle(
    request: AiStackDiagnosticRequest,
    ai_config: dict,
    api_state,
    logger,
    current_user: str,
    history_manager=None,
    metrics_collector=None,
) -> dict:
    max_services = max(5, min(int(request.max_services or 60), 120))
    include_logs = (
        ai_config.get("include_logs", True)
        if request.include_logs is None
        else request.include_logs
    )
    include_service_config = request.include_service_config is True
    include_dependency_graph = (
        ai_config.get("include_dependency_graph", True)
        if request.include_dependency_graph is None
        else request.include_dependency_graph
    )
    include_docs_context = (
        ai_config.get("include_docs_context", True)
        if request.include_docs_context is None
        else request.include_docs_context
    )
    include_process_list = request.include_process_list is not False
    include_metrics = (
        ai_config.get("include_metrics", True)
        if request.include_metrics is None
        else request.include_metrics
    )
    include_change_history = (
        ai_config.get("include_change_history", True)
        if request.include_change_history is None
        else request.include_change_history
    )
    include_native_diagnostics = (
        ai_config.get("include_native_diagnostics", True)
        if request.include_native_diagnostics is None
        else request.include_native_diagnostics
    )
    deep_log_scan = (
        ai_config.get("deep_log_scan", True)
        if request.deep_log_scan is None
        else request.deep_log_scan
    )
    max_log_chars = max(
        500,
        min(int(request.max_log_chars or ai_config.get("max_log_chars", 20000)), 50000),
    )
    max_log_scan_mb = max(
        1,
        min(
            int(request.max_log_scan_mb or ai_config.get("max_log_scan_mb", 128)),
            1024,
        ),
    )
    events = (
        DiagnosticEventStore().list(
            since=time.time() - (90 * 86400),
            limit=1000,
        )
        if include_change_history
        else []
    )
    windows = resolve_windows(
        window_hours=float(
            request.window_hours or ai_config.get("diagnostic_window_hours", 24)
        ),
        comparison=str(
            request.comparison or ai_config.get("comparison_mode", "previous_period")
        ),
        events=events,
    )

    processes = _collect_process_entries()[:max_services]
    stack_summary = _summarize_stack_processes(processes, api_state)
    bundle = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dumb_product": DUMB_PRODUCT_FACTS,
        "scope": "stack",
        "question": request.question or "",
        "preset": request.preset or "",
        "stack_summary": stack_summary,
        "dumb_service_catalog": DUMB_SERVICE_CATALOG,
        "dumb_workflow_rules": DUMB_WORKFLOW_RULES,
        "diagnostic_window": {
            "current": {
                "start": datetime.fromtimestamp(
                    windows["current"]["since"], tz=timezone.utc
                ).isoformat(),
                "end": datetime.fromtimestamp(
                    windows["current"]["until"], tz=timezone.utc
                ).isoformat(),
            },
            "baseline": (
                {
                    "start": datetime.fromtimestamp(
                        windows["baseline"]["since"], tz=timezone.utc
                    ).isoformat(),
                    "end": datetime.fromtimestamp(
                        windows["baseline"]["until"], tz=timezone.utc
                    ).isoformat(),
                }
                if windows.get("baseline")
                else None
            ),
            "comparison": windows["comparison"],
        },
    }

    if include_process_list:
        bundle["processes"] = [
            _compact_process_entry(entry, api_state) for entry in processes
        ]

    if include_dependency_graph:
        bundle["dependency_graph"] = _build_stack_dependency_graph(
            processes, api_state, logger, current_user, max_services
        )

    if include_service_config:
        configs = {}
        for entry in processes:
            process_name = entry.get("process_name")
            if process_name and entry.get("enabled") is True:
                configs[process_name] = _redact_value(entry.get("config") or {})
        bundle["service_configs"] = configs

    if include_logs:
        logs = {}
        log_analysis = {}
        per_service_chars = max(500, min(int(max_log_chars / 4), 8000))
        targets = _stack_evidence_targets(
            processes,
            stack_summary,
            request.question or "",
        )
        per_service_scan_mb = max(1, int(max_log_scan_mb / max(1, len(targets))))
        for process_name in targets:
            log_path = find_log_file(process_name, logger)
            if log_path and log_path.exists():
                logs[process_name] = {
                    "file": log_path.name,
                    "tail_chars": per_service_chars,
                    "content": _tail_log(log_path, per_service_chars),
                }
                if deep_log_scan:
                    log_analysis[process_name] = strip_private_fields(
                        scan_retained_logs(
                            log_path,
                            since=windows["current"]["since"],
                            until=windows["current"]["until"],
                            question=request.question or "",
                            max_scan_mb=per_service_scan_mb,
                            max_excerpts=20,
                        )
                    )
            else:
                logs[process_name] = {"content": "", "note": "No log file found."}
        bundle["logs"] = logs
        if log_analysis:
            bundle["log_analysis"] = log_analysis

    process_names = [
        entry["process_name"]
        for entry in processes
        if entry.get("enabled") is True and entry.get("process_name")
    ]
    if include_metrics and history_manager is not None:
        baseline = windows.get("baseline")
        bundle["runtime_metrics"] = build_stack_runtime_comparison(
            history_manager,
            process_names,
            since=windows["current"]["since"],
            until=windows["current"]["until"],
            comparison_since=baseline["since"] if baseline else None,
            comparison_until=baseline["until"] if baseline else None,
        )

    if include_change_history:
        earliest = (windows.get("baseline") or windows["current"])["since"]
        bundle["change_history"] = [
            strip_private_fields(event)
            for event in events
            if event.get("timestamp", 0) >= earliest
        ][:200]

    if include_native_diagnostics:
        native = {}
        for entry in processes:
            if entry.get("enabled") is not True:
                continue
            if str(entry.get("config_key") or "").lower() != "infinidysk":
                continue
            process_name = entry.get("process_name")
            service_config, _ = _find_service_config_with_path(
                CONFIG_MANAGER.config,
                process_name,
            )
            if service_config:
                native[process_name] = collect_native_diagnostics(
                    entry.get("config_key"),
                    service_config,
                    windows=windows,
                    log_scan=None,
                )
        if native:
            bundle["native_diagnostics"] = native

    bundle["diagnostic_coverage"] = {
        "processes": len(process_names),
        "retained_log_services": len(bundle.get("log_analysis") or {}),
        "metrics_history": bool((bundle.get("runtime_metrics") or {}).get("available")),
        "change_history": bool(include_change_history),
        "native_collectors": len(bundle.get("native_diagnostics") or {}),
        "dependency_graph": bool(include_dependency_graph),
        "docs": False,
    }

    if include_docs_context:
        bundle["docs_context"] = _build_docs_context(bundle, ai_config, request)
        bundle["diagnostic_coverage"]["docs"] = bool(
            bundle["docs_context"].get("available")
        )
    evidence_sources = sum(
        (int(value > 0) if isinstance(value, (int, float)) else int(bool(value)))
        for key, value in bundle["diagnostic_coverage"].items()
        if key != "processes"
    )
    bundle["diagnostic_coverage"]["confidence_hint"] = (
        "high"
        if evidence_sources >= 4
        else "medium" if evidence_sources >= 2 else "low"
    )

    return bundle


def _truncate_text(value: Any, max_chars: int) -> str:
    text = str(value or "")
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars].rstrip()}\n[TRUNCATED {len(text) - max_chars} chars]"


def _compact_attention(stack_summary: dict, limit: int = 5) -> dict:
    attention = stack_summary.get("attention") or {}
    return {
        group: (attention.get(group) or [])[:limit]
        for group in ("unhealthy", "stopped", "unknown")
    }


def _compact_dependency_graph(
    graph: dict, max_nodes: int = 40, max_edges: int = 60
) -> dict:
    if not isinstance(graph, dict):
        return {}
    nodes = []
    for node in (graph.get("nodes") or [])[:max_nodes]:
        if not isinstance(node, dict):
            continue
        nodes.append(
            {
                "id": node.get("id") or node.get("process_name"),
                "label": node.get("label"),
                "state": node.get("state"),
                "key": node.get("key"),
            }
        )
    edges = []
    for edge in (graph.get("edges") or [])[:max_edges]:
        if not isinstance(edge, dict):
            continue
        edges.append(
            {
                "source": edge.get("source"),
                "target": edge.get("target"),
                "strength": edge.get("strength"),
                "signals": edge.get("signals"),
            }
        )
    return {
        "scope": graph.get("scope"),
        "partial": graph.get("partial"),
        "nodes": nodes,
        "edges": edges,
        "omitted": {
            "nodes": max(0, len(graph.get("nodes") or []) - len(nodes)),
            "edges": max(0, len(graph.get("edges") or []) - len(edges)),
        },
        "errors": (graph.get("errors") or [])[:5],
    }


def _compact_docs_context(context: dict, max_chars: int = 3500) -> dict:
    if not isinstance(context, dict):
        return {}
    sources = []
    remaining = max_chars
    for source in context.get("sources") or []:
        if remaining <= 0 or not isinstance(source, dict):
            break
        excerpt = _truncate_text(source.get("excerpt") or "", min(900, remaining))
        if not excerpt:
            continue
        sources.append(
            {
                "title": source.get("title"),
                "path": source.get("path"),
                "url": source.get("url"),
                "source": source.get("source"),
                "excerpt": excerpt,
            }
        )
        remaining -= len(excerpt)
    return {
        "available": bool(sources),
        "source": context.get("source"),
        "note": context.get("note"),
        "sources": sources,
    }


def _compact_logs(logs: dict, max_chars: int = 1800) -> dict:
    compact = {}
    remaining = max_chars
    for process_name, payload in (logs or {}).items():
        if remaining <= 0:
            break
        if not isinstance(payload, dict):
            continue
        content = _truncate_text(payload.get("content") or "", min(900, remaining))
        compact[process_name] = {
            "note": payload.get("note"),
            "content": content,
        }
        remaining -= len(content)
    return compact


def _compact_stack_bundle_for_provider(bundle: dict) -> dict:
    stack_summary = bundle.get("stack_summary") or {}
    planning_question = _is_workflow_planning_question(bundle.get("question") or "")
    compact = {
        "generated_at": bundle.get("generated_at"),
        "dumb_product": bundle.get("dumb_product") or DUMB_PRODUCT_FACTS,
        "scope": "stack",
        "question": bundle.get("question"),
        "analysis_mode": "workflow_planning" if planning_question else "diagnostic",
        "stack_summary": {
            "counts": stack_summary.get("counts") or {},
            "attention": _compact_attention(stack_summary),
        },
        "diagnostic_window": bundle.get("diagnostic_window"),
        "diagnostic_coverage": bundle.get("diagnostic_coverage"),
    }
    if bundle.get("dumb_service_catalog"):
        compact["dumb_service_catalog"] = bundle.get("dumb_service_catalog")
    if bundle.get("dumb_workflow_rules"):
        compact["dumb_workflow_rules"] = bundle.get("dumb_workflow_rules")
    if bundle.get("processes"):
        compact["processes"] = (bundle.get("processes") or [])[:30]
    if bundle.get("dependency_graph"):
        compact["dependency_graph"] = _compact_dependency_graph(
            bundle.get("dependency_graph") or {}
        )
    if bundle.get("logs") and not planning_question:
        compact["logs"] = _compact_logs(bundle.get("logs") or {})
    elif bundle.get("logs") and planning_question:
        compact["logs_note"] = (
            "Log tails were omitted from the provider prompt because this is a "
            "workflow-planning question; use service AI for log-specific diagnosis."
        )
    if bundle.get("service_configs"):
        compact["service_configs_note"] = (
            "Full service configs were omitted from the provider prompt to fit local model context. "
            "Use service-scoped AI for detailed config analysis."
        )
    if bundle.get("log_analysis") and not planning_question:
        compact["log_analysis"] = {
            process_name: {
                "coverage": payload.get("coverage"),
                "levels": payload.get("levels"),
                "restart_markers": payload.get("restart_markers"),
                "stop_markers": payload.get("stop_markers"),
                "top_error_signatures": (payload.get("top_error_signatures") or [])[:5],
                "new_error_signatures": (payload.get("new_error_signatures") or [])[:5],
                "excerpts": (payload.get("excerpts") or [])[:8],
            }
            for process_name, payload in (bundle.get("log_analysis") or {}).items()
        }
    if bundle.get("runtime_metrics"):
        runtime = bundle.get("runtime_metrics") or {}
        compact["runtime_metrics"] = {
            "available": runtime.get("available"),
            "truncated": runtime.get("truncated"),
            "services": dict(list((runtime.get("services") or {}).items())[:30]),
        }
    if bundle.get("change_history"):
        compact["change_history"] = (bundle.get("change_history") or [])[:20]
    if bundle.get("native_diagnostics"):
        compact["native_diagnostics"] = bundle.get("native_diagnostics")
    if bundle.get("docs_context"):
        compact["docs_context"] = _compact_docs_context(
            bundle.get("docs_context") or {}
        )
    return compact


def _bundle_for_provider(bundle: dict) -> dict:
    if bundle.get("scope") == "stack":
        return _compact_stack_bundle_for_provider(bundle)
    return bundle


def _diagnostic_messages(bundle: dict) -> list[dict]:
    product_facts = bundle.get("dumb_product") or DUMB_PRODUCT_FACTS
    workflow_rules = bundle.get("dumb_workflow_rules") or {}
    product_block = (
        "DUMB PRODUCT FACTS:\n"
        + json.dumps(product_facts, indent=2, sort_keys=True)
        + "\n\n"
        "Use this expansion exactly; do not invent another expansion for DUMB.\n\n"
    )
    rule_block = ""
    if workflow_rules:
        rule_block = (
            "CRITICAL DUMB WORKFLOW RULES:\n"
            + json.dumps(workflow_rules, indent=2, sort_keys=True)
            + "\n\n"
            "If these rules conflict with generic model knowledge, follow these rules.\n\n"
        )

    system = (
        "You are the DUMB operator assistant. Diagnose service, startup, proxy, "
        "configuration, workflow, and dependency questions from the provided redacted "
        "runtime bundle. DUMB stands for Distributed Unlimited Media Bridge. "
        "Use docs_context when present as the project documentation "
        "source of truth, and treat dumb_service_catalog as authoritative for DUMB "
        "workflow planning. Answer the user's question directly before summarizing data. "
        "If the question asks what to use, compare the relevant DUMB services and give "
        "a recommended path. For Usenet planning, compare Decypharr, InfiniDysk, AltMount, "
        "and the Arr/Prowlarr/rclone support roles. Do not recommend external SABnzbd "
        "or NZBGet as primary DUMB services unless the user explicitly asks for external "
        "clients; if you mention them, label them as external/non-DUMB. Do not merely "
        "describe the JSON structure. Write valid GitHub-flavored Markdown. Cite concrete "
        "evidence with timestamps, metric names, log file names/line numbers, change "
        "events, or documentation URLs when available. Always state the diagnostic "
        "window, evidence coverage, and a confidence level. Separate facts, correlations, "
        "likely causes, and guesses. Prefer measured before/after values over adjectives. "
        "Recommend only reviewable actions and include impact, risk, and whether a restart "
        "would be required. Do not invent configuration values, claim changes were "
        "applied, or ask to run unrestricted shell commands or arbitrary SQL."
    )
    user = (
        "Answer the operator question using this DUMB diagnostic bundle. Prefer these "
        "sections when they fit: Direct Answer, Why, Relevant Evidence, Recommended "
        "Next Steps, and Risk Notes. For planning/workflow questions, use Options and "
        "Recommendation instead of Likely Cause.\n\n"
        + product_block
        + rule_block
        + json.dumps(bundle, indent=2, sort_keys=True)
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _provider_error_detail(data: Any) -> str:
    if isinstance(data, dict):
        for key in ("detail", "error", "message", "text"):
            value = data.get(key)
            if value in (None, ""):
                continue
            if isinstance(value, dict):
                nested = _provider_error_detail(value)
                if nested:
                    return nested
            return str(value)
        return json.dumps(data, sort_keys=True)[:1000]
    if isinstance(data, list):
        return json.dumps(data)[:1000]
    return str(data or "Unknown provider error")


def _infer_open_webui_model_source(model: dict) -> tuple[str, str]:
    name = str(model.get("id") or model.get("name") or model.get("model") or "").lower()
    owned_by = str(model.get("owned_by") or model.get("ownedBy") or "").lower()
    provider = str(
        model.get("provider")
        or model.get("connection_type")
        or model.get("connection")
        or model.get("backend")
        or ""
    ).lower()
    info = model.get("info") if isinstance(model.get("info"), dict) else {}
    info_owned_by = str(info.get("owned_by") or info.get("ownedBy") or "").lower()
    meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
    meta_source = str(
        meta.get("source") or meta.get("provider") or meta.get("base_model_id") or ""
    ).lower()
    metadata_haystack = " ".join(
        value for value in (owned_by, provider, info_owned_by, meta_source) if value
    )

    local_markers = (
        "ollama",
        "local",
        "llama",
        "qwen",
        "deepseek",
        "gemma",
        "mistral",
        "mixtral",
        "phi",
        "starcoder",
        "codellama",
        "yi:",
        "granite",
    )
    external_markers = (
        "openai",
        "anthropic",
        "claude",
        "gpt-",
        "gpt4",
        "gemini",
        "google",
        "mistral-large",
        "cohere",
        "command-",
        "perplexity",
        "xai",
        "grok",
    )

    local_name_markers = (
        "local",
        "ollama",
        "llama",
        "qwen",
        "deepseek",
        "gemma",
        "phi",
        "starcoder",
        "codellama",
        "granite",
    )
    external_name_markers = (
        "openai",
        "gpt-",
        "gpt4",
        "claude",
        "anthropic",
        "gemini",
        "google",
        "cohere",
        "command-",
        "perplexity",
        "grok",
    )

    if any(marker in name for marker in local_name_markers):
        return "local", provider or info_owned_by or meta_source or "local"
    if any(marker in name for marker in external_name_markers):
        return "external", owned_by or provider or info_owned_by or "cloud"

    if any(marker in metadata_haystack for marker in external_markers):
        return "external", owned_by or provider or info_owned_by or "cloud"
    if any(marker in metadata_haystack for marker in local_markers):
        return "local", owned_by or provider or info_owned_by or "local"
    return "unknown", owned_by or provider or info_owned_by or ""


def _post_json(url: str, headers: dict, payload: dict, timeout: int) -> dict:
    response = requests.post(url, headers=headers, json=payload, timeout=timeout)
    try:
        data = response.json()
    except ValueError:
        data = {"text": response.text}
    if response.status_code >= 400:
        detail = _provider_error_detail(data)
        raise HTTPException(
            status_code=502,
            detail=f"AI provider request failed ({response.status_code}): {detail}",
        )
    return data


def _get_json(url: str, headers: dict, timeout: int) -> dict:
    response = requests.get(url, headers=headers, timeout=timeout)
    try:
        data = response.json()
    except ValueError:
        data = {"text": response.text}
    if response.status_code >= 400:
        detail = _provider_error_detail(data)
        raise HTTPException(
            status_code=502,
            detail=f"AI provider request failed ({response.status_code}): {detail}",
        )
    return data


def _effective_ai_config(request: AiProviderRequest | None = None) -> dict:
    config = _ai_config()
    if request is None:
        return config
    updates = request.model_dump(exclude_unset=True)
    updates.pop("prompt", None)
    existing_key = str(config.get("api_key") or "").strip()
    if updates.get("api_key") in (None, "") and existing_key:
        updates.pop("api_key", None)
    config.update(updates)
    config["base_url"] = _normalized_provider_base_url(
        config.get("provider"), config.get("base_url")
    )
    return config


def _normalize_usage(data: dict, provider: str) -> dict:
    if not isinstance(data, dict):
        return {}
    gemini_usage = (
        data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
    )
    if gemini_usage:
        normalized = {
            "provider": provider,
            "prompt_tokens": gemini_usage.get("promptTokenCount"),
            "completion_tokens": gemini_usage.get("candidatesTokenCount"),
            "total_tokens": gemini_usage.get("totalTokenCount"),
            "cached_tokens": gemini_usage.get("cachedContentTokenCount"),
            "thoughts_tokens": gemini_usage.get("thoughtsTokenCount"),
        }
        return {key: value for key, value in normalized.items() if value is not None}

    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if usage:
        prompt_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
        completion_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
        total_tokens = usage.get("total_tokens")
        if total_tokens is None and (
            prompt_tokens is not None or completion_tokens is not None
        ):
            total_tokens = int(prompt_tokens or 0) + int(completion_tokens or 0)
        normalized = {
            "provider": provider,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        return {key: value for key, value in normalized.items() if value is not None}

    prompt_tokens = data.get("prompt_eval_count")
    completion_tokens = data.get("eval_count")
    total_tokens = data.get("total_tokens")
    if total_tokens is None and (
        prompt_tokens is not None or completion_tokens is not None
    ):
        total_tokens = int(prompt_tokens or 0) + int(completion_tokens or 0)
    normalized = {
        "provider": provider,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "prompt_eval_count": prompt_tokens,
        "eval_count": completion_tokens,
        "total_duration": data.get("total_duration"),
        "load_duration": data.get("load_duration"),
        "prompt_eval_duration": data.get("prompt_eval_duration"),
        "eval_duration": data.get("eval_duration"),
    }
    return {key: value for key, value in normalized.items() if value is not None}


def _gemini_api_base() -> str:
    return GEMINI_API_BASE_URL


def _gemini_contents(messages: list[dict]) -> tuple[str, list[dict]]:
    system_parts = []
    contents = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        role = str(message.get("role") or "user").lower()
        if role == "system":
            system_parts.append(content)
            continue
        contents.append(
            {
                "role": "model" if role in {"assistant", "model"} else "user",
                "parts": [{"text": content}],
            }
        )
    return "\n\n".join(system_parts), contents


def _openai_response_input(messages: list[dict]) -> list[dict]:
    response_input = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        role = str(message.get("role") or "user").lower()
        if role == "system":
            role = "developer"
        elif role not in {"developer", "assistant", "user"}:
            role = "user"
        response_input.append({"role": role, "content": content})
    return response_input


def _openai_response_text(data: dict) -> str:
    output_text = data.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()
    text_parts = []
    for output_item in data.get("output") or []:
        if not isinstance(output_item, dict):
            continue
        for content_item in output_item.get("content") or []:
            if not isinstance(content_item, dict):
                continue
            if content_item.get("type") not in {None, "output_text", "text"}:
                continue
            text = content_item.get("text")
            if isinstance(text, str) and text.strip():
                text_parts.append(text.strip())
    return "\n".join(text_parts).strip()


def _call_ai_messages_result(
    ai_config: dict, messages: list[dict], max_tokens: int = 1600
) -> dict:
    provider = str(ai_config.get("provider") or "ollama").lower()
    model = str(ai_config.get("model") or "").strip()
    timeout = int(ai_config.get("timeout_sec") or 60)
    temperature = float(ai_config.get("temperature", 0.2))
    api_key = str(ai_config.get("api_key") or "").strip()
    base_url = str(ai_config.get("base_url") or "").rstrip("/")

    local_default = DEFAULT_AI_CONFIG["base_url"].rstrip("/")

    if provider in {"gemini", "google_gemini"}:
        if not api_key:
            raise HTTPException(
                status_code=400, detail="Google Gemini API key is not configured"
            )
        selected_model = model.removeprefix("models/") or "gemini-3.5-flash-lite"
        _reject_unavailable_model(provider, selected_model)
        system_instruction, contents = _gemini_contents(messages)
        if not contents:
            raise HTTPException(
                status_code=400, detail="Google Gemini request has no message content"
            )
        payload = {
            "contents": contents,
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        data = _post_json(
            f"{_gemini_api_base()}/models/{selected_model}:generateContent",
            {
                "x-goog-api-key": api_key,
                "content-type": "application/json",
            },
            payload,
            timeout,
        )
        candidates = data.get("candidates") or []
        parts = (
            candidates[0].get("content", {}).get("parts", [])
            if candidates and isinstance(candidates[0], dict)
            else []
        )
        text_parts = [
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, dict) and part.get("text") and not part.get("thought")
        ]
        if not text_parts:
            text_parts = [
                str(part.get("text") or "")
                for part in parts
                if isinstance(part, dict) and part.get("text")
            ]
        content = "\n".join(text_parts).strip()
        if not content:
            prompt_feedback = (
                data.get("promptFeedback")
                if isinstance(data.get("promptFeedback"), dict)
                else {}
            )
            finish_reason = (
                candidates[0].get("finishReason")
                if candidates and isinstance(candidates[0], dict)
                else None
            )
            reason = (
                prompt_feedback.get("blockReason")
                or finish_reason
                or "no text candidate"
            )
            raise HTTPException(
                status_code=502,
                detail=f"Google Gemini returned no response text ({reason})",
            )
        return {"content": content, "usage": _normalize_usage(data, provider)}

    if provider == "openai":
        if not api_key:
            raise HTTPException(
                status_code=400, detail="OpenAI API key is not configured"
            )
        selected_model = model or "gpt-4.1-mini"
        _reject_unavailable_model(provider, selected_model)
        response_input = _openai_response_input(messages)
        if not response_input:
            raise HTTPException(
                status_code=400, detail="OpenAI request has no message content"
            )
        data = _post_json(
            f"{OPENAI_API_BASE_URL}/responses",
            {
                "authorization": f"Bearer {api_key}",
                "content-type": "application/json",
            },
            {
                "model": selected_model,
                "input": response_input,
                "max_output_tokens": max(max_tokens, 512),
                "store": False,
            },
            timeout,
        )
        content = _openai_response_text(data)
        if not content:
            incomplete_details = (
                data.get("incomplete_details")
                if isinstance(data.get("incomplete_details"), dict)
                else {}
            )
            reason = (
                incomplete_details.get("reason")
                or data.get("status")
                or "no output_text item"
            )
            raise HTTPException(
                status_code=502,
                detail=f"OpenAI returned no response text ({reason})",
            )
        return {"content": content, "usage": _normalize_usage(data, provider)}

    if provider in {"anthropic", "claude"}:
        if not api_key:
            raise HTTPException(
                status_code=400, detail="Anthropic API key is not configured"
            )
        selected_model = model or "claude-sonnet-4-6"
        _reject_unavailable_model(provider, selected_model)
        payload = {
            "model": selected_model,
            "max_tokens": max_tokens,
            "system": messages[0]["content"],
            "messages": [messages[1]],
        }
        data = _post_json(
            ANTHROPIC_MESSAGES_URL,
            {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            payload,
            timeout,
        )
        parts = data.get("content") or []
        content = "\n".join(
            part.get("text", "") for part in parts if isinstance(part, dict)
        ).strip()
        return {"content": content, "usage": _normalize_usage(data, provider)}

    if provider in {
        "openai_compatible",
        "compatible",
        "litellm",
        "open_webui",
    }:
        url = base_url if base_url and base_url != local_default else ""
        if not url:
            raise HTTPException(
                status_code=400, detail="OpenAI-compatible base URL is not configured"
            )
        if provider == "open_webui" and not url.endswith("/api"):
            url = f"{url}/api"
        if not url.endswith("/chat/completions"):
            url = f"{url}/chat/completions"
        headers = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model or "gpt-4.1-mini",
            "messages": messages,
            "temperature": temperature,
        }
        data = _post_json(url, headers, payload, timeout)
        choices = data.get("choices") or []
        if choices:
            content = str(choices[0].get("message", {}).get("content", "")).strip()
        else:
            content = str(data.get("text", "")).strip()
        return {"content": content, "usage": _normalize_usage(data, provider)}

    # Ollama/local default.
    url = base_url or "http://127.0.0.1:11434"
    if url.endswith("/v1"):
        headers = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"
        data = _post_json(
            f"{url}/chat/completions",
            headers,
            {"model": model, "messages": messages, "temperature": temperature},
            timeout,
        )
        choices = data.get("choices") or []
        content = (
            str(choices[0].get("message", {}).get("content", "")).strip()
            if choices
            else ""
        )
        return {"content": content, "usage": _normalize_usage(data, provider)}

    data = _post_json(
        f"{url}/api/chat",
        {"content-type": "application/json"},
        {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        },
        timeout,
    )
    message = data.get("message") if isinstance(data, dict) else {}
    content = str((message or {}).get("content") or data.get("response") or "").strip()
    return {"content": content, "usage": _normalize_usage(data, provider)}


def _call_ai_messages(
    ai_config: dict, messages: list[dict], max_tokens: int = 1600
) -> str:
    return _call_ai_messages_result(ai_config, messages, max_tokens)["content"]


def _call_ai_provider(ai_config: dict, bundle: dict) -> dict:
    return _call_ai_messages_result(
        ai_config, _diagnostic_messages(_bundle_for_provider(bundle))
    )


def _provider_test(ai_config: dict, prompt: str | None = None) -> dict:
    if not str(ai_config.get("model") or "").strip():
        raise HTTPException(status_code=400, detail="AI model is not configured")
    messages = [
        {
            "role": "system",
            "content": "You are testing a DUMB AI provider connection. Keep the reply short.",
        },
        {
            "role": "user",
            "content": prompt
            or "Reply with one short sentence confirming the DUMB AI provider test works.",
        },
    ]
    result = _call_ai_messages_result(ai_config, messages, max_tokens=120)
    return {
        "ok": True,
        "provider": ai_config.get("provider"),
        "model": ai_config.get("model"),
        "response": result.get("content", ""),
        "usage": result.get("usage") or {},
    }


def _list_provider_models(ai_config: dict) -> dict:
    provider = str(ai_config.get("provider") or "ollama").lower()
    timeout = int(ai_config.get("timeout_sec") or 60)
    base_url = str(ai_config.get("base_url") or "").rstrip("/")
    api_key = str(ai_config.get("api_key") or "").strip()
    local_default = DEFAULT_AI_CONFIG["base_url"].rstrip("/")

    if provider in {"gemini", "google_gemini"}:
        if not api_key:
            raise HTTPException(
                status_code=400, detail="Google Gemini API key is not configured"
            )
        data = _get_json(
            f"{_gemini_api_base()}/models?pageSize=1000",
            {
                "x-goog-api-key": api_key,
                "content-type": "application/json",
            },
            timeout,
        )
        models = []
        for model_entry in data.get("models") or []:
            if not isinstance(model_entry, dict):
                continue
            supported_methods = (
                model_entry.get("supportedGenerationMethods")
                or model_entry.get("supportedActions")
                or []
            )
            if supported_methods and "generateContent" not in supported_methods:
                continue
            name = str(model_entry.get("name") or "").strip().removeprefix("models/")
            if name:
                normalized = {
                    "name": name,
                    "display_name": model_entry.get("displayName"),
                    "description": model_entry.get("description"),
                    "input_token_limit": model_entry.get("inputTokenLimit"),
                    "output_token_limit": model_entry.get("outputTokenLimit"),
                    "source": "external",
                    "source_detail": "google",
                }
                lifecycle = _gemini_model_lifecycle(name)
                if lifecycle:
                    normalized["lifecycle"] = lifecycle
                compatibility = model_compatibility(provider, name)
                if compatibility:
                    normalized["compatibility"] = compatibility
                models.append(normalized)
        models.sort(key=lambda entry: entry["name"])
        return {"provider": provider, "models": models}

    if provider == "ollama":
        url = base_url or local_default
        data = _get_json(
            f"{url}/api/tags", {"content-type": "application/json"}, timeout
        )
        models = []
        for model in data.get("models") or []:
            if not isinstance(model, dict):
                continue
            name = str(model.get("name") or model.get("model") or "").strip()
            if name:
                models.append(
                    {
                        "name": name,
                        "size": model.get("size"),
                        "modified_at": model.get("modified_at"),
                    }
                )
        return {"provider": provider, "models": models}

    if provider in {"anthropic", "claude"}:
        if not api_key:
            raise HTTPException(
                status_code=400, detail="Anthropic API key is not configured"
            )
        data = _get_json(
            f"{ANTHROPIC_MESSAGES_URL.rsplit('/messages', 1)[0]}/models?limit=1000",
            {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            timeout,
        )
        models = []
        for model in data.get("data") or []:
            if not isinstance(model, dict):
                continue
            name = str(model.get("id") or "").strip()
            if not name:
                continue
            entry = {
                "name": name,
                "display_name": model.get("display_name"),
                "created_at": model.get("created_at"),
                "max_input_tokens": model.get("max_input_tokens"),
                "max_tokens": model.get("max_tokens"),
                "source": "external",
                "source_detail": "anthropic",
            }
            lifecycle = model_lifecycle(provider, name)
            if lifecycle:
                entry["lifecycle"] = lifecycle
            compatibility = model_compatibility(provider, name)
            if compatibility:
                entry["compatibility"] = compatibility
            models.append(entry)
        models.sort(key=lambda entry: entry["name"].lower())
        return {"provider": provider, "models": models}

    if provider in {
        "openai",
        "openai_compatible",
        "compatible",
        "litellm",
        "open_webui",
    }:
        url = (
            OPENAI_API_BASE_URL
            if provider == "openai"
            else (base_url if base_url and base_url != local_default else "")
        )
        if not url:
            raise HTTPException(
                status_code=400, detail="OpenAI-compatible base URL is not configured"
            )
        if provider == "open_webui" and not url.endswith("/api"):
            url = f"{url}/api"
        headers = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"
        data = _get_json(f"{url}/models", headers, timeout)
        models = []
        for model in data.get("data") or []:
            if not isinstance(model, dict):
                continue
            name = str(model.get("id") or "").strip()
            if name:
                entry = {"name": name, "owned_by": model.get("owned_by")}
                lifecycle = (
                    model_lifecycle(provider, name)
                    if provider == "openai"
                    else model.get("lifecycle")
                )
                if isinstance(lifecycle, dict):
                    entry["lifecycle"] = lifecycle
                compatibility = (
                    model_compatibility(provider, name)
                    if provider == "openai"
                    else model.get("compatibility")
                )
                if isinstance(compatibility, dict):
                    entry["compatibility"] = compatibility
                if provider in {"open_webui", "litellm"}:
                    source, source_detail = _infer_open_webui_model_source(model)
                    entry["source"] = source
                    if source_detail:
                        entry["source_detail"] = source_detail
                models.append(entry)
        if provider == "openai":
            models.sort(key=lambda entry: entry["name"].lower())
        return {"provider": provider, "models": models}

    raise HTTPException(
        status_code=400,
        detail="Model discovery is supported for Anthropic, Gemini, Ollama, OpenAI, Open WebUI, LiteLLM, and OpenAI-compatible providers only",
    )


@ai_router.get("/settings")
def get_ai_settings(current_user: str = Depends(get_optional_current_user)):
    return _public_settings(_ai_config())


@ai_router.get("/presets")
def get_ai_presets(current_user: str = Depends(get_optional_current_user)):
    return AI_PRESETS


@ai_router.put("/settings")
def update_ai_settings(
    request: AiSettingsUpdate,
    current_user: str = Depends(get_optional_current_user),
):
    updates = request.model_dump(exclude_unset=True)
    current = _ai_config()
    before = dict(current)
    current.update(updates)
    if current.get("timeout_sec") is not None:
        current["timeout_sec"] = max(5, min(int(current["timeout_sec"]), 300))
    if current.get("max_log_chars") is not None:
        current["max_log_chars"] = max(1000, min(int(current["max_log_chars"]), 200000))
    if current.get("max_docs_chars") is not None:
        current["max_docs_chars"] = max(
            1000, min(int(current["max_docs_chars"]), 60000)
        )
    if current.get("diagnostic_window_hours") is not None:
        current["diagnostic_window_hours"] = max(
            0.25, min(float(current["diagnostic_window_hours"]), 24 * 30)
        )
    if current.get("comparison_mode") not in {
        "previous_period",
        "since_change",
        "none",
    }:
        current["comparison_mode"] = "previous_period"
    if current.get("max_log_scan_mb") is not None:
        current["max_log_scan_mb"] = max(1, min(int(current["max_log_scan_mb"]), 1024))
    if current.get("temperature") is not None:
        current["temperature"] = max(0.0, min(float(current["temperature"]), 2.0))
    _sync_active_provider_profile(current)

    CONFIG_MANAGER.config.setdefault("dumb", {})["ai"] = current
    CONFIG_MANAGER.save_config()
    record_ai_config_change(
        before,
        current,
        process_name=None,
        actor=current_user,
        source="ai_settings",
    )
    return _public_settings(current)


@ai_router.post("/profiles")
def save_ai_provider_profile(
    request: AiProviderProfileRequest,
    current_user: str = Depends(get_optional_current_user),
):
    current = _ai_config()
    before = dict(current)
    profiles = _provider_profiles(current)
    requested_id = str(request.id or "").strip()
    existing = next(
        (
            profile
            for profile in profiles
            if str(profile.get("id") or "") == requested_id
        ),
        None,
    )
    if requested_id and existing is None:
        raise HTTPException(status_code=404, detail="Provider profile was not found")
    if not requested_id and len(profiles) >= 20:
        raise HTTPException(
            status_code=400, detail="A maximum of 20 provider profiles can be saved"
        )

    profile = _profile_from_request(request, existing)
    duplicate_name = next(
        (
            item
            for item in profiles
            if str(item.get("id") or "") != profile["id"]
            and str(item.get("name") or "").strip().casefold()
            == profile["name"].casefold()
        ),
        None,
    )
    if duplicate_name:
        raise HTTPException(
            status_code=400, detail="Provider profile names must be unique"
        )

    if existing is None:
        profiles.append(profile)
    else:
        profiles = [
            profile if str(item.get("id") or "") == profile["id"] else item
            for item in profiles
        ]
    current["profiles"] = profiles
    _apply_provider_profile(current, profile)
    CONFIG_MANAGER.config.setdefault("dumb", {})["ai"] = current
    CONFIG_MANAGER.save_config()
    record_ai_config_change(
        before,
        current,
        process_name=None,
        actor=current_user,
        source="ai_provider_profile_save",
    )
    return _public_settings(current)


@ai_router.post("/profiles/{profile_id}/activate")
def activate_ai_provider_profile(
    profile_id: str,
    current_user: str = Depends(get_optional_current_user),
):
    current = _ai_config()
    before = dict(current)
    profile = next(
        (
            item
            for item in _provider_profiles(current)
            if str(item.get("id") or "") == str(profile_id or "").strip()
        ),
        None,
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Provider profile was not found")
    _apply_provider_profile(current, profile)
    CONFIG_MANAGER.config.setdefault("dumb", {})["ai"] = current
    CONFIG_MANAGER.save_config()
    record_ai_config_change(
        before,
        current,
        process_name=None,
        actor=current_user,
        source="ai_provider_profile_activate",
    )
    return _public_settings(current)


@ai_router.delete("/profiles/{profile_id}")
def delete_ai_provider_profile(
    profile_id: str,
    current_user: str = Depends(get_optional_current_user),
):
    current = _ai_config()
    before = dict(current)
    normalized_id = str(profile_id or "").strip()
    profiles = _provider_profiles(current)
    if not any(str(item.get("id") or "") == normalized_id for item in profiles):
        raise HTTPException(status_code=404, detail="Provider profile was not found")
    remaining = [
        item for item in profiles if str(item.get("id") or "") != normalized_id
    ]
    current["profiles"] = remaining
    if str(current.get("active_profile_id") or "") == normalized_id:
        if remaining:
            _apply_provider_profile(current, remaining[0])
        else:
            current["active_profile_id"] = ""
            for field in AI_PROVIDER_PROFILE_FIELDS:
                current[field] = DEFAULT_AI_CONFIG[field]
    CONFIG_MANAGER.config.setdefault("dumb", {})["ai"] = current
    CONFIG_MANAGER.save_config()
    record_ai_config_change(
        before,
        current,
        process_name=None,
        actor=current_user,
        source="ai_provider_profile_delete",
    )
    return _public_settings(current)


@ai_router.post("/test")
async def test_ai_provider(
    request: AiProviderRequest,
    current_user: str = Depends(get_optional_current_user),
):
    ai_config = _effective_ai_config(request)
    return await run_in_threadpool(_provider_test, ai_config, request.prompt)


@ai_router.post("/models")
async def list_ai_models(
    request: AiProviderRequest,
    current_user: str = Depends(get_optional_current_user),
):
    ai_config = _effective_ai_config(request)
    return await run_in_threadpool(_list_provider_models, ai_config)


@ai_router.post("/diagnose")
async def diagnose_service(
    request: AiDiagnosticRequest,
    api_state=Depends(get_api_state),
    logger=Depends(get_logger),
    history_manager=Depends(get_metrics_history_manager),
    metrics_collector=Depends(get_metrics_collector),
    current_user: str = Depends(get_optional_current_user),
):
    ai_config = _ai_config()
    bundle = await run_in_threadpool(
        _build_diagnostic_bundle,
        request,
        ai_config,
        api_state,
        logger,
        current_user,
        history_manager,
        metrics_collector,
    )
    if request.dry_run or not ai_config.get("enabled"):
        return {
            "enabled": bool(ai_config.get("enabled")),
            "provider": ai_config.get("provider"),
            "model": ai_config.get("model"),
            "analysis": "",
            "bundle": bundle,
            "usage": {},
            "dry_run": True,
            "session_id": "",
        }

    if not str(ai_config.get("model") or "").strip():
        raise HTTPException(status_code=400, detail="AI model is not configured")

    provider_result = await run_in_threadpool(_call_ai_provider, ai_config, bundle)
    analysis = provider_result.get("content", "")
    session_id = _create_ai_session(
        bundle,
        request.question or request.preset or "Initial analysis",
        analysis,
    )
    return {
        "enabled": True,
        "provider": ai_config.get("provider"),
        "model": ai_config.get("model"),
        "analysis": analysis,
        "bundle": bundle,
        "usage": provider_result.get("usage") or {},
        "dry_run": False,
        "session_id": session_id,
    }


@ai_router.post("/diagnose-stack")
async def diagnose_stack(
    request: AiStackDiagnosticRequest,
    api_state=Depends(get_api_state),
    logger=Depends(get_logger),
    history_manager=Depends(get_metrics_history_manager),
    metrics_collector=Depends(get_metrics_collector),
    current_user: str = Depends(get_optional_current_user),
):
    ai_config = _ai_config()
    bundle = await run_in_threadpool(
        _build_stack_diagnostic_bundle,
        request,
        ai_config,
        api_state,
        logger,
        current_user,
        history_manager,
        metrics_collector,
    )
    if request.dry_run or not ai_config.get("enabled"):
        return {
            "enabled": bool(ai_config.get("enabled")),
            "provider": ai_config.get("provider"),
            "model": ai_config.get("model"),
            "analysis": "",
            "bundle": bundle,
            "usage": {},
            "dry_run": True,
            "session_id": "",
        }

    if not str(ai_config.get("model") or "").strip():
        raise HTTPException(status_code=400, detail="AI model is not configured")

    provider_result = await run_in_threadpool(_call_ai_provider, ai_config, bundle)
    analysis = provider_result.get("content", "")
    analysis = _finalize_stack_analysis(bundle, analysis)
    session_id = _create_ai_session(
        bundle,
        request.question or request.preset or "Initial analysis",
        analysis,
    )
    return {
        "enabled": True,
        "provider": ai_config.get("provider"),
        "model": ai_config.get("model"),
        "analysis": analysis,
        "bundle": bundle,
        "usage": provider_result.get("usage") or {},
        "dry_run": False,
        "session_id": session_id,
    }


@ai_router.post("/follow-up")
async def follow_up(
    request: AiFollowUpRequest,
    current_user: str = Depends(get_optional_current_user),
):
    question = str(request.question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question is required")
    session = _get_ai_session(str(request.session_id or "").strip())
    if not session:
        raise HTTPException(
            status_code=404,
            detail="Diagnostic session expired or was not found. Run a new analysis.",
        )
    ai_config = _ai_config()
    if not ai_config.get("enabled"):
        raise HTTPException(status_code=400, detail="AI provider calls are disabled")
    if not str(ai_config.get("model") or "").strip():
        raise HTTPException(status_code=400, detail="AI model is not configured")
    follow_up_bundle = {
        "scope": "diagnostic_follow_up",
        "question": question,
        "original_diagnostic_bundle": session["bundle"],
        "prior_turns": session["turns"][-6:],
        "instruction": (
            "Answer the follow-up from the existing evidence. State clearly when the "
            "question needs a fresh window or evidence that is not in the bundle."
        ),
    }
    provider_result = await run_in_threadpool(
        _call_ai_provider,
        ai_config,
        follow_up_bundle,
    )
    analysis = provider_result.get("content", "")
    _append_ai_session_turn(request.session_id, question, analysis)
    return {
        "provider": ai_config.get("provider"),
        "model": ai_config.get("model"),
        "analysis": analysis,
        "usage": provider_result.get("usage") or {},
        "session_id": request.session_id,
    }
