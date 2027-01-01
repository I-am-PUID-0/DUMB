"""Immutable v1 converter contracts, separate from the active v2 update channel."""

from utils.infinidysk_v2_releases import DOWNLOAD, architecture
from utils.infinidysk_v2_support import V2_RELEASE, LEGACY_IMPORTER

IMPORTER_COMMIT = "4ffb47220adff55c56749b76a835c1319e752e76"
# The archive is verified before execution. Also bind the installed binary so
# that a replacement binary and a matching local marker cannot change the pin.
_ASSETS = {
    "arm64": (
        23064866,
        "baaf75d62fa5413176ba3d38584f736de28acfc90d5c18beb57ef66c83b946c8",
        "b04ac0f3821b5c124763c15607f4a5e56cc1f1ad3a09faa20518782b44602171",
    ),
    "x64": (
        23946265,
        "5cfc8aad7546fe81337af51e2c775e33b1e958f027f0a438e20d61111d2e44d4",
        "1d85d6c5535bdb732c7be8354de58df530f591a928b9a0d8bf109233eee79c9b",
    ),
}


def importer_artifact():
    arch = architecture()
    name = f"infinidysk-{V2_RELEASE}-linux-{arch}.tar.gz"
    size, digest, _ = _ASSETS[arch]
    return {
        "release": V2_RELEASE,
        "commit": IMPORTER_COMMIT,
        "architecture": arch,
        "asset_name": name,
        "archive_url": f"{DOWNLOAD}/{V2_RELEASE}/{name}",
        "archive_sha256": digest,
        "archive_size": size,
    }


def verified_importer(service):
    from utils.infinidysk_v2_runtime import installed_v2_metadata

    try:
        expected = importer_artifact()
        installed = installed_v2_metadata(service)
        if (
            all(
                installed.get(field) == expected[field]
                for field in ("release", "commit", "architecture", "archive_sha256")
            )
            and installed.get("binary_sha256") == _ASSETS[expected["architecture"]][2]
        ):
            return V2_RELEASE
    except (OSError, ValueError, TypeError):
        pass
    return None


def importer_version(plan):
    """Pre-versioned, retained migration jobs always used beta.6, never latest."""
    if plan.get("mode") != "migrate":
        return None
    release = plan.get("target", {}).get("importer_version", LEGACY_IMPORTER)
    return release if release in (V2_RELEASE, LEGACY_IMPORTER) else None


def has_history_links(connection):
    """The stable converter reads DavItems.HistoryItemId even on empty inputs."""
    return any(
        row[1].lower() == "historyitemid"
        for row in connection.execute('PRAGMA table_info("DavItems")')
    )
