"""Bounded post-start native API setup for explicitly managed instances."""

import copy
import threading

from utils.integration_result import BoundedIntegrationRetry

_LOCK = threading.Lock()
_TRIGGERS = frozenset(
    {
        "cleanuparr",
        "sonarr",
        "radarr",
        "lidarr",
        "readarr",
        "chaptarr",
        "whisparr",
        "sabnzbd",
    }
)


class CleanuparrStartup:
    def __init__(self, handler, manager):
        self.handler, self.manager = handler, manager
        self.retry = BoundedIntegrationRetry()
        self.lock = threading.Lock()
        self.last_results = []

    def shutdown(self):
        return bool(getattr(self.handler, "shutting_down", False))

    def run(self):
        if self.shutdown() or not self.lock.acquire(blocking=False):
            return False, None
        try:
            configuration = copy.deepcopy(self.manager.config)
            instances = (configuration.get("cleanuparr") or {}).get("instances") or {}
            running = {}
            for name, instance in instances.items():
                if (
                    not isinstance(instance, dict)
                    or instance.get("enabled") is not True
                    or instance.get("auto_setup", True) is not True
                ):
                    continue
                process = self.handler.process_names.get(
                    self.handler._prefixed_name(
                        instance.get("process_name") or "Cleanuparr"
                    )
                )
                if process is not None and process.poll() is None:
                    running[name] = instance
            if not running:
                return False, None
            configuration["cleanuparr"] = {
                **configuration["cleanuparr"],
                "instances": running,
            }
            from utils.cleanuparr_settings import patch_cleanuparr_config

            self.last_results = []
            success, error = patch_cleanuparr_config(
                self.last_results, configuration=configuration
            )
            if success:
                self.retry.reset()
            elif any(result.retryable for result in self.last_results):
                self.retry.schedule(self.run, self.shutdown)
            return success, error
        finally:
            self.lock.release()


def schedule_cleanuparr_setup(handler, service_key, manager):
    if service_key not in _TRIGGERS:
        return False
    section = manager.get("cleanuparr")
    if not isinstance(section, dict):
        return False
    instances = section.get("instances") or {}
    if not isinstance(instances, dict):
        return False
    if not any(
        isinstance(value, dict)
        and value.get("enabled") is True
        and value.get("auto_setup", True) is True
        for value in instances.values()
    ):
        return False
    with _LOCK:
        coordinator = getattr(handler, "_cleanuparr_startup", None)
        if coordinator is None:
            coordinator = CleanuparrStartup(handler, manager)
            handler._cleanuparr_startup = coordinator
        coordinator.retry.reset()
        return coordinator.retry.schedule(
            coordinator.run, coordinator.shutdown, delay_s=1
        )
