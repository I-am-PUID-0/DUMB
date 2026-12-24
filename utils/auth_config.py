import json
import os
import secrets
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from utils.auth import get_password_hash, verify_password


class User(BaseModel):
    """User model"""

    username: str
    hashed_password: str = Field(..., alias="password")
    disabled: bool = False
    token_version: int = Field(default=0, ge=0)

    class Config:
        populate_by_name = True


class UserConfig(BaseModel):
    """User configuration structure"""

    enabled: bool = False
    users: List[User] = []
    jwt_secret: Optional[str] = None  # JWT secret key for token signing
    setup_skipped: bool = False  # Track if user explicitly skipped auth setup
    mode: str = "local"
    oidc: Dict[str, object] = Field(default_factory=dict)


DEFAULT_AUTH_CONFIG_PATH = "/config/users.json"
AUTH_CONFIG_PATH_ENV = "DUMB_AUTH_CONFIG_PATH"


class AuthConfigManager:
    """Manages user authentication configuration"""

    def __init__(self, config_path: Optional[str] = None):
        """
        Initialize the auth config manager.

        Args:
            config_path: Path to the users.json configuration file. When omitted,
                ``DUMB_AUTH_CONFIG_PATH`` may override the production default of
                ``/config/users.json``.
        """
        resolved_path = (
            config_path
            or os.environ.get(AUTH_CONFIG_PATH_ENV)
            or DEFAULT_AUTH_CONFIG_PATH
        )
        self.config_path = os.path.abspath(resolved_path)
        self._ensure_config_exists()
        self.config = self._load_config()

    def _ensure_config_exists(self):
        """Create default config file if it doesn't exist"""
        if not os.path.exists(self.config_path):
            # Create default config with auth disabled and auto-generated JWT secret
            default_config = {
                "enabled": False,
                "users": [],
                "jwt_secret": self._generate_jwt_secret(),
            }
            os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
            with open(self.config_path, "w") as f:
                json.dump(default_config, f, indent=2)

    def _generate_jwt_secret(self) -> str:
        """
        Generate a cryptographically secure random JWT secret.

        Returns:
            A URL-safe base64-encoded secret (43 characters)
        """
        return secrets.token_urlsafe(32)

    def _load_config(self) -> UserConfig:
        """
        Load user configuration from file.

        Returns:
            UserConfig object
        """
        try:
            with open(self.config_path, "r") as f:
                data = json.load(f)
                config = UserConfig(**data)

                # Auto-generate JWT secret if missing (for existing configs)
                if not config.jwt_secret:
                    config.jwt_secret = self._generate_jwt_secret()
                    self.config = config
                    self.save_config()

                return config
        except (json.JSONDecodeError, FileNotFoundError) as e:
            # Return default config if file is invalid
            return UserConfig(
                enabled=False, users=[], jwt_secret=self._generate_jwt_secret()
            )

    def save_config(self):
        """Save current configuration to file"""
        config_dict = {
            "enabled": self.config.enabled,
            "users": [
                {
                    "username": user.username,
                    "password": user.hashed_password,
                    "disabled": user.disabled,
                    "token_version": user.token_version,
                }
                for user in self.config.users
            ],
            "jwt_secret": self.config.jwt_secret,
            "setup_skipped": self.config.setup_skipped,
            "mode": self.get_auth_mode(),
            "oidc": dict(self.config.oidc or {}),
        }

        directory = os.path.dirname(self.config_path)
        os.makedirs(directory, exist_ok=True)
        temp_path = os.path.join(
            directory,
            f".{os.path.basename(self.config_path)}.{secrets.token_hex(8)}.tmp",
        )
        try:
            with open(temp_path, "w") as f:
                json.dump(config_dict, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.config_path)
        finally:
            try:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)
            except OSError:
                pass

    def is_auth_enabled(self) -> bool:
        """
        Check if authentication is enabled.

        Returns:
            True if authentication is enabled, False otherwise
        """
        return self.config.enabled

    def get_auth_mode(self) -> str:
        """Return the configured auth mode, normalizing legacy values."""
        mode = str(self.config.mode or "local").strip().lower()
        return mode if mode in {"local", "oidc", "hybrid"} else "local"

    def local_login_enabled(self) -> bool:
        return self.get_auth_mode() in {"local", "hybrid"}

    def oidc_login_enabled(self) -> bool:
        return self.get_auth_mode() in {"oidc", "hybrid"} and bool(
            (self.config.oidc or {}).get("enabled")
        )

    def get_oidc_config(self) -> Dict[str, object]:
        return dict(self.config.oidc or {})

    def update_auth_provider(
        self, mode: str, oidc: Optional[Dict[str, object]] = None
    ) -> None:
        normalized = str(mode or "").strip().lower()
        if normalized not in {"local", "oidc", "hybrid"}:
            raise ValueError("Authentication mode must be local, oidc, or hybrid")
        self.config.mode = normalized
        if oidc is not None:
            self.config.oidc = dict(oidc)
        self.save_config()

    def validate_token_principal(self, payload) -> bool:
        """Validate that a decoded DUMB token is still permitted."""
        provider = getattr(payload, "provider", "local") or "local"
        if provider == "local":
            if not self.local_login_enabled():
                return False
            user = self.get_user(payload.sub)
            token_version = getattr(payload, "token_version", 0)
            return bool(
                user
                and not user.disabled
                and isinstance(token_version, int)
                and token_version == user.token_version
            )

        if provider != "oidc" or not self.oidc_login_enabled():
            return False

        allowed_groups = {
            str(group).strip().casefold()
            for group in (self.config.oidc or {}).get("allowed_groups", [])
            if str(group).strip()
        }
        if not allowed_groups:
            return True
        token_groups = {
            str(group).strip().casefold()
            for group in (getattr(payload, "groups", None) or [])
            if str(group).strip()
        }
        return bool(allowed_groups.intersection(token_groups))

    def get_user(self, username: str) -> Optional[User]:
        """
        Get user by username.

        Args:
            username: The username to look up

        Returns:
            User object if found, None otherwise
        """
        for user in self.config.users:
            if user.username == username:
                return user
        return None

    def authenticate_user(self, username: str, password: str) -> Optional[User]:
        """
        Authenticate a user with username and password.

        Args:
            username: The username
            password: The plain text password

        Returns:
            User object if authentication succeeds, None otherwise
        """
        if not self.config.enabled or not self.local_login_enabled():
            # If auth is disabled, deny all authentication attempts
            return None

        user = self.get_user(username)
        if not user:
            return None

        if user.disabled:
            return None

        if not verify_password(password, user.hashed_password):
            return None

        return user

    def add_user(self, username: str, password: str, disabled: bool = False) -> bool:
        """
        Add a new user.

        Args:
            username: The username
            password: The plain text password (will be hashed)
            disabled: Whether the user is disabled

        Returns:
            True if user was added, False if username already exists
        """
        if self.get_user(username):
            return False

        hashed_password = get_password_hash(password)
        user = User(
            username=username, hashed_password=hashed_password, disabled=disabled
        )
        self.config.users.append(user)
        self.save_config()
        return True

    def update_user_password(self, username: str, new_password: str) -> bool:
        """
        Update a user's password.

        Args:
            username: The username
            new_password: The new plain text password (will be hashed)

        Returns:
            True if password was updated, False if user not found
        """
        user = self.get_user(username)
        if not user:
            return False

        user.hashed_password = get_password_hash(new_password)
        user.token_version += 1
        self.save_config()
        return True

    def remove_user(self, username: str) -> bool:
        """
        Remove a user.

        Args:
            username: The username to remove

        Returns:
            True if user was removed, False if user not found
        """
        user = self.get_user(username)
        if not user:
            return False

        self.config.users.remove(user)
        self.save_config()
        return True

    def enable_auth(self):
        """Enable authentication"""
        self.config.enabled = True
        self.save_config()

    def disable_auth(self):
        """Disable authentication"""
        self.config.enabled = False
        self.save_config()

    def get_all_users(self) -> List[Dict[str, any]]:
        """
        Get all users (without password hashes).

        Returns:
            List of user dictionaries
        """
        return [
            {"username": user.username, "disabled": user.disabled}
            for user in self.config.users
        ]

    def get_jwt_secret(self) -> str:
        """
        Get the JWT secret key for token signing/verification.

        Returns:
            The JWT secret key
        """
        return self.config.jwt_secret

    def mark_setup_skipped(self):
        """Mark that the user explicitly skipped auth setup"""
        self.config.setup_skipped = True
        self.save_config()

    def is_setup_skipped(self) -> bool:
        """
        Check if auth setup was explicitly skipped.

        Returns:
            True if setup was skipped, False otherwise
        """
        return self.config.setup_skipped
