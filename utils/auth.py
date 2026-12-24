import os
from datetime import datetime, timedelta, timezone
from threading import BoundedSemaphore
from typing import List, Optional
import jwt
from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type
from pydantic import BaseModel, Field

# Workaround for passlib + bcrypt 5.x compatibility issue
# passlib tries to access bcrypt.__about__.__version__ which doesn't exist in bcrypt 5.x
try:
    import bcrypt

    if not hasattr(bcrypt, "__about__"):
        # Create a mock __about__ module with version info
        class MockAbout:
            __version__ = "5.0.0"

        bcrypt.__about__ = MockAbout()
except ImportError:
    pass

ARGON2ID_TIME_COST = 2
ARGON2ID_MEMORY_COST_KIB = 19_456
ARGON2ID_PARALLELISM = 1
ARGON2ID_HASH_LENGTH = 32
ARGON2ID_SALT_LENGTH = 16
ARGON2ID_MAX_TIME_COST = 3
ARGON2ID_MAX_MEMORY_COST_KIB = 32_768
ARGON2ID_MAX_CONCURRENT_OPERATIONS = 2
MAX_PASSWORD_BYTES = 4096
_argon2id_kdf_slots = BoundedSemaphore(ARGON2ID_MAX_CONCURRENT_OPERATIONS)


class PasswordKDFCapacityError(RuntimeError):
    """The process is already doing its safe maximum of Argon2id work."""


password_hasher = PasswordHasher(
    time_cost=ARGON2ID_TIME_COST,
    memory_cost=ARGON2ID_MEMORY_COST_KIB,
    parallelism=ARGON2ID_PARALLELISM,
    hash_len=ARGON2ID_HASH_LENGTH,
    salt_len=ARGON2ID_SALT_LENGTH,
    type=Type.ID,
)

# JWT Configuration
# Note: JWT_SECRET_KEY is loaded from the auth config file (users.json) and auto-generated on first run.
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
JWT_ACCESS_TOKEN_EXPIRE_MINUTES = int(
    os.getenv("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "60")
)
JWT_REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "30"))

# Global auth config manager for accessing JWT secret
# This is initialized lazily to avoid circular imports
_auth_config_manager = None


def _get_auth_config():
    """Get or initialize the global auth config manager"""
    global _auth_config_manager
    if _auth_config_manager is None:
        from utils.auth_config import AuthConfigManager

        _auth_config_manager = AuthConfigManager()
    return _auth_config_manager


def get_jwt_secret() -> str:
    """
    Get the JWT secret key from the config file.

    Returns:
        The JWT secret key (auto-generated and stored in users.json)
    """
    return _get_auth_config().get_jwt_secret()


class TokenPayload(BaseModel):
    """JWT token payload structure"""

    sub: str  # username
    exp: datetime
    type: str  # "access" or "refresh"
    provider: str = "local"
    groups: List[str] = Field(default_factory=list)
    token_version: int = 0


class TokenResponse(BaseModel):
    """Token response structure"""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"


def _local_token_version(username: str, provider: str) -> int:
    if provider != "local":
        return 0
    manager = _get_auth_config()
    get_user = getattr(manager, "get_user", None)
    user = get_user(username) if callable(get_user) else None
    return int(getattr(user, "token_version", 0) or 0)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify Argon2id hashes and legacy bcrypt hashes from users.json.

    Legacy bcrypt hashes retain their historical 72-byte behavior so existing
    users.json files remain usable. They are never upgraded during login because
    a bcrypt hash cannot reveal whether its original password had a discarded
    suffix.
    """
    if not isinstance(plain_password, str) or not isinstance(hashed_password, str):
        return False

    try:
        password_bytes = plain_password.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if len(password_bytes) > MAX_PASSWORD_BYTES:
        return False

    if hashed_password.startswith("$argon2id$"):
        try:
            parameters = extract_parameters(hashed_password)
        except (InvalidHashError, TypeError, ValueError):
            return False
        if (
            parameters.type != Type.ID
            or parameters.version != 19
            or not ARGON2ID_TIME_COST <= parameters.time_cost <= ARGON2ID_MAX_TIME_COST
            or not ARGON2ID_MEMORY_COST_KIB
            <= parameters.memory_cost
            <= ARGON2ID_MAX_MEMORY_COST_KIB
            or parameters.parallelism != ARGON2ID_PARALLELISM
            or parameters.hash_len != ARGON2ID_HASH_LENGTH
            or parameters.salt_len != ARGON2ID_SALT_LENGTH
        ):
            return False
        if not _argon2id_kdf_slots.acquire(blocking=False):
            raise PasswordKDFCapacityError("Password hashing capacity is busy")
        try:
            return password_hasher.verify(hashed_password, plain_password)
        except (InvalidHashError, VerificationError, TypeError, ValueError):
            return False
        finally:
            _argon2id_kdf_slots.release()

    if hashed_password.startswith(("$2a$", "$2b$", "$2y$")):
        import bcrypt as _bcrypt

        try:
            return _bcrypt.checkpw(password_bytes[:72], hashed_password.encode("ascii"))
        except (UnicodeEncodeError, TypeError, ValueError):
            return False

    return False


def get_password_hash(password: str) -> str:
    """Hash a DUMB local account password with Argon2id."""
    if not isinstance(password, str):
        raise TypeError("Password must be a string")
    try:
        password_bytes = password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Password must contain valid Unicode text") from exc
    if len(password_bytes) > MAX_PASSWORD_BYTES:
        raise ValueError("Password cannot exceed 4096 UTF-8 bytes")

    if not _argon2id_kdf_slots.acquire(blocking=False):
        raise PasswordKDFCapacityError("Password hashing capacity is busy")
    try:
        return password_hasher.hash(password)
    finally:
        _argon2id_kdf_slots.release()


def password_byte_length(password: str) -> int:
    """Return a password's UTF-8 length or reject invalid Unicode input."""
    if not isinstance(password, str):
        raise TypeError("Password must be a string")
    try:
        return len(password.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValueError("Password must contain valid Unicode text") from exc


def get_bcrypt_password_hash(password: str) -> str:
    """Create a standard bcrypt hash for applications that require bcrypt."""
    if not isinstance(password, str):
        raise TypeError("Password must be a string")
    try:
        password_bytes = password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Password must contain valid Unicode text") from exc
    if len(password_bytes) > 72:
        raise ValueError("Bcrypt passwords cannot exceed 72 UTF-8 bytes")

    import bcrypt as _bcrypt

    return _bcrypt.hashpw(password_bytes, _bcrypt.gensalt()).decode("ascii")


def create_access_token(
    username: str,
    expires_delta: Optional[timedelta] = None,
    provider: str = "local",
    groups: Optional[List[str]] = None,
    token_version: Optional[int] = None,
) -> str:
    """
    Create a JWT access token.

    Args:
        username: The username to encode in the token
        expires_delta: Optional custom expiration time

    Returns:
        The encoded JWT token
    """
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(
            minutes=JWT_ACCESS_TOKEN_EXPIRE_MINUTES
        )

    to_encode = {
        "sub": username,
        "exp": expire,
        "type": "access",
        "provider": provider,
        "groups": groups or [],
        "token_version": (
            _local_token_version(username, provider)
            if token_version is None
            else token_version
        ),
    }
    encoded_jwt = jwt.encode(to_encode, get_jwt_secret(), algorithm=JWT_ALGORITHM)
    return encoded_jwt


def create_refresh_token(
    username: str,
    expires_delta: Optional[timedelta] = None,
    provider: str = "local",
    groups: Optional[List[str]] = None,
    token_version: Optional[int] = None,
) -> str:
    """
    Create a JWT refresh token.

    Args:
        username: The username to encode in the token
        expires_delta: Optional custom expiration time

    Returns:
        The encoded JWT refresh token
    """
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        refresh_days = 1 if provider == "oidc" else JWT_REFRESH_TOKEN_EXPIRE_DAYS
        expire = datetime.now(timezone.utc) + timedelta(days=refresh_days)

    to_encode = {
        "sub": username,
        "exp": expire,
        "type": "refresh",
        "provider": provider,
        "groups": groups or [],
        "token_version": (
            _local_token_version(username, provider)
            if token_version is None
            else token_version
        ),
    }
    encoded_jwt = jwt.encode(to_encode, get_jwt_secret(), algorithm=JWT_ALGORITHM)
    return encoded_jwt


def decode_token(token: str) -> Optional[TokenPayload]:
    """
    Decode and validate a JWT token.

    Args:
        token: The JWT token to decode

    Returns:
        TokenPayload if valid, None if invalid or expired
    """
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        username: str = payload.get("sub")
        token_type: str = payload.get("type")
        token_version = payload.get("token_version", 0)

        if (
            username is None
            or token_type is None
            or not isinstance(token_version, int)
            or token_version < 0
        ):
            return None

        return TokenPayload(
            sub=username,
            exp=datetime.fromtimestamp(payload.get("exp"), tz=timezone.utc),
            type=token_type,
            provider=str(payload.get("provider") or "local"),
            groups=[
                str(group)
                for group in (payload.get("groups") or [])
                if isinstance(group, str)
            ],
            token_version=token_version,
        )
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


def create_token_pair(
    username: str,
    provider: str = "local",
    groups: Optional[List[str]] = None,
    token_version: Optional[int] = None,
) -> TokenResponse:
    """
    Create both access and refresh tokens for a user.

    Args:
        username: The username to create tokens for

    Returns:
        TokenResponse containing both access and refresh tokens
    """
    access_token = create_access_token(
        username,
        provider=provider,
        groups=groups or [],
        token_version=token_version,
    )
    refresh_token = create_refresh_token(
        username,
        provider=provider,
        groups=groups or [],
        token_version=token_version,
    )

    return TokenResponse(access_token=access_token, refresh_token=refresh_token)
