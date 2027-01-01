"""Local Linux directory ACL evidence and narrow, launch-time protection.

Observation never mutates state. An application may replace its own settings
outside DUMB. A default ACL can grant access to those replacements even with a
restrictive process umask. Never flatten a named, masked or unfamiliar policy.
"""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import struct

from utils.security_targets import _excluded_mounts, _mount, mapping_for, open_target

_DEFAULT = "system.posix_acl_default"
_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY
# Dedicated settings locations only. No download folders, shared roots or
# general application installation roots. Each path must also be a configured
# target in the verified service mapping.
_FIXED = {
    "tautulli": ("tautulli", "data/config.ini"),
    "bazarr": ("bazarr", "data/config/config.yaml"),
    "plex": ("plex", "Plex Media Server/Preferences.xml"),
}
_INSTANCES = {
    "seerr": "config/settings.json",
    **{
        kind: "config.xml"
        for kind in (
            "sonarr",
            "radarr",
            "lidarr",
            "prowlarr",
            "readarr",
            "whisparr",
            "sportarr",
        )
    },
}
# These documents sit at the top of their service data aliases. Never
# generalize the dedicated-directory policy to arbitrary application roots.
_ROOT_FILES = {
    "sabnzbd": "sabnzbd.ini",
    "pgadmin": "config_local.py",
    "postgres": "postgresql.conf",
}
SUPPORTED = (
    frozenset(_FIXED) | frozenset(_INSTANCES) | frozenset(_ROOT_FILES) | {"traefik"}
)


@contextmanager
def _readable(directory):
    # The target walker uses O_PATH. Reopen only its pinned directory for
    # metadata syscalls; never open the settings document for I/O.
    fd = os.open(".", _DIRECTORY, dir_fd=directory)
    try:
        yield fd
    finally:
        os.close(fd)


def _acl(fd):
    if any("acl" in name.lower() and name != _DEFAULT for name in os.listxattr(fd)):
        raise ValueError("Extended ACL requires host review")
    try:
        raw = os.getxattr(fd, _DEFAULT)
    except OSError as error:
        if error.errno == errno.ENODATA:
            return None
        raise
    # Linux POSIX ACL xattr v2: user, group and other, no named principals.
    if len(raw) != 28 or struct.unpack_from("<I", raw)[0] != 2:
        raise ValueError("Unsupported ACL")
    for expected, offset in zip((1, 4, 32), (4, 12, 20)):
        tag, mask, identifier = struct.unpack_from("<HHI", raw, offset)
        if tag != expected or mask > 7 or identifier != 0xFFFFFFFF:
            raise ValueError("Unsupported ACL")
    return raw


def _other_access(acl):
    # Third entry, offset two within the entry: ACL_OTHER permissions.
    return bool(acl and struct.unpack_from("<H", acl, 22)[0] & 0o6)


def inheritance(directory):
    """Report default ACL scope, never a prediction of effective access."""
    try:
        with _readable(directory) as fd:
            acl = _acl(fd)
        if acl is None:
            return "none"
        return "permissive" if _other_access(acl) else "restricted"
    except (ValueError, OSError):
        return "unknown"


def _selected(kind, profile, config):
    path = Path(profile["config_file"])
    app = Path(profile["config_dir"])
    if not path.is_absolute() or ".." in path.parts or ".." in app.parts:
        return None
    if kind == "traefik":
        if path == Path("/config/traefik/traefik.yml") and app == path.parent:
            return path, None
        return None
    mapping = mapping_for(config, kind, profile)
    if not mapping or not path.is_relative_to(mapping.logical):
        return None
    if kind in _ROOT_FILES:
        if (
            config.get(kind) is not profile
            or app != mapping.logical
            or path != app / _ROOT_FILES[kind]
        ):
            return None
    elif kind in _FIXED:
        directory, leaf = _FIXED[kind]
        expected = Path("/opt/bazarr") if kind == "bazarr" else mapping.logical
        if (
            app != expected
            or mapping.logical.name != directory
            or path != mapping.logical / leaf
        ):
            return None
    elif kind in _INSTANCES:
        if app.parent != mapping.logical or path != app / _INSTANCES[kind]:
            return None
    else:
        return None
    return path, mapping


def _protect(path, mapping, owner, *, kind=None):
    excluded = _excluded_mounts()
    with (
        open_target(path, excluded, mapping) as (directory, first, _),
        _readable(directory) as fd,
    ):
        # Do not assume a directory mounted in place of the appdata link is
        # ours. For Traefik the fixed config child must share its parent mount.
        if mapping and not first.alias:
            return False
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if (
            (info.st_uid, info.st_gid) != owner
            or mode & 0o7000
            or mode & 0o700 != 0o700
        ):
            return False
        if first.info and (
            not stat.S_ISREG(first.info.st_mode)
            or first.info.st_nlink != 1
            or first.info.st_uid not in {owner[0], os.geteuid()}
            or first.info.st_mode & 0o7000
        ):
            return False
        desired = mode & 0o770
        if kind in _ROOT_FILES:
            # Service setup should already have prepared the document.
            # Do not adopt a root based on a missing or foreign file.
            if not first.info or (first.info.st_uid, first.info.st_gid) != owner:
                return False
            if kind == "sabnzbd":
                # Native downloads can live below this directory. Block
                # replacement by others without taking away read or traversal.
                desired = mode & ~0o002
            elif mode & 0o007:
                # Database setup owns the existing directory mode. Only
                # correct default inheritance on an already private root.
                return False
        elif not first.info:
            # Only an empty prepared settings directory may lack its document.
            with os.scandir(fd) as entries:
                if next(entries, None) is not None:
                    return False
        # Also reject individually mounted settings. The alias walker already
        # rejects nested mounts, including same-filesystem bind mounts.
        mount = _mount(fd)
        if first.info:
            leaf = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
            try:
                if (
                    not os.path.samestat(first.info, os.fstat(leaf))
                    or _mount(leaf) != mount
                ):
                    return False
            finally:
                os.close(leaf)
        acl = _acl(fd)
        with _parent(fd) as up:
            if _mount(up) != mount:
                return False
            if _other_access(acl) and _acl(up) != acl:
                return False

            def unchanged():
                with open_target(path, excluded, mapping) as (check, again, _):
                    return (
                        first.identity == again.identity
                        and _mount(check) == mount
                        and os.path.samestat(info, os.fstat(check))
                        and (os.fstat(fd).st_uid, os.fstat(fd).st_gid) == owner
                    )

            if (
                not unchanged()
                or info.st_ctime_ns != os.fstat(fd).st_ctime_ns
                or _acl(fd) != acl
            ):
                return False
            # Remove only access for other accounts. Keep owner and group bits,
            # existing restrictions and any unrelated settings intact.
            # If the host later refuses the ACL write, retain the narrowed
            # mode and report the incomplete repair. Never restore public access.
            if mode != desired:
                os.fchmod(fd, desired)
            if not unchanged() or stat.S_IMODE(os.fstat(fd).st_mode) != desired:
                return False
            if _other_access(acl):
                if _acl(up) != acl or _acl(fd) != acl:
                    return False
                private = acl[:22] + struct.pack("<H", 0) + acl[24:]
                os.setxattr(fd, _DEFAULT, private, flags=os.XATTR_REPLACE)
                if (
                    not unchanged()
                    or _acl(fd) != private
                    or stat.S_IMODE(os.fstat(fd).st_mode) != desired
                ):
                    return False
            return True


@contextmanager
def _parent(fd):
    parent = os.open("..", _DIRECTORY, dir_fd=fd)
    try:
        yield parent
    finally:
        os.close(parent)


def protect_settings_directory(kind, profile, config, logger):
    """Best-effort launch preparation, never an action by Security monitoring."""
    if (
        kind not in SUPPORTED
        or not isinstance(config, dict)
        or not isinstance(profile, dict)
        or profile.get("enabled") is not True
    ):
        return
    try:
        owner = config.get("puid"), config.get("pgid")
        if any(type(i) is not int or not 0 < i < 2**32 - 1 for i in owner):
            if kind not in _ROOT_FILES:
                return
            raise ValueError("Invalid service identity")
        target = _selected(kind, profile, config)
        if not target:
            if kind not in _ROOT_FILES:
                return
            raise ValueError("Unverified service root")
        if _protect(*target, owner, kind=kind):
            return
    except FileNotFoundError:
        # Dedicated settings directories may appear only after first start.
        # Service-root documents should have been prepared before launch.
        if kind not in _ROOT_FILES:
            return
    except (KeyError, OSError, ValueError, TypeError):
        pass
    logger.warning(
        "Could not verify private settings directory permissions for %s. Review the application mount and its inherited ACL on the host.",
        kind,
    )
