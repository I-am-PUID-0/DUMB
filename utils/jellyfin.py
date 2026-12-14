"""Public Jellyfin installer; package policy lives in the reusable adapter."""

from utils.jellyfin_package_cache import JellyfinPackageInstaller


class JellyfinInstaller(JellyfinPackageInstaller):
    pass
