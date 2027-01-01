from utils.config_loader import CONFIG_MANAGER
import asyncio, os, re, sys, tempfile, threading, time, logging, json
from logging.handlers import BaseRotatingHandler
from colorlog import ColoredFormatter

_ANSI_CSI_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

SENSITIVE_LOG_REDACTIONS = [
    (
        re.compile(
            r"(\bAIOSTREAMS_AUTH(?:_PERMISSIONS)?\s*[:=]\s*)"
            r"(?!\[REDACTED\])[^\r\n]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\bWebDAV\s+credentials\s*:\s*[^/\r\n]*?/\s*)" r"(?!\[REDACTED\])\S+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\b(?:CLOUDFLARED_TUNNEL_TOKEN|CF_TUNNEL_TOKEN|TUNNEL_TOKEN)"
            r"\s*[:=]\s*)(?!\[REDACTED\])[^,\]\s}]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\b(?:cookie|set-cookie|authorization|proxy-authorization|"
            r"x-(?:api-key|auth-token|plex-token))\s*:\s*)"
            r"(?!\[REDACTED\])[^\r\n]*",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\b(?:authorization|proxy-authorization)\s*[=:]\s*"
            r"(?:Bearer|Basic)\s+)(?!\[REDACTED\])\S+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?<![\w-])['\"](?:cookie|set-cookie)['\"]\s*:\s*"
            r"['\"])(?!\[REDACTED\])[^'\"\r\n}]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"([?&](?:api[_-]?key|apikey|auth[_-]?token|access[_-]?token|"
            r"refresh[_-]?token|id[_-]?token|x-plex-token|auth[_-]?password|password|passwd|"
            r"secret[_-]?key|secret|client[_-]?secret|token|code)=)"
            r"(?!\[REDACTED\])[^&#\s]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?<![\w-])['\"]?(?:api[ _-]?key|apikey|auth[ _-]?password|password|passwd|"
            r"secret[ _-]?key|secret|client[ _-]?secret|auth[ _-]?token|access[ _-]?token|"
            r"refresh[ _-]?token|sentry[ _-]?key|token)['\"]?\s*[:=]\s*"
            r"['\"]?)(?!\[REDACTED\])[^,'\"\]\s}]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\bMyPlex:\s+username\s+is\s+)(?!\[REDACTED\])[^,\r\n]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\bSigned-in\s+Token\s*\()(?!\[REDACTED\])" r"[^)\s][^)\r\n]*(\))",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\2",
    ),
    (
        re.compile(
            r"((?:--serverUuid=|[?&]machineIdentifier=))"
            r"(?!\[REDACTED\])[A-Fa-f0-9-]{16,}",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?:/devices/|/api/servers/))(?!\[REDACTED\])[A-Fa-f0-9]{32,}",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\bMyPlex:\s+Got response for\s+)" r"(?!\[REDACTED\])[A-Fa-f0-9]{32,}",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?<![\w.+-])[\w.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+"
            r"(?:\.[A-Za-z0-9-]+)+"
        ),
        "[REDACTED]",
    ),
]


def redact_sensitive_log_data(value):
    # Native terminal styles can split a sensitive field name from its '=' or
    # ':' delimiter. Normalize them before matching, including retained logs.
    text = _ANSI_CSI_PATTERN.sub("", str(value or ""))
    for pattern, replacement in SENSITIVE_LOG_REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


class SensitiveDataFilter(logging.Filter):
    """Redact a fully rendered record before any handler persists or broadcasts it."""

    def filter(self, record):
        try:
            message = record.getMessage()
            redacted = redact_sensitive_log_data(message)
            if redacted != message:
                record.msg = redacted
                record.args = ()
        except Exception:
            # Logging must remain available even if a third-party record has
            # unusual formatting arguments.
            pass
        return True


def _ensure_sensitive_filter(handler):
    if not any(isinstance(item, SensitiveDataFilter) for item in handler.filters):
        handler.addFilter(SensitiveDataFilter())


_INFINIDYSK_LOG_IDENTITIES = frozenset({"infinidysk", "nzbdav"})
_INFINIDYSK_TRACING_HEADER = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:Z|[+-]\d{2}:\d{2})\s+(TRACE|DEBUG|INFO|WARN|ERROR)(?=\s|$)"
)

_NATIVE_LOG_LEVELS = {
    "TRACE": "DEBUG",
    "TRC": "DEBUG",
    "VERBOSE": "DEBUG",
    "VRB": "DEBUG",
    "DBG": "DEBUG",
    "DEBUG": "DEBUG",
    "INF": "INFO",
    "INFO": "INFO",
    "INFORMATION": "INFO",
    "NOTICE": "NOTICE",
    "WARN": "WARNING",
    "WRN": "WARNING",
    "WARNING": "WARNING",
    "ERR": "ERROR",
    "ERROR": "ERROR",
    "FATAL": "CRITICAL",
    "FTL": "CRITICAL",
    "CRT": "CRITICAL",
    "CRITICAL": "CRITICAL",
    "PANIC": "CRITICAL",
    "LOG": "INFO",
}
_LOG_LEVEL_NAMES = (
    "TRACE|VERBOSE|DEBUG|INFORMATION|INFO|NOTICE|WARNING|WARN|ERROR|ERR|"
    "FATAL|CRITICAL|PANIC|TRC|VRB|DBG|INF|WRN|FTL|CRT|LOG"
)
_LOG_TIMEZONE = rf"(?!(?:{_LOG_LEVEL_NAMES})\b)[A-Z]{{2,6}}"
_LOG_TIMESTAMP = (
    r"(?:"
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
    rf"(?:Z|[+-]\d{{2}}:?\d{{2}}|\s+{_LOG_TIMEZONE})?"
    r"|\d{4}/\d{2}/\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
    rf"(?:Z|[+-]\d{{2}}:?\d{{2}}|\s+{_LOG_TIMEZONE})?"
    r"|\d{2}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
    r")"
)
_LOG_TIMESTAMP_PREFIX = rf"(?:{_LOG_TIMESTAMP}\s*(?:-\s*)?)?"
_LOGFMT_LEVEL = re.compile(
    rf"^\s*{_LOG_TIMESTAMP_PREFIX}"
    rf"(?:[A-Za-z0-9_.-]+=(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s\"']+)\s+)*"
    rf"(?:level|severity)\s*[:=]\s*[\"']?({_LOG_LEVEL_NAMES})\b",
    re.IGNORECASE,
)
_SHORT_LOG_LEVEL_TAG = re.compile(
    rf"^\s*{_LOG_TIMESTAMP_PREFIX}\[\s*({_LOG_LEVEL_NAMES})\s*\]" r"\s*(?=[:|]|$|\s)",
    re.IGNORECASE,
)
_BARE_LOG_LEVEL_PREFIX = re.compile(
    rf"^\s*{_LOG_TIMESTAMP_PREFIX}({_LOG_LEVEL_NAMES})\b(?=\s|[:|]|$)",
    re.IGNORECASE,
)
_LEGACY_LOG_TIMESTAMP = (
    r"(?:"
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
    r"|\d{4}/\d{2}/\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
    r"|\d{2}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
    r")"
)
_LEGACY_TIMESTAMPED_LOG_LEVEL = re.compile(
    rf"^\s*{_LEGACY_LOG_TIMESTAMP}\s*"
    rf"(?:Z|[+-]\d{{2}}:?\d{{2}}|{_LOG_TIMEZONE})?\s*(?:-\s*)?"
    rf"(?:(?!(?:{_LOG_LEVEL_NAMES})\b)[A-Z]{{2,6}}\s+)?"
    r"(?:\[\d+\]\s*)?"
    rf"(?P<level>{_LOG_LEVEL_NAMES})\b(?P<message>.*)$",
    re.IGNORECASE,
)
_LEGACY_TIME_ONLY_LOG_LEVEL = re.compile(
    rf"^\s*\[\d{{2}}:\d{{2}}:\d{{2}}\]\s*\|\s*"
    rf"(?P<level>{_LOG_LEVEL_NAMES})\b(?P<message>.*)$",
    re.IGNORECASE,
)
_LEGACY_BARE_LOG_LEVEL = re.compile(
    rf"^\s*(?:\[\s*(?P<bracketed>{_LOG_LEVEL_NAMES})\s*\]|"
    rf"(?P<bare>{_LOG_LEVEL_NAMES})\b)(?P<message>.*)$",
    re.IGNORECASE,
)
_DUMB_LOG_WRAPPER = re.compile(
    rf"^\s*(?:{_LOG_TIMESTAMP}\s*-\s*)?"
    rf"(?P<level>{_LOG_LEVEL_NAMES})\s+-\s*"
    r"(?:(?P<marker>(?:[^:\r\n]{1,160}\bsubprocess:\s*)|"
    r"(?:rclone mount name\s+\"[^\"\r\n]*\":\s*)))?"
    r"(?P<payload>.*)$",
    re.IGNORECASE,
)


def _normalize_native_log_level(value):
    if not isinstance(value, str):
        return None
    return _NATIVE_LOG_LEVELS.get(value.strip().upper())


def _match_legacy_log_level(line):
    """Return a severity and message only when a legacy prefix is explicit."""
    clean = _ANSI_CSI_PATTERN.sub("", str(line or ""))
    for pattern in (
        _LEGACY_TIMESTAMPED_LOG_LEVEL,
        _LEGACY_TIME_ONLY_LOG_LEVEL,
        _LEGACY_BARE_LOG_LEVEL,
    ):
        match = pattern.match(clean)
        if not match:
            continue
        groups = match.groupdict()
        level = groups.get("level") or groups.get("bracketed") or groups.get("bare")
        if level:
            return _normalize_native_log_level(level), groups.get("message", "")
    return None


def _native_level_from_prefix(line, *, allow_infinidysk=False):
    clean = _ANSI_CSI_PATTERN.sub("", str(line or ""))
    if not allow_infinidysk and _INFINIDYSK_TRACING_HEADER.match(clean):
        return None
    stripped = clean.lstrip()
    if stripped.startswith("{"):
        try:
            record = json.loads(stripped)
        except (TypeError, ValueError):
            record = None
        if isinstance(record, dict):
            for key in ("level", "Level", "severity", "Severity", "@l", "log.level"):
                level = _normalize_native_log_level(record.get(key))
                if level:
                    return level
            nested = record.get("log")
            if isinstance(nested, dict):
                level = _normalize_native_log_level(
                    nested.get("level") or nested.get("severity")
                )
                if level:
                    return level

    match = _LOGFMT_LEVEL.match(clean[:512])
    if match:
        level = _normalize_native_log_level(match.group(1))
        if level:
            return level

    for pattern in (
        _SHORT_LOG_LEVEL_TAG,
        _LEGACY_TIMESTAMPED_LOG_LEVEL,
        _LEGACY_TIME_ONLY_LOG_LEVEL,
        _LEGACY_BARE_LOG_LEVEL,
        _BARE_LOG_LEVEL_PREFIX,
    ):
        match = pattern.match(clean)
        if not match:
            continue
        groups = match.groupdict()
        value = groups.get("level") or groups.get("bracketed") or groups.get("bare")
        if value is None:
            value = match.group(1)
        level = _normalize_native_log_level(value)
        if level:
            return level
    return None


def _extract_native_log_level(line, *, allow_infinidysk=False):
    """Extract a level from a native record or a DUMB INFO-wrapped record."""
    clean = _ANSI_CSI_PATTERN.sub("", str(line or ""))
    wrapper = _DUMB_LOG_WRAPPER.match(clean)
    if wrapper:
        header_level = _normalize_native_log_level(wrapper.group("level"))
        if wrapper.group("marker"):
            return (
                _native_level_from_prefix(
                    wrapper.group("payload"), allow_infinidysk=allow_infinidysk
                )
                or header_level
            )
        return header_level
    return _native_level_from_prefix(clean, allow_infinidysk=allow_infinidysk)


class SubprocessLogger:
    def __init__(
        self,
        logger,
        key_type,
        file_logger=None,
        access_logger=None,
        log_to_main=True,
        service_key=None,
    ):
        self.logger = logger
        self.file_logger = file_logger
        self.access_logger = access_logger
        self.log_to_main = log_to_main
        self.stdout_thread = None
        self.stderr_thread = None
        self.stop_event = threading.Event()
        self.key_type = key_type
        self.service_key = service_key
        self.log_methods = {}
        if self.log_to_main:
            self.log_methods = {
                "DEBUG": logger.debug,
                "INFO": logger.info,
                "NOTICE": logger.debug,
                "WARNING": logger.warning,
                "ERROR": logger.error,
                "CRITICAL": logger.critical,
                "UNKNOWN": logger.info,
            }
        self.file_log_methods = None
        if self.file_logger:
            self.file_log_methods = {
                "DEBUG": self.file_logger.debug,
                "INFO": self.file_logger.info,
                "NOTICE": self.file_logger.debug,
                "WARNING": self.file_logger.warning,
                "ERROR": self.file_logger.error,
                "CRITICAL": self.file_logger.critical,
                "UNKNOWN": self.file_logger.info,
            }

    def _is_traefik_access_log(self, line):
        if self.key_type != "Traefik":
            return False
        if not line or not line.startswith("{"):
            return False
        if '"RequestMethod"' in line and '"RequestPath"' in line:
            return True
        if '"ClientAddr"' in line and '"RequestMethod"' in line:
            return True
        return False

    @staticmethod
    def parse_log_level_and_message(line, process_name, *, service_key=None):
        identity = (
            str(service_key if service_key is not None else process_name)
            .strip()
            .lower()
        )
        normalized_line = _ANSI_CSI_PATTERN.sub("", str(line or ""))
        if (
            identity not in _INFINIDYSK_LOG_IDENTITIES
            and _INFINIDYSK_TRACING_HEADER.match(normalized_line)
        ):
            # This timestamp/level prefix is a known InfiniDysk trace format.
            # Do not let the generic legacy parser reinterpret it for an
            # unrelated or renamed service.
            return "UNKNOWN", line
        if identity in {"silo", "silo server"}:
            try:
                record = json.loads(line)
            except (TypeError, ValueError):
                record = None
            if isinstance(record, dict):
                level = str(record.get("level") or "").upper()
                level = {"WARN": "WARNING", "FATAL": "CRITICAL"}.get(level, level)
                if level in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
                    return level, line
        if identity in _INFINIDYSK_LOG_IDENTITIES:
            match = _INFINIDYSK_TRACING_HEADER.match(_ANSI_CSI_PATTERN.sub("", line))
            if match:
                level = match.group(1)
                # Keep the native event time, target and payload intact. The
                # shared redactor neutralizes terminal styles before emission
                # and on retained-log reads; only the outer severity changes.
                return {"WARN": "WARNING", "TRACE": "DEBUG"}.get(level, level), line

        native_level = _extract_native_log_level(
            line,
            allow_infinidysk=identity in _INFINIDYSK_LOG_IDENTITIES,
        )
        wrapper = _DUMB_LOG_WRAPPER.match(_ANSI_CSI_PATTERN.sub("", str(line or "")))
        legacy_service = "Zurg" in process_name or process_name in {
            "PostgreSQL",
            "Zilean",
            "rclone",
        }
        if native_level and (wrapper or not legacy_service):
            return native_level, line

        log_level = None
        message = line

        # Accept native severity only at a record boundary, never from payload
        # text such as "last ERROR count". Preserve the original line for redaction.
        header = re.match(
            r"^\s*(?:\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:\d\d)?\]?\s*(?:[-|]\s*)?)?"
            r"(?:level=|\[)(TRACE|DEBUG|INFO|NOTICE|WARN(?:ING)?|ERROR|FATAL|CRITICAL)(?:\]|\s|$)",
            _ANSI_CSI_PATTERN.sub("", line),
            re.IGNORECASE,
        )
        if header and identity not in _INFINIDYSK_LOG_IDENTITIES:
            level = header.group(1).upper()
            return {"TRACE": "DEBUG", "WARN": "WARNING", "FATAL": "CRITICAL"}.get(
                level, level
            ), line

        if "Zurg" in process_name:
            match = _match_legacy_log_level(line)
            if match:
                log_level, message = match
                message = message.strip()
                message_parts = message.split()
                if len(message_parts) > 1:
                    first_word = message_parts[1].strip()
                    rest_of_message = " ".join(message_parts[2:]).strip()
                    if rest_of_message:
                        message = f"| {first_word} | {rest_of_message}"
                    else:
                        message = f"| {first_word} |"
                elif message_parts:
                    message = f"| {message_parts[0]} |"
                else:
                    message = line
            elif native_level:
                return native_level, line
            else:
                log_level = "UNKNOWN"

        elif process_name == "PostgreSQL":
            match = _match_legacy_log_level(line)
            if match:
                log_level, message = match
                message = message.strip()
                if message.startswith(":"):
                    message = message.lstrip(":").strip()
            elif native_level:
                return native_level, line

        elif process_name == "Zilean":
            match = _match_legacy_log_level(line)
            if match:
                log_level, message = match
                message = message.strip()
                time_prefix_pattern = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] \| ")
                message = time_prefix_pattern.sub("", message)
                relevant_part_pattern = re.compile(r"\| (Zilean\..*)")
                match = relevant_part_pattern.search(message)
                if match:
                    message = match.group(1).strip()
            elif native_level:
                return native_level, line

        elif process_name == "CLI Debrid":
            date_time_prefix_pattern = re.compile(
                r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - "
            )
            message = date_time_prefix_pattern.sub("", line).strip()
            log_level = "INFO"

        else:
            match = _match_legacy_log_level(line)
            if match:
                log_level, message = match
                message = message.strip()
                if process_name == "rclone" and message.startswith(": "):
                    message = message[2:]
                    if message.startswith(":"):
                        message = message.lstrip(":").strip()
            elif native_level:
                return native_level, line
            else:
                log_level = "UNKNOWN"

            date_time_prefix_pattern = re.compile(
                r"^\d{2}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} "
            )
            message = date_time_prefix_pattern.sub("", message).strip()

        if log_level is None:
            log_level = "UNKNOWN"
        if log_level == "WARN":
            log_level = "WARNING"
        if log_level == "LOG":
            log_level = "INFO"
        elif log_level == "FATAL":
            log_level = "CRITICAL"

        return log_level, message

    def monitor_stderr(self, process, mount_name, process_name):
        for line in process.stderr:
            if isinstance(line, bytes):
                line = line.decode().strip()
            else:
                line = line.strip()
            if line:
                if self.access_logger and self._is_traefik_access_log(line):
                    self.access_logger.info(line)
                    continue
                log_level, message = SubprocessLogger.parse_log_level_and_message(
                    line, process_name, service_key=self.service_key
                )
                if process_name == "rclone":
                    formatted = f'rclone mount name "{mount_name}": {redact_sensitive_log_data(message)}'
                else:
                    formatted = f"{process_name} subprocess: {redact_sensitive_log_data(message)}"
                if self.log_to_main:
                    log_func = self.log_methods.get(log_level, self.logger.info)
                    log_func(formatted)
                if self.file_log_methods:
                    file_log_func = self.file_log_methods.get(
                        log_level, self.file_logger.info
                    )
                    file_log_func(formatted)

    def start_monitoring_stderr(self, process, mount_name, process_name):
        self.stderr_thread = threading.Thread(
            target=self.monitor_stderr, args=(process, mount_name, process_name)
        )
        self.stderr_thread.daemon = True
        self.stderr_thread.start()

    async def broadcast_log(self, message):
        if self.manager:
            await self.manager.broadcast(message)

    def log_subprocess_output(self, pipe):
        try:
            for line in iter(pipe.readline, ""):
                if isinstance(line, bytes):
                    line = line.decode().strip()
                else:
                    line = line.strip()
                if line:
                    if self.access_logger and self._is_traefik_access_log(line):
                        self.access_logger.info(line)
                        continue
                    log_level, message = SubprocessLogger.parse_log_level_and_message(
                        line, self.key_type, service_key=self.service_key
                    )
                    formatted = f"{self.key_type} subprocess: {redact_sensitive_log_data(message)}"
                    if self.log_to_main:
                        log_func = self.log_methods.get(log_level, self.logger.info)
                        log_func(formatted)
                    if self.file_log_methods:
                        file_log_func = self.file_log_methods.get(
                            log_level, self.file_logger.info
                        )
                        file_log_func(formatted)
        except ValueError as e:
            error_message = f"Error reading subprocess output for {self.key_type}: {e}"
            if self.log_to_main:
                self.logger.error(error_message)
            elif self.file_logger:
                self.file_logger.error(error_message)

    def start_logging_stdout(self, process):
        self.stdout_thread = threading.Thread(
            target=self.log_subprocess_output, args=(process.stdout,)
        )
        self.stdout_thread.daemon = True
        self.stdout_thread.start()

    def stop_logging_stdout(self, timeout=None):
        if self.stdout_thread:
            self.stop_event.set()
            if (
                self.stdout_thread.is_alive()
                and self.stdout_thread is not threading.current_thread()
            ):
                self.stdout_thread.join(timeout=timeout)

    def stop_monitoring_stderr(self, timeout=None):
        if self.stderr_thread:
            self.stop_event.set()
            if (
                self.stderr_thread.is_alive()
                and self.stderr_thread is not threading.current_thread()
            ):
                self.stderr_thread.join(timeout=timeout)


class ConfigurationError(Exception):
    def __init__(self, error_message):
        self.error_message = error_message
        super().__init__(self.error_message)


def format_time(interval):
    interval_hours = int(interval)
    interval_minutes = int((interval - interval_hours) * 60)

    if interval_hours == 1 and interval_minutes == 0:
        return "1 hour"
    elif interval_hours == 1 and interval_minutes != 0:
        return f"1 hour {interval_minutes} minutes"
    elif interval_hours != 1 and interval_minutes == 0:
        return f"{interval_hours} hours"
    else:
        return f"{interval_hours} hours {interval_minutes} minutes"


def get_start_time():
    start_time = time.time()
    return start_time


def time_to_complete(start_time):
    end_time = time.time()
    elapsed_time = end_time - start_time

    hours = int(elapsed_time // 3600)
    minutes = int((elapsed_time % 3600) // 60)
    seconds = int(elapsed_time % 60)

    time_string = ""
    if hours > 0:
        time_string += f"{hours} hour(s) "
    if minutes > 0:
        time_string += f"{minutes} minute(s) "
    if seconds > 0:
        time_string += f"{seconds} second(s)"
    return time_string


class CustomRotatingFileHandler(BaseRotatingHandler):
    def __init__(
        self,
        filename,
        when="midnight",
        interval=1,
        backupCount=0,
        maxBytes=0,
        encoding=None,
        delay=False,
        utc=False,
        atTime=None,
    ):
        self.lock = threading.Lock()
        self.when = when
        self.backupCount = backupCount
        self.maxBytes = maxBytes
        self.utc = utc
        self.atTime = atTime
        self.interval = self.computeInterval(when, interval)
        self.rolloverAt = self.computeRollover(time.time())
        self.logger = logging.getLogger("CustomRotatingFileHandler")
        self.logger.setLevel(logging.DEBUG)
        formatter = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s", datefmt="%b %e, %Y %H:%M:%S"
        )
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        if not self.logger.hasHandlers():
            self.logger.addHandler(stream_handler)
        super().__init__(filename, "a", encoding, delay)

    def emit(self, record):
        with self.lock:
            super().emit(record)

    def _open(self):
        with self.lock:
            stream = super()._open()
            try:
                os.chmod(self.baseFilename, 0o666)
            except Exception as e:
                self.logger.debug(
                    f"Failed to set permissions on {self.baseFilename}: {e}"
                )
            return stream

    def computeInterval(self, when, interval):
        if when == "S":
            return interval
        elif when == "M":
            return interval * 60
        elif when == "H":
            return interval * 60 * 60
        elif when == "D" or when == "midnight":
            return interval * 60 * 60 * 24
        elif when.startswith("W"):
            day = int(when[1])
            current_day = time.localtime().tm_wday
            days_to_wait = (day - current_day) % 7
            return interval * 60 * 60 * 24 * 7 + days_to_wait * 60 * 60 * 24
        else:
            raise ValueError("Invalid rollover interval specified: %s" % when)

    def computeRollover(self, currentTime):
        if self.when == "midnight":
            t = time.localtime(currentTime)
            current_hour = t.tm_hour
            current_minute = t.tm_min
            current_second = t.tm_sec
            seconds_until_midnight = (
                ((24 - current_hour - 1) * 3600)
                + ((60 - current_minute - 1) * 60)
                + (60 - current_second)
            )
            rollover_time = currentTime + seconds_until_midnight + 1
        else:
            rollover_time = currentTime + self.interval
        return rollover_time

    def shouldRollover(self, record):
        with self.lock:
            if self.maxBytes > 0:
                try:
                    current_size = os.path.getsize(self.baseFilename)
                    if current_size + len(self.format(record)) >= self.maxBytes:
                        return True
                except FileNotFoundError:
                    return False
            t = int(time.time())
            if t >= self.rolloverAt:
                return True
            return False

    def doRollover(self):
        with self.lock:
            self.logger.debug("Performing rollover")
            if self.stream:
                self.stream.close()
            current_time = int(time.time())
            base_filename_with_path, ext = os.path.splitext(self.baseFilename)
            base_filename = os.path.basename(base_filename_with_path)
            dir_name = os.path.dirname(base_filename_with_path)
            original_base_filename = self.baseFilename

            match = re.search(r"(\d{4}-\d{2}-\d{2})", base_filename)
            if match:
                base_date = match.group(1)
            else:
                base_date = None

            current_date = time.strftime("%Y-%m-%d", time.localtime(current_time))
            if base_date:
                base_filename_without_date = base_filename.replace(f"-{base_date}", "")
            else:
                base_filename_without_date = base_filename
            rollover_date = base_date or current_date

            for i in range(self.backupCount - 1, 0, -1):
                sfn = os.path.join(
                    dir_name,
                    (f"{base_filename_without_date}-{rollover_date}_{i}.log"),
                )
                dfn = os.path.join(
                    dir_name,
                    (f"{base_filename_without_date}-{rollover_date}_{i + 1}.log"),
                )
                if os.path.exists(sfn):
                    self.logger.debug(f"Renaming {sfn} to {dfn}")
                    if os.path.exists(dfn):
                        os.remove(dfn)
                    os.rename(sfn, dfn)

            dfn = os.path.join(
                dir_name,
                (f"{base_filename_without_date}-{rollover_date}_1.log"),
            )
            self.logger.debug(f"Renaming {self.baseFilename} to {dfn}")
            if os.path.exists(dfn):
                os.remove(dfn)
            os.rename(self.baseFilename, dfn)

            if self.backupCount > 0:
                files_to_delete = self.getFilesToDelete(base_filename_without_date)
                for s in files_to_delete:
                    self.logger.debug(f"Deleting old log file {s}")
                    os.remove(s)

            if base_date:
                new_log_filename = os.path.join(
                    dir_name, f"{base_filename_without_date}-{current_date}.log"
                )
                self.baseFilename = new_log_filename
            else:
                self.baseFilename = original_base_filename
            if not self.delay:
                self.stream = self._open()

            os.chmod(self.baseFilename, 0o666)
            self.rolloverAt = self.computeRollover(current_time)

    def getFilesToDelete(self, base_filename):
        dir_name = os.path.dirname(self.baseFilename)
        file_names = os.listdir(dir_name)
        result = []
        base_filename_without_date = re.sub(
            r"-\d{4}-\d{2}-\d{2}", "", os.path.basename(base_filename)
        )
        base_filename_pattern = (
            re.escape(base_filename_without_date) + r"-\d{4}-\d{2}-\d{2}(_\d+)?\.log$"
        )
        self.logger.debug(f"Base filename pattern: {base_filename_pattern}")
        pattern = re.compile(base_filename_pattern)
        for file_name in file_names:
            self.logger.debug(f"Checking file: {file_name}")
            if pattern.match(file_name):
                self.logger.debug(f"Matched file: {file_name}")
                result.append(os.path.join(dir_name, file_name))
        result.sort(key=lambda x: (self.extract_date(x), self.extract_index(x)))
        self.logger.debug(f"Files considered for deletion: {result}")
        if len(result) <= self.backupCount:
            return []
        else:
            files_to_delete = result[: len(result) - self.backupCount]
            self.logger.debug(f"Files to delete: {files_to_delete}")
            return files_to_delete

    @staticmethod
    def extract_date(file_path):
        file_name = os.path.basename(file_path)
        match = re.search(r"(\d{4}-\d{2}-\d{2})", file_name)
        if match:
            return match.group(1)
        return "9999-99-99"

    @staticmethod
    def extract_index(file_path):
        file_name = os.path.basename(file_path)
        match = re.search(r"_(\d+)\.log$", file_name)
        if match:
            return int(match.group(1))
        return 0


def parse_size(size_str):
    size_str = size_str.strip().upper()
    if size_str.endswith("K"):
        return int(size_str[:-1]) * 1024
    elif size_str.endswith("M"):
        return int(size_str[:-1]) * 1024 * 1024
    elif size_str.endswith("G"):
        return int(size_str[:-1]) * 1024 * 1024 * 1024
    else:
        return int(size_str)


class WebSocketHandler(logging.Handler):
    def __init__(self, manager):
        super().__init__()
        self.manager = manager

    def emit(self, record):
        log_message = self.format(record)
        self.manager.schedule_broadcast(log_message)


def get_logger(log_name=None, log_dir=None, websocket_manager=None):
    log_name = log_name or CONFIG_MANAGER.get("dumb").get("log_name", "DUMB")
    log_dir = log_dir or CONFIG_MANAGER.get("dumb").get("log_dir", "/log")

    try:
        if not os.path.exists(log_dir):
            os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = os.path.join(tempfile.gettempdir(), "dumb-log")
        os.makedirs(log_dir, exist_ok=True)

    current_date = time.strftime("%Y-%m-%d")
    log_filename = f"{log_name}-{current_date}.log"
    logger = logging.getLogger(log_name)
    logger.debug(f"Existing handlers: {[type(h).__name__ for h in logger.handlers]}")
    backupCount_env = CONFIG_MANAGER.get("dumb").get("log_count", 2)
    try:
        backupCount = int(backupCount_env)
    except (ValueError, TypeError):
        backupCount = 2
    log_level_env = CONFIG_MANAGER.get("dumb").get("log_level", "INFO")
    if log_level_env:
        log_level = log_level_env.upper()
    else:
        log_level = "INFO"
    numeric_level = getattr(logging, log_level, logging.INFO)
    logger.setLevel(numeric_level)
    max_log_size_env = CONFIG_MANAGER.get("dumb").get("log_size", "10M")
    try:
        max_log_size = (
            parse_size(max_log_size_env) if max_log_size_env else 10 * 1024 * 1024
        )
    except (ValueError, TypeError):
        max_log_size = 10 * 1024 * 1024

    log_path = os.path.join(log_dir, log_filename)
    handler = CustomRotatingFileHandler(
        log_path,
        when="midnight",
        interval=1,
        backupCount=backupCount,
        maxBytes=max_log_size,
    )
    try:
        os.chmod(log_path, 0o666)
    except OSError:
        pass

    file_formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - %(message)s", datefmt="%b %e, %Y %H:%M:%S"
    )
    handler.setFormatter(file_formatter)
    _ensure_sensitive_filter(handler)

    enable_color_log = CONFIG_MANAGER.get("dumb").get("color_log", False)
    if enable_color_log:
        color_formatter = ColoredFormatter(
            "%(log_color)s%(asctime)s - %(levelname)s - %(message)s",
            datefmt="%b %e, %Y %H:%M:%S",
            reset=True,
            log_colors={
                "DEBUG": "cyan",
                "INFO": "green",
                "WARNING": "yellow",
                "ERROR": "red",
                "CRITICAL": "bold_red",
            },
            secondary_log_colors={
                "message": {
                    "DEBUG": "cyan",
                    "INFO": "green",
                    "WARNING": "yellow",
                    "ERROR": "red",
                    "CRITICAL": "red",
                },
                "levelname": {
                    "DEBUG": "blue",
                    "INFO": "green",
                    "WARNING": "yellow",
                    "ERROR": "red",
                    "CRITICAL": "red",
                },
            },
            style="%",
        )
        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setFormatter(color_formatter)
    else:
        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setFormatter(file_formatter)
    _ensure_sensitive_filter(stdout_handler)

    existing_handler_types = {type(h) for h in logger.handlers}
    if CustomRotatingFileHandler not in existing_handler_types:
        logger.addHandler(handler)
    if logging.StreamHandler not in existing_handler_types:
        logger.addHandler(stdout_handler)
    if websocket_manager and not any(
        isinstance(h, WebSocketHandler) for h in logger.handlers
    ):
        ws_handler = WebSocketHandler(websocket_manager)
        ws_handler.setFormatter(file_formatter)
        _ensure_sensitive_filter(ws_handler)
        logger.addHandler(ws_handler)
    for existing_handler in logger.handlers:
        _ensure_sensitive_filter(existing_handler)
    # logger.debug(f"New handlers: {[type(h).__name__ for h in logger.handlers]}")
    return logger


def get_subprocess_file_logger(log_file, log_level=None, log_name=None):
    log_level = (
        log_level or CONFIG_MANAGER.get("dumb").get("log_level", "INFO")
    ).upper()
    numeric_level = getattr(logging, log_level, logging.INFO)
    backupCount_env = CONFIG_MANAGER.get("dumb").get("log_count", 2)
    try:
        backupCount = int(backupCount_env)
    except (ValueError, TypeError):
        backupCount = 2
    max_log_size_env = CONFIG_MANAGER.get("dumb").get("log_size", "10M")
    try:
        max_log_size = (
            parse_size(max_log_size_env) if max_log_size_env else 10 * 1024 * 1024
        )
    except (ValueError, TypeError):
        max_log_size = 10 * 1024 * 1024

    log_file = os.path.abspath(log_file)
    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    log_name = log_name or f"subprocess:{os.path.basename(log_file)}"
    logger = logging.getLogger(log_name)
    logger.setLevel(numeric_level)
    logger.propagate = False

    file_formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - %(message)s", datefmt="%b %e, %Y %H:%M:%S"
    )
    handler = CustomRotatingFileHandler(
        log_file,
        when="midnight",
        interval=1,
        backupCount=backupCount,
        maxBytes=max_log_size,
    )
    handler.setFormatter(file_formatter)
    _ensure_sensitive_filter(handler)

    if not any(
        isinstance(h, CustomRotatingFileHandler)
        and getattr(h, "baseFilename", None) == log_file
        for h in logger.handlers
    ):
        logger.addHandler(handler)

    os.chmod(log_file, 0o666)
    return logger


def get_subprocess_access_logger(log_file, log_name=None):
    backupCount_env = CONFIG_MANAGER.get("dumb").get("log_count", 2)
    try:
        backupCount = int(backupCount_env)
    except (ValueError, TypeError):
        backupCount = 2
    max_log_size_env = CONFIG_MANAGER.get("dumb").get("log_size", "10M")
    try:
        max_log_size = (
            parse_size(max_log_size_env) if max_log_size_env else 10 * 1024 * 1024
        )
    except (ValueError, TypeError):
        max_log_size = 10 * 1024 * 1024

    log_file = os.path.abspath(log_file)
    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    log_name = log_name or f"subprocess:access:{os.path.basename(log_file)}"
    logger = logging.getLogger(log_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    handler = CustomRotatingFileHandler(
        log_file,
        when="midnight",
        interval=1,
        backupCount=backupCount,
        maxBytes=max_log_size,
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    _ensure_sensitive_filter(handler)

    if not any(
        isinstance(h, CustomRotatingFileHandler)
        and getattr(h, "baseFilename", None) == log_file
        for h in logger.handlers
    ):
        logger.addHandler(handler)

    os.chmod(log_file, 0o666)
    return logger
