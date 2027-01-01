"""Closed, checksummed installation archives; no configuration import or extraction API.

Only regular files, directories and literal symbolic links are represented.
Hardlinks are flattened. Members are verified before any destination is changed.
"""

from contextlib import closing, contextmanager
import hashlib
import io
import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath
import sqlite3
import stat
import tarfile
import tempfile
import time

from utils.installation_backup_codec import (
    InstallationCodecError,
    compression_kind,
    decoded_input,
    encoded_output,
)

from utils.backup_storage import _directory, mount_records, require_local_path
from utils.security_storage_marker import has_security_marker
from utils.runtime_origins import RUNTIME_PATHS
from utils.infinidysk_v2_archive import _BoundedTarInfo, ArchiveError as _TarSafetyError
from utils.infinidysk_v2_inventory import (
    _open_directory,
    _close_directory,
    _content_hash,
    _file_identity,
)

from utils.installation_backup_limits import (
    MAX_INSTALLATION_DEPTH,
    MAX_INSTALLATION_ROOTS,
    MAX_INSTALLATION_METADATA_BYTES,
    MAX_INSTALLATION_RECORD_BYTES,
    SQLITE_PAGE_BYTES,
    SQLITE_CACHE_KIB,
    paired_workspace_bytes,
    safe_ledger_budget,
)

FORMAT = "dumb-installation-backup"
SCHEMA = 1
IMAGE_PROGRAMS = frozenset(RUNTIME_PATHS[key] for key in ("cli_debrid", "zilean"))
ZILEAN_DATA = "/data/zilean"
MAX_METADATA = MAX_INSTALLATION_METADATA_BYTES
MAX_RECORD = MAX_INSTALLATION_RECORD_BYTES
FOOTER = "installation-manifest.jsonl"

# Literal files commonly generated beside managed library links. Video/audio
# payload files still require a separate media backup; no links are followed.
LIBRARY_SIDECAR_SUFFIXES = frozenset(
    {
        ".strm",
        ".srt",
        ".ass",
        ".ssa",
        ".vtt",
        ".sub",
        ".idx",
        ".sup",
        ".smi",
        ".sami",
        ".ttml",
        ".dfxp",
        ".nfo",
        ".xml",
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".gif",
        ".bif",
    }
)


def _unsupported_library_file(path):
    value = json.dumps(str(path), ensure_ascii=True)
    if len(value) > 900:
        value = value[:900] + "... [path truncated]"
    return (
        "A managed library link directory contains an unsupported regular file "
        + value
        + "; recognized STRM, subtitle, metadata and artwork sidecars are included. "
        "Media payloads need a separate media backup; no entries were omitted."
    )


class InstallationArchiveError(RuntimeError):
    """The complete archive cannot be proved safe."""


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()


def identity(value):
    return [value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode)]


def safe_member(name):
    if not isinstance(name, str) or not name or "\x00" in name or "\\" in name:
        raise InstallationArchiveError("Invalid archive member path.")
    path = PurePosixPath(name)
    if path.is_absolute() or any(x in {"", ".", ".."} for x in name.split("/")):
        raise InstallationArchiveError(
            "Archive traversal or noncanonical path refused."
        )
    if (
        len(name.encode("utf-8", "surrogatepass")) > 16384
        or len(path.parts) > MAX_INSTALLATION_DEPTH + 3
    ):
        raise InstallationArchiveError(
            "Archive member path exceeds its resource bound."
        )
    return name


@contextmanager
def manifest(scratch, *, max_bytes=None):
    require_local_path(scratch)
    try:
        available = safe_ledger_budget(shutil.disk_usage(scratch).free)
    except ValueError as error:
        raise InstallationArchiveError(str(error)) from None
    requested = available if max_bytes is None else max_bytes
    if type(requested) is not int or requested <= 0:
        raise InstallationArchiveError("The installation ledger budget is invalid.")
    budget = min(requested, available)
    pages = budget // SQLITE_PAGE_BYTES
    if pages < 2:
        raise InstallationArchiveError("Insufficient local verification ledger space.")
    try:
        with tempfile.TemporaryDirectory(
            prefix=".installation-manifest-", dir=scratch
        ) as temporary:
            with closing(
                sqlite3.connect(Path(temporary) / "entries.sqlite")
            ) as database:
                database.execute(f"PRAGMA page_size={SQLITE_PAGE_BYTES}")
                database.execute("PRAGMA journal_mode=OFF")
                database.execute("PRAGMA temp_store=MEMORY")
                database.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_KIB}")
                accepted = database.execute(
                    f"PRAGMA max_page_count={pages}"
                ).fetchone()[0]
                budget = accepted * SQLITE_PAGE_BYTES
                database.execute(
                    "CREATE TABLE entries (name BLOB PRIMARY KEY, payload BLOB NOT NULL, source BLOB, stamp BLOB, matched INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID"
                )
                yield database
    except sqlite3.Error as error:
        raise InstallationArchiveError(
            f"The installation verification ledger could not be completed within {budget:,} bytes of safe local workspace assigned from available local space. No entries were omitted."
        ) from error


def ledger_quota(database):
    return (
        database.execute("PRAGMA max_page_count").fetchone()[0]
        * database.execute("PRAGMA page_size").fetchone()[0]
    )


def ledger_footprint(database):
    database.commit()
    return (
        database.execute("PRAGMA page_count").fetchone()[0]
        * database.execute("PRAGMA page_size").fetchone()[0]
    )


def reserved_manifest_row(row):
    return row | {"sha256": "0" * 64} if stat.S_ISREG(row["mode"]) else row


def footer_record_bytes(row):
    amount = len(canonical(reserved_manifest_row(row)))
    if amount > MAX_RECORD:
        raise InstallationArchiveError(
            "An installation manifest record exceeds its supported size."
        )
    return amount + 1


def archive_entry_bytes(row):
    # Use the exact producer's PAX encoding for Unicode/raw names, links, uid,
    # timestamps and large sizes. This reads no payload and retains no members.
    header = _header(row)
    encoded = header.tobuf(
        format=tarfile.PAX_FORMAT, encoding="utf-8", errors="surrogateescape"
    )
    return len(encoded) + ((header.size + 511) // 512) * 512


def _insert(database, row, source=None, stamp=None, *, reserve_hash=False):
    safe_member(row["name"])
    footer_record_bytes(row)
    if reserve_hash:
        row = reserved_manifest_row(row)
    if len(canonical(row)) > MAX_RECORD:
        raise InstallationArchiveError("An archive record exceeds its bounded size.")
    try:
        database.execute(
            "INSERT INTO entries(name,payload,source,stamp) VALUES(?,?,?,?)",
            (
                row["name"].encode("utf-8", "surrogatepass"),
                canonical(row),
                os.fsencode(source) if source is not None else None,
                canonical(stamp) if stamp is not None else None,
            ),
        )
    except (sqlite3.IntegrityError, UnicodeError) as error:
        raise InstallationArchiveError(
            "The bounded archive inventory is full or contains duplicate members."
        ) from error


def _row(name, value, link=None):
    if (
        min(value.st_uid, value.st_gid) < 0
        or max(value.st_uid, value.st_gid) > 2**31 - 1
        or abs(value.st_mtime_ns) > 2**63 - 1
    ):
        raise InstallationArchiveError(
            "A persistent entry has metadata outside the supported restore range."
        )
    if stat.S_IMODE(value.st_mode) & ~0o777:
        raise InstallationArchiveError(
            "A persistent entry uses privileged permission bits that cannot be restored safely."
        )
    row = {
        "name": safe_member(name),
        "mode": stat.S_IFMT(value.st_mode) | stat.S_IMODE(value.st_mode),
        "uid": value.st_uid,
        "gid": value.st_gid,
        "mtime_ns": value.st_mtime_ns,
        "size": value.st_size if stat.S_ISREG(value.st_mode) else 0,
    }
    if stat.S_ISLNK(value.st_mode):
        if link is None or "\x00" in link or len(os.fsencode(link)) > 16384:
            raise InstallationArchiveError("Unsafe symbolic link metadata.")
        row["link"] = link
    elif not (stat.S_ISDIR(value.st_mode) or stat.S_ISREG(value.st_mode)):
        raise InstallationArchiveError(
            "A persistent source contains an unsupported special file."
        )
    return row


def _changed_entry(path, expected, actual, message, *, extra=()):
    fields = ("device", "inode", "mode", "size", "mtime_ns", "ctime_ns")
    changed = [
        field
        for field, before, after in zip(fields, expected, _file_identity(actual))
        if before != after
    ]
    changed.extend(extra)
    return InstallationArchiveError(
        f"{message} at {_shown_path(path)}; changed metadata: {', '.join(changed) or 'identity'}."
    )


def _shown_path(path, *, limit=900):
    shown = json.dumps(str(path), ensure_ascii=True)
    if len(shown) > limit:
        marker = "... [path truncated] ..."
        start = (limit - len(marker)) // 2
        end = limit - len(marker) - start
        shown = shown[:start] + marker + shown[-end:]
    return shown


def _source_ledger_changes(expected, current):
    """Read at most one row per cursor; retain one bounded sample per category.

    Structural changes take precedence over directory timestamp noise. Values,
    link targets and content digests never enter the operator-facing evidence.
    This inspects completed censuses only and does not decide acceptance.
    """
    added = removed = changed = directory_change = None
    query = "SELECT name,payload,source FROM entries ORDER BY name"
    with (
        closing(expected.execute(query)) as before_rows,
        closing(current.execute(query)) as after_rows,
    ):
        before, after = next(before_rows, None), next(after_rows, None)
        while before is not None or after is not None:
            if before is None or (after is not None and after[0] < before[0]):
                if added is None:
                    added = f"Added entry at {_shown_path(os.fsdecode(after[2]), limit=350)}."
                after = next(after_rows, None)
            elif after is None or before[0] < after[0]:
                if removed is None:
                    removed = f"Removed entry at {_shown_path(os.fsdecode(before[2]), limit=350)}."
                before = next(before_rows, None)
            else:
                if before[1] != after[1] and changed is None:
                    old, new = json.loads(before[1]), json.loads(after[1])
                    fields = [
                        label
                        for field, label in (
                            ("mode", "mode"),
                            ("uid", "uid"),
                            ("gid", "gid"),
                            ("size", "size"),
                            ("mtime_ns", "mtime_ns"),
                            ("link", "link_target"),
                            ("sha256", "content"),
                        )
                        if old.get(field) != new.get(field)
                    ]
                    detail = (
                        f"Changed entry at {_shown_path(os.fsdecode(before[2]), limit=350)}; "
                        f"changed fields: {', '.join(fields) or 'metadata'}."
                    )
                    if stat.S_ISDIR(old["mode"]) and stat.S_ISDIR(new["mode"]):
                        directory_change = directory_change or detail
                    else:
                        changed = detail
                before, after = next(before_rows, None), next(after_rows, None)
            if added and removed and changed:
                break
    return " ".join(
        detail for detail in (added, removed, changed or directory_change) if detail
    )


def _controller_log_pattern(name):
    return re.compile(re.escape(name) + r"-[0-9]{4}-[0-9]{2}-[0-9]{2}(?:_[0-9]+)?\.log")


def controller_log_only(path, name, expected):
    """A retained log directory must not conceal unrelated persistence."""
    pattern = _controller_log_pattern(name)
    with _directory(path) as descriptor, os.scandir(descriptor) as entries:
        return identity(os.fstat(descriptor)) == expected and all(
            pattern.fullmatch(item.name) and item.is_file(follow_symlinks=False)
            for item in entries
        )


def _reject_private_monitor(descriptor):
    if has_security_marker(descriptor):
        raise InstallationArchiveError(
            "A selected source contains private security state. Restore the monitoring directory before backup."
        )


def source_rows(root, exclusions=(), *, content=False, content_progress=None):
    """Descriptor walk; never follows a link or enters a nested mount."""
    root_path = Path(root["path"])
    excluded = {os.path.normpath(str(x)) for x in exclusions}
    logs = root.get("controller_logs")
    if (
        logs
        and logs["path"] in excluded
        and not controller_log_only(logs["path"], logs["name"], logs["identity"])
    ):
        raise InstallationArchiveError(
            "The retained controller log directory changed or contains non-log data."
        )
    log_pattern = _controller_log_pattern(logs["name"]) if logs else None
    nested_mounts = {os.path.normpath(x["path"]) for x in mount_records()}
    stack = []
    try:
        value = root_path.lstat()
        if root.get("identity") and identity(value) != root["identity"]:
            raise InstallationArchiveError("A persistent root was replaced.")
        if os.listxattr(root_path, follow_symlinks=False):
            raise InstallationArchiveError(
                "A persistent entry has extended attributes/ACLs; complete metadata preservation is unsupported."
            )
        link = os.readlink(root_path) if stat.S_ISLNK(value.st_mode) else None
        first = _row("roots/" + root["id"], value, link)
        if (
            root.get("link_only")
            and stat.S_ISREG(value.st_mode)
            and root_path.suffix.lower() not in LIBRARY_SIDECAR_SUFFIXES
        ):
            raise InstallationArchiveError(_unsupported_library_file(root_path))
        if stat.S_ISDIR(value.st_mode):
            stack.append(_open_directory(root_path, Path(), 0, value))
            _reject_private_monitor(stack[-1][0])
        else:
            with open_leaf(root_path) as (parent, leaf):
                _reject_private_monitor(parent)
                if content and stat.S_ISREG(value.st_mode):
                    first["sha256"] = (
                        _content_hash(leaf, parent, value)
                        if content_progress is None
                        else _content_hash(
                            leaf, parent, value, progress=content_progress
                        )
                    )
        yield first, root_path, list(_file_identity(value))
        while stack:
            descriptor, iterator, relative, depth = stack[-1]
            try:
                entry = next(iterator)
            except StopIteration:
                _close_directory(stack.pop())
                continue
            path = root_path / relative / entry.name
            if os.path.normpath(str(path)) in excluded:
                continue
            if os.path.normpath(str(path)) in nested_mounts:
                raise InstallationArchiveError(
                    "A persistent tree contains a nested mount; its coverage must be resolved before backup."
                )
            value = os.stat(entry.name, dir_fd=descriptor, follow_symlinks=False)
            # Mixed log folders can also hold application state. Ignore only
            # regular controller logs in the exact directory from the plan.
            if (
                log_pattern
                and log_pattern.fullmatch(entry.name)
                and stat.S_ISREG(value.st_mode)
                and str(path.parent) == logs["path"]
                and identity(os.fstat(descriptor)) == logs["identity"]
            ):
                continue
            if os.listxattr(path, follow_symlinks=False):
                raise InstallationArchiveError(
                    "A persistent entry has extended attributes/ACLs; complete metadata preservation is unsupported."
                )
            item_relative = relative / entry.name
            row = _row(
                f"roots/{root['id']}/{item_relative}",
                value,
                (
                    os.readlink(entry.name, dir_fd=descriptor)
                    if stat.S_ISLNK(value.st_mode)
                    else None
                ),
            )
            if (
                root.get("link_only")
                and stat.S_ISREG(value.st_mode)
                and path.suffix.lower() not in LIBRARY_SIDECAR_SUFFIXES
            ):
                raise InstallationArchiveError(_unsupported_library_file(path))
            if content and stat.S_ISREG(value.st_mode):
                row["sha256"] = (
                    _content_hash(entry.name, descriptor, value)
                    if content_progress is None
                    else _content_hash(
                        entry.name, descriptor, value, progress=content_progress
                    )
                )
            if stat.S_ISDIR(value.st_mode):
                if depth + 1 > MAX_INSTALLATION_DEPTH:
                    raise InstallationArchiveError(
                        "Installation inventory exceeds its supported directory depth."
                    )
                stack.append(
                    _open_directory(
                        entry.name, item_relative, depth + 1, value, descriptor
                    )
                )
                _reject_private_monitor(stack[-1][0])
            yield row, path, list(_file_identity(value))
    except OSError as error:
        raise InstallationArchiveError(
            "A persistent tree could not be read completely."
        ) from error
    finally:
        while stack:
            _close_directory(stack.pop())


@contextmanager
def open_leaf(path):
    path = Path(path)
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            replacement = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = replacement
        yield descriptor, path.name
    finally:
        os.close(descriptor)


def image_program_digest(database, root, roots):
    """Compare verified program rows without treating boot time as data."""

    key = ("roots/" + root["id"]).encode()
    generated = ()
    if root["path"] == RUNTIME_PATHS["zilean"] and any(
        item["path"] == ZILEAN_DATA
        and item["kind"] == "directory"
        and not item.get("link_only")
        for item in roots
    ):
        link = key + b"/app/data"
        entry = database.execute(
            "SELECT payload FROM entries WHERE name=?", (link,)
        ).fetchone()
        if entry and json.loads(entry[0]).get("link") == ZILEAN_DATA:
            # Startup creates this link in a fresh container, changing only
            # its mtime and its immediate parent's mtime. Keep the target,
            # owner, permissions, every file timestamp and all bytes bound.
            generated = (key + b"/app", link)
    digest = hashlib.sha256()
    # The byte immediately following '/' is '0'. Bound the prefix to a
    # single root, even when two root IDs share their leading digits.
    for name, payload in database.execute(
        "SELECT name,payload FROM entries WHERE name=? OR (name>=? AND name<?) ORDER BY name",
        (key, key + b"/", key + b"0"),
    ):
        if name in generated:
            payload = canonical(json.loads(payload) | {"mtime_ns": 0})
        digest.update(payload + b"\n")
    return digest.hexdigest()


def inventory(
    roots,
    scratch,
    exclusions=(),
    *,
    content=False,
    progress=None,
    _ledger_complete=None,
    total_entries=None,
    total_logical_bytes=None,
):
    entries = size = footer_bytes = 0
    digest = hashlib.sha256()
    counters = _ArchiveProgress(
        progress,
        "checking_source" if content else "inventorying",
        total_entries=total_entries,
        total_logical_bytes=total_logical_bytes,
    )
    with manifest(scratch) as database:
        footer_limit = ledger_quota(database)
        for root in roots:
            source = (
                source_rows(root, exclusions, content=content)
                if progress is None or not content
                else source_rows(
                    root,
                    exclusions,
                    content=content,
                    content_progress=counters.source_read,
                )
            )
            with closing(source) as rows:
                for row, source, stamp in rows:
                    entries += 1
                    size += row["size"]
                    footer_bytes += footer_record_bytes(row)
                    if footer_bytes > footer_limit:
                        raise InstallationArchiveError(
                            "The complete installation footer exceeds the verification space assigned from current local capacity."
                        )
                    _insert(database, row, source, stamp)
                    counters.entries, counters.logical_bytes = entries, size
                    counters.report()
        for (payload,) in database.execute("SELECT payload FROM entries ORDER BY name"):
            digest.update(payload + b"\n")
            counters.report()
        if _ledger_complete is not None:
            _ledger_complete(database, digest.hexdigest())
    counters.total_entries, counters.total_logical_bytes = entries, size
    counters.report(force=True, complete=True)
    return {
        "entries": entries,
        "logical_bytes": size,
        "fingerprint": digest.hexdigest(),
    }


def _header(row):
    info = tarfile.TarInfo(row["name"])
    mode = row["mode"]
    info.type = (
        tarfile.DIRTYPE
        if stat.S_ISDIR(mode)
        else tarfile.SYMTYPE if stat.S_ISLNK(mode) else tarfile.REGTYPE
    )
    info.mode = stat.S_IMODE(mode)
    info.uid, info.gid, info.size = row["uid"], row["gid"], row["size"]
    info.linkname = row.get("link", "")
    nanoseconds = row["mtime_ns"]
    seconds, remainder = divmod(abs(nanoseconds), 1_000_000_000)
    info.mtime = int(nanoseconds // 1_000_000_000)
    info.pax_headers = {
        "DUMB.mtime_ns": str(nanoseconds),
        "mtime": f"{'-' if nanoseconds < 0 else ''}{seconds}.{remainder:09d}",
    }
    return info


def _add(archive, row, handle=None):
    archive.addfile(_header(row), handle)
    archive.members.clear()


class _Rows:
    def __init__(self, database):
        self.rows = iter(database.execute("SELECT payload FROM entries ORDER BY name"))
        self.pending = b""

    def read(self, amount):
        while len(self.pending) < amount:
            row = next(self.rows, None)
            if row is None:
                break
            self.pending += row[0] + b"\n"
        result, self.pending = self.pending[:amount], self.pending[amount:]
        return result


class _ArchiveProgress:
    """Phase-relative counters; callbacks are emitted only for actual work."""

    def __init__(
        self,
        callback,
        stage,
        *,
        total_entries=None,
        total_logical_bytes=None,
        total_bytes=None,
    ):
        self.callback, self.stage = callback, stage
        self.entries = self.logical_bytes = self.bytes_processed = 0
        self.total_entries, self.total_logical_bytes = (
            total_entries,
            total_logical_bytes,
        )
        self.total_bytes = total_bytes
        self.report(force=True)

    def report(self, *, force=False, complete=False):
        if self.callback is not None:
            self.callback(
                stage=self.stage,
                force=force,
                entries=self.entries,
                logical_bytes=self.logical_bytes,
                bytes_processed=self.bytes_processed,
                total_entries=self.total_entries,
                total_logical_bytes=self.total_logical_bytes,
                total_bytes=self.total_bytes,
                complete=complete,
            )

    def payload_read(self, amount):
        self.logical_bytes += amount
        self.report()

    def source_read(self, amount):
        self.bytes_processed += amount
        self.report()


class _ProgressStream:
    """Observe the existing stream without changing its reads or writes."""

    def __init__(self, handle, progress):
        self.handle, self.progress = handle, progress

    def write(self, data):
        amount = self.handle.write(data)
        self.progress.bytes_processed += amount
        self.progress.report()
        return amount

    def read(self, amount=-1):
        data = self.handle.read(amount)
        if data:
            self.progress.bytes_processed += len(data)
            self.progress.report()
        return data

    def flush(self):
        return self.handle.flush()


class _HashReader:
    def __init__(self, descriptor, on_read=None):
        self.descriptor, self.digest, self.size = descriptor, hashlib.sha256(), 0
        self.on_read = on_read

    def read(self, amount):
        chunk = os.read(self.descriptor, amount)
        self.digest.update(chunk)
        self.size += len(chunk)
        if chunk and self.on_read is not None:
            self.on_read(len(chunk))
        return chunk


def _write_archive(
    handle,
    metadata,
    roots,
    scratch,
    exclusions=(),
    owner_check=None,
    *,
    progress=None,
    compression="none",
    inventory_ready=None,
):
    compression_kind(compression)
    if len(canonical(metadata)) > MAX_METADATA:
        raise InstallationArchiveError("Installation metadata exceeds its bound.")
    check = owner_check or (lambda: None)
    counters = _ArchiveProgress(progress, "inventorying")
    with manifest(
        scratch,
        max_bytes=safe_ledger_budget(shutil.disk_usage(scratch).free, paired=True),
    ) as database:
        footer_limit = ledger_quota(database)
        count = footer_bytes = tar_bytes = 0
        for root in roots:
            with closing(source_rows(root, exclusions)) as rows:
                for row, path, stamp in rows:
                    count += 1
                    footer_bytes += footer_record_bytes(row)
                    tar_bytes += archive_entry_bytes(row)
                    if footer_bytes > footer_limit:
                        raise InstallationArchiveError(
                            "The complete installation footer exceeds the verification space assigned from current local capacity."
                        )
                    _insert(database, row, path, stamp, reserve_hash=True)
                    counters.entries = count
                    counters.logical_bytes += row["size"]
                    counters.report()
        ledger_bytes = ledger_footprint(database)
        # The producer keeps this ledger while building the second full content
        # verification ledger. Recheck remaining local headroom before emission.
        remaining = paired_workspace_bytes(ledger_bytes) - ledger_bytes
        if shutil.disk_usage(scratch).free < remaining + (remaining + 9) // 10:
            raise InstallationArchiveError(
                "Insufficient local space for the complete second verification ledger."
            )
        if inventory_ready is not None:
            check()
            inventory_ready(
                {
                    "entries": count,
                    "logical_bytes": counters.logical_bytes,
                    "root_count": len(roots),
                    "tar_bytes": tar_bytes,
                    "footer_bytes": footer_bytes,
                    "ledger_bytes": ledger_bytes,
                    "ledger_quota_bytes": footer_limit,
                }
            )
            check()
        logical_total = counters.logical_bytes
        counters.total_entries, counters.total_logical_bytes = count, logical_total
        counters.report(force=True, complete=True)
        counters = _ArchiveProgress(
            progress,
            "archiving",
            total_entries=count,
            total_logical_bytes=logical_total,
        )
        output = _ProgressStream(handle, counters) if progress is not None else handle
        with (
            encoded_output(output, compression) as encoded,
            tarfile.open(
                fileobj=encoded,
                mode="w|",
                format=tarfile.PAX_FORMAT,
                encoding="utf-8",
                errors="surrogateescape",
            ) as archive,
        ):
            payload = canonical(metadata)
            row = {
                "name": "installation.json",
                "mode": stat.S_IFREG | 0o600,
                "uid": 0,
                "gid": 0,
                "mtime_ns": 0,
                "size": len(payload),
            }
            _add(archive, row, io.BytesIO(payload))
            for key, payload, source, expected in database.execute(
                "SELECT name,payload,source,stamp FROM entries ORDER BY name"
            ):
                check()
                row, path, expected = (
                    json.loads(payload),
                    Path(os.fsdecode(source)),
                    json.loads(expected),
                )
                with open_leaf(path) as (parent, leaf):
                    value = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    if list(_file_identity(value)) != expected:
                        raise _changed_entry(
                            path,
                            expected,
                            value,
                            "A persistent entry changed during the cold archive",
                        )
                    if stat.S_ISREG(value.st_mode):
                        descriptor = os.open(
                            leaf,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=parent,
                        )
                        try:
                            if list(_file_identity(os.fstat(descriptor))) != expected:
                                raise _changed_entry(
                                    path,
                                    expected,
                                    os.fstat(descriptor),
                                    "A persistent file changed while being opened",
                                )
                            reader = _HashReader(
                                descriptor,
                                on_read=(
                                    counters.payload_read
                                    if progress is not None
                                    else None
                                ),
                            )
                            _add(archive, row, reader)
                            if (
                                list(_file_identity(os.fstat(descriptor))) != expected
                                or reader.size != row["size"]
                            ):
                                raise _changed_entry(
                                    path,
                                    expected,
                                    os.fstat(descriptor),
                                    "A persistent file changed while being archived",
                                    extra=(
                                        ("read_size",)
                                        if reader.size != row["size"]
                                        else ()
                                    ),
                                )
                            row["sha256"] = reader.digest.hexdigest()
                        finally:
                            os.close(descriptor)
                    else:
                        if (
                            stat.S_ISLNK(value.st_mode)
                            and os.readlink(leaf, dir_fd=parent) != row["link"]
                        ):
                            raise _changed_entry(
                                path,
                                expected,
                                value,
                                "A persistent link changed",
                                extra=("link_target",),
                            )
                        _add(archive, row)
                database.execute(
                    "UPDATE entries SET payload=? WHERE name=?", (canonical(row), key)
                )
                counters.entries += 1
                counters.report()
            length = database.execute(
                "SELECT COALESCE(SUM(length(payload)+1),0) FROM entries"
            ).fetchone()[0]
            if length > footer_limit:
                raise InstallationArchiveError(
                    "The complete installation footer exceeds the verification space assigned from current local capacity."
                )
            _add(
                archive,
                {
                    "name": FOOTER,
                    "mode": stat.S_IFREG | 0o600,
                    "uid": 0,
                    "gid": 0,
                    "mtime_ns": 0,
                    "size": length,
                },
                _Rows(database),
            )
        counters.report(force=True, complete=True)
        # Complete second content pass detects additions/removals as well as in-place writes.
        counters = _ArchiveProgress(
            progress,
            "checking_source",
            total_entries=count,
            total_logical_bytes=logical_total,
        )
        expected_digest = hashlib.sha256()
        for (payload,) in database.execute("SELECT payload FROM entries ORDER BY name"):
            expected_digest.update(payload + b"\n")
            counters.report()
        changed = ""

        def inspect_source_ledger(current_database, fingerprint):
            nonlocal changed
            if fingerprint != expected_digest.hexdigest():
                changed = _source_ledger_changes(database, current_database)

        current = inventory(
            roots,
            scratch,
            exclusions,
            content=True,
            progress=progress,
            _ledger_complete=inspect_source_ledger,
            total_entries=count,
            total_logical_bytes=logical_total,
        )
        if current["fingerprint"] != expected_digest.hexdigest():
            raise InstallationArchiveError(
                "The installation changed while its complete archive was being captured."
                + (" " + changed if changed else "")
            )
        return {"entries": count, "fingerprint": expected_digest.hexdigest()}


def write_archive(
    handle,
    metadata,
    roots,
    scratch,
    exclusions=(),
    owner_check=None,
    *,
    progress=None,
    compression="none",
    inventory_ready=None,
):
    try:
        return _write_archive(
            handle,
            metadata,
            roots,
            scratch,
            exclusions,
            owner_check,
            progress=progress,
            compression=compression,
            inventory_ready=inventory_ready,
        )
    except InstallationCodecError as error:
        raise InstallationArchiveError(str(error)) from None


def _parsed_row(info):
    safe_member(info.name)
    if info.sparse is not None or not (info.isreg() or info.isdir() or info.issym()):
        raise InstallationArchiveError(
            "Special, sparse and hardlinked archive members are refused."
        )
    if (
        info.mode & ~0o777
        or min(info.uid, info.gid, info.size) < 0
        or max(info.uid, info.gid) > 2**31 - 1
    ):
        raise InstallationArchiveError("Unsafe archive ownership or permissions.")
    try:
        nanoseconds = int(info.pax_headers["DUMB.mtime_ns"])
    except (KeyError, ValueError, TypeError):
        raise InstallationArchiveError(
            "Archive nanosecond metadata is missing."
        ) from None
    if abs(nanoseconds) > 2**63 - 1:
        raise InstallationArchiveError("Archive timestamp is outside its bound.")
    row = {
        "name": info.name,
        "mode": (
            stat.S_IFDIR
            if info.isdir()
            else stat.S_IFLNK if info.issym() else stat.S_IFREG
        )
        | info.mode,
        "uid": info.uid,
        "gid": info.gid,
        "mtime_ns": nanoseconds,
        "size": info.size if info.isreg() else 0,
    }
    if info.issym():
        if "\x00" in info.linkname or len(os.fsencode(info.linkname)) > 16384:
            raise InstallationArchiveError("Invalid archived symbolic link.")
        row["link"] = info.linkname
    return row


def _inspect_archive(
    handle, scratch, *, extract_root=None, owner_check=None, progress=None
):
    """Verify a complete stream; optional extraction is only to an empty private tree."""
    check = owner_check or (lambda: None)
    metadata = None
    footer = False
    count = logical = 0
    root_sizes = {}
    root_link_sha256 = {}
    controller_sha256 = {}
    root_ids = set()
    # The stored stream's closed size is exact for compressed and plain
    # archives alike. Source previews are never used as verification totals.
    source = getattr(handle, "handle", handle)
    try:
        value = os.fstat(source.fileno())
        total_bytes = value.st_size if stat.S_ISREG(value.st_mode) else None
    except (AttributeError, OSError, io.UnsupportedOperation):
        total_bytes = (
            len(source.getbuffer()) if isinstance(source, io.BytesIO) else None
        )
    counters = _ArchiveProgress(progress, "verifying", total_bytes=total_bytes)
    if progress is not None:
        handle = _ProgressStream(handle, counters)
    handle, compression = decoded_input(handle)
    with manifest(scratch) as database:
        footer_limit = ledger_quota(database)
        with tarfile.open(
            fileobj=handle,
            mode="r|",
            tarinfo=_BoundedTarInfo,
            encoding="utf-8",
            errors="surrogateescape",
        ) as archive:
            while (info := archive.next()) is not None:
                archive.members.clear()
                check()
                row = _parsed_row(info)
                if footer:
                    raise InstallationArchiveError(
                        "Members follow the complete installation manifest."
                    )
                if metadata is None:
                    if (
                        info.name != "installation.json"
                        or not info.isreg()
                        or info.size > MAX_METADATA
                    ):
                        raise InstallationArchiveError(
                            "Versioned installation metadata must be the first member."
                        )
                    with archive.extractfile(info) as stream:
                        metadata = json.loads(stream.read(MAX_METADATA + 1))
                    if (
                        not isinstance(metadata, dict)
                        or metadata.get("format") != FORMAT
                        or type(metadata.get("schema_version")) is not int
                        or metadata.get("schema_version") not in {SCHEMA, 2}
                        or (
                            metadata.get("schema_version") == 2
                            and (
                                not isinstance(metadata.get("service_scope"), dict)
                                or metadata["service_scope"].get("kind") != "services"
                            )
                        )
                    ):
                        raise InstallationArchiveError(
                            "The installation archive format is unsupported."
                        )
                    roots = metadata.get("roots")
                    if (
                        not isinstance(roots, list)
                        or not roots
                        or len(roots) > MAX_INSTALLATION_ROOTS
                    ):
                        raise InstallationArchiveError(
                            "Invalid installation root inventory."
                        )
                    root_ids = {r.get("id") for r in roots if isinstance(r, dict)}
                    # The configuration directory itself is a valid root, but
                    # a retained private child would fail restore after downtime.
                    # Reject it during streaming verification, before extraction.
                    config_path = metadata.get("config_path")
                    config_roots = {
                        r.get("id")
                        for r in roots
                        if isinstance(r, dict)
                        and isinstance(config_path, str)
                        and isinstance(r.get("path"), str)
                        and Path(r["path"]) == Path(config_path).parent
                    }
                    if len(root_ids) != len(roots) or any(
                        not isinstance(x, str)
                        or not x.startswith("root_")
                        or not x[5:].isdigit()
                        for x in root_ids
                    ):
                        raise InstallationArchiveError(
                            "Invalid installation root identity."
                        )
                    continue
                if info.name == FOOTER:
                    if not info.isreg() or info.size > footer_limit:
                        raise InstallationArchiveError(
                            "The installation manifest exceeds the verification space assigned from current local capacity."
                        )
                    with archive.extractfile(info) as stream:
                        next_owner_check = 0.0
                        while raw := stream.readline(MAX_RECORD + 2):
                            if time.monotonic() >= next_owner_check:
                                check()
                                next_owner_check = time.monotonic() + 1
                            if len(raw) > MAX_RECORD + 1 or not raw.endswith(b"\n"):
                                raise InstallationArchiveError(
                                    "Invalid bounded installation manifest record."
                                )
                            expected = json.loads(raw)
                            if not isinstance(expected, dict):
                                raise InstallationArchiveError(
                                    "Invalid installation manifest record."
                                )
                            name = safe_member(expected.get("name"))
                            found = database.execute(
                                "SELECT payload,matched FROM entries WHERE name=?",
                                (name.encode("utf-8", "surrogatepass"),),
                            ).fetchone()
                            if not found or found[1] or canonical(expected) != found[0]:
                                raise InstallationArchiveError(
                                    "Installation member checksums or metadata do not match."
                                )
                            database.execute(
                                "UPDATE entries SET matched=1 WHERE name=?",
                                (name.encode("utf-8", "surrogatepass"),),
                            )
                            counters.report()
                    footer = True
                    continue
                parts = PurePosixPath(info.name).parts
                if len(parts) < 2 or parts[0] != "roots" or parts[1] not in root_ids:
                    raise InstallationArchiveError(
                        "An unexpected installation member was found."
                    )
                if (
                    len(parts) > 2
                    and parts[1] in config_roots
                    and parts[2] == ".dumb-security"
                ):
                    raise InstallationArchiveError(
                        "Archive contains private security state."
                    )
                if len(parts) == 2:
                    expected_root = next(
                        root for root in roots if root["id"] == parts[1]
                    )
                    actual_kind = (
                        "directory"
                        if info.isdir()
                        else "symlink" if info.issym() else "file"
                    )
                    if (
                        actual_kind == "symlink"
                        and metadata["schema_version"] == SCHEMA
                    ):
                        # Capture the verified literal link without exposing its target.
                        root_link_sha256[parts[1]] = hashlib.sha256(
                            os.fsencode(row["link"])
                        ).hexdigest()
                    if expected_root.get("kind") != actual_kind:
                        raise InstallationArchiveError(
                            "An archive root type differs from its versioned inventory."
                        )
                # Every parent must already be a directory, preventing children beneath links.
                if len(parts) > 2:
                    parent = "/".join(parts[:-1]).encode("utf-8", "surrogatepass")
                    parent_row = database.execute(
                        "SELECT payload FROM entries WHERE name=?", (parent,)
                    ).fetchone()
                    if not parent_row or not stat.S_ISDIR(
                        json.loads(parent_row[0])["mode"]
                    ):
                        raise InstallationArchiveError(
                            "An archive member has an unsafe or absent parent."
                        )
                count += 1
                logical += row["size"]
                root_sizes[parts[1]] = root_sizes.get(parts[1], 0) + row["size"]
                destination = (
                    Path(extract_root) / Path(*parts[1:])
                    if extract_root is not None
                    else None
                )
                if destination is not None:
                    if destination.exists() or destination.is_symlink():
                        raise InstallationArchiveError(
                            "A private extraction target already exists."
                        )
                    if info.isdir():
                        destination.mkdir(mode=0o700)
                    elif info.issym():
                        # Deferred until all payload writes have completed.
                        pass
                    else:
                        descriptor = os.open(
                            destination,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o600,
                        )
                capture = None
                if info.isreg() and metadata.get("schema_version") == 2:
                    selected_root = next(
                        root for root in roots if root["id"] == parts[1]
                    )
                    absolute = Path(selected_root["path"]).joinpath(*parts[2:])
                    if metadata.get("config_path") == str(absolute):
                        if info.size > MAX_METADATA:
                            raise InstallationArchiveError(
                                "The selected service configuration exceeds its bound."
                            )
                        capture = bytearray()
                digest = hashlib.sha256()
                if info.isreg():
                    try:
                        with archive.extractfile(info) as stream:
                            while chunk := stream.read(1024 * 1024):
                                digest.update(chunk)
                                if capture is not None:
                                    capture.extend(chunk)
                                counters.payload_read(len(chunk))
                                if destination is not None:
                                    pending = memoryview(chunk)
                                    while pending:
                                        written = os.write(descriptor, pending)
                                        pending = pending[written:]
                        if destination is not None:
                            os.fsync(descriptor)
                    finally:
                        if destination is not None:
                            os.close(descriptor)
                    row["sha256"] = digest.hexdigest()
                    if capture is not None:
                        metadata_configuration = json.loads(capture)
                        if not isinstance(metadata_configuration, dict):
                            raise InstallationArchiveError(
                                "The selected service configuration is invalid."
                            )
                if info.isreg():
                    selected_root = next(
                        root for root in roots if root["id"] == parts[1]
                    )
                    absolute = Path(selected_root["path"]).joinpath(*parts[2:])
                    for role, key in (
                        ("config", "config_path"),
                        ("auth", "auth_config_path"),
                    ):
                        if metadata.get(key) == str(absolute):
                            controller_sha256[role] = row["sha256"]
                _insert(database, row)
                counters.entries = count
                counters.report()
            buffered = getattr(archive.fileobj, "buf", b"")
            if any(buffered):
                raise InstallationArchiveError(
                    "Unexpected bytes follow the archive end marker."
                )
            # DUMB's tar writer closes with two zero blocks and pads to one
            # RECORDSIZE boundary. Bound this format envelope independently of
            # the total archive size so a compressed zero tail is not drained.
            padding = len(buffered)
            if padding > tarfile.RECORDSIZE:
                raise InstallationArchiveError(
                    "The installation tar end padding exceeds its record envelope."
                )
            while tail := handle.read(tarfile.RECORDSIZE - padding + 1):
                padding += len(tail)
                if padding > tarfile.RECORDSIZE:
                    raise InstallationArchiveError(
                        "The installation tar end padding exceeds its record envelope."
                    )
                if any(tail):
                    raise InstallationArchiveError(
                        "Unexpected bytes follow the installation archive."
                    )
        if (
            metadata is None
            or not footer
            or database.execute(
                "SELECT COUNT(*) FROM entries WHERE matched=0"
            ).fetchone()[0]
        ):
            raise InstallationArchiveError("The installation archive is incomplete.")
        found_roots = set()
        for (payload,) in database.execute("SELECT payload FROM entries"):
            parts = json.loads(payload)["name"].split("/")
            if len(parts) == 2:
                found_roots.add(parts[1])
            counters.report()
        if found_roots != root_ids:
            raise InstallationArchiveError("An installation root is absent.")
        if extract_root is not None:
            for (payload,) in database.execute(
                "SELECT payload FROM entries ORDER BY name DESC"
            ):
                row = json.loads(payload)
                destination = Path(extract_root) / Path(
                    *PurePosixPath(row["name"]).parts[1:]
                )
                if stat.S_ISLNK(row["mode"]):
                    os.symlink(row["link"], destination)
                if os.geteuid() == 0:
                    os.chown(destination, row["uid"], row["gid"], follow_symlinks=False)
                elif (row["uid"], row["gid"]) != (os.geteuid(), os.getegid()):
                    raise InstallationArchiveError(
                        "Restore requires the original ownership or a privileged controller."
                    )
                if not stat.S_ISLNK(row["mode"]):
                    os.chmod(destination, stat.S_IMODE(row["mode"]))
                os.utime(
                    destination,
                    ns=(row["mtime_ns"], row["mtime_ns"]),
                    follow_symlinks=False,
                )
        # Additional restore proof only. The full manifest digest below still
        # authenticates every original timestamp and all mutable settings.
        programs = {
            root["id"]: image_program_digest(database, root, metadata["roots"])
            for root in metadata["roots"]
            if metadata["schema_version"] == SCHEMA
            and root.get("path") in IMAGE_PROGRAMS
            and root["kind"] == "directory"
        }
        digest = hashlib.sha256()
        for (payload,) in database.execute("SELECT payload FROM entries ORDER BY name"):
            digest.update(payload + b"\n")
            counters.report()
        counters.report(force=True, complete=True)
        return {
            **(
                {"service_configuration": metadata_configuration}
                if metadata.get("schema_version") == 2 and "config" in controller_sha256
                else {}
            ),
            "verified": True,
            "compression": compression,
            "metadata": metadata,
            "entries": count,
            "logical_bytes": logical,
            "root_sizes": root_sizes,
            **({"root_link_sha256": root_link_sha256} if root_link_sha256 else {}),
            **({"runtime_sha256": programs} if programs else {}),
            "ledger_bytes": ledger_footprint(database),
            "controller_sha256": controller_sha256,
            "fingerprint": digest.hexdigest(),
        }


def inspect_archive(
    handle, scratch, *, extract_root=None, owner_check=None, progress=None
):
    try:
        return _inspect_archive(
            handle,
            scratch,
            extract_root=extract_root,
            owner_check=owner_check,
            progress=progress,
        )
    except InstallationArchiveError:
        raise
    except InstallationCodecError as error:
        raise InstallationArchiveError(str(error)) from None
    except (
        _TarSafetyError,
        tarfile.TarError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        UnicodeError,
    ) as error:
        raise InstallationArchiveError(
            "The bounded installation archive is malformed or unsupported."
        ) from error
