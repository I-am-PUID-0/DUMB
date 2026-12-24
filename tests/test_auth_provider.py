import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
import bcrypt
from fastapi import HTTPException

_previous_dependencies = sys.modules.get("utils.dependencies")
_dependencies = types.ModuleType("utils.dependencies")
_dependencies.get_logger = lambda: None
_dependencies.get_optional_current_user = lambda: None
sys.modules["utils.dependencies"] = _dependencies
try:
    from api.routers.auth import (
        AUTH_CONFIG,
        LoginRequest,
        OIDCProviderRequest,
        PasswordChangeRequest,
        _validate_new_password,
        _validate_oidc_provider,
        change_password,
        login,
    )
finally:
    if _previous_dependencies is None:
        sys.modules.pop("utils.dependencies", None)
    else:
        sys.modules["utils.dependencies"] = _previous_dependencies

from utils.auth_config import AuthConfigManager
from utils import auth as auth_utils
from utils.authelia_settings import (
    authelia_environment,
    bootstrap_user,
    ensure_oidc_client,
    render_configuration,
)
from scripts.reset_user_password import reset_password


class AuthProviderConfigTests(unittest.TestCase):
    def test_default_config_path_can_be_overridden_for_isolated_runtimes(self):
        with tempfile.TemporaryDirectory() as directory:
            configured_path = Path(directory, "auth", "users.json")
            with patch.dict(
                os.environ,
                {"DUMB_AUTH_CONFIG_PATH": str(configured_path)},
            ):
                manager = AuthConfigManager()

            self.assertEqual(manager.config_path, str(configured_path))
            self.assertTrue(configured_path.is_file())

    def test_explicit_config_path_wins_over_environment_override(self):
        with tempfile.TemporaryDirectory() as directory:
            explicit_path = Path(directory, "explicit", "users.json")
            environment_path = Path(directory, "environment", "users.json")
            with patch.dict(
                os.environ,
                {"DUMB_AUTH_CONFIG_PATH": str(environment_path)},
            ):
                manager = AuthConfigManager(str(explicit_path))

            self.assertEqual(manager.config_path, str(explicit_path))
            self.assertTrue(explicit_path.is_file())
            self.assertFalse(environment_path.exists())

    def test_legacy_config_defaults_to_local_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "users.json")
            path.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "users": [],
                        "jwt_secret": "test-secret",
                    }
                ),
                encoding="utf-8",
            )

            manager = AuthConfigManager(str(path))

            self.assertEqual(manager.get_auth_mode(), "local")
            self.assertTrue(manager.local_login_enabled())
            self.assertFalse(manager.oidc_login_enabled())

    def test_new_account_hash_is_argon2id_and_legacy_login_does_not_rewrite_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = AuthConfigManager(str(Path(directory, "users.json")))
            self.assertTrue(manager.add_user("alice", "correct horse battery staple"))
            manager.enable_auth()
            self.assertTrue(
                manager.config.users[0].hashed_password.startswith("$argon2id$")
            )

            legacy_hash = bcrypt.hashpw(b"legacy-password", bcrypt.gensalt()).decode(
                "ascii"
            )
            manager.config.users[0].hashed_password = legacy_hash
            manager.save_config()

            authenticated = manager.authenticate_user("alice", "legacy-password")

            self.assertIsNotNone(authenticated)
            self.assertEqual(manager.config.users[0].hashed_password, legacy_hash)

    def test_password_change_reauthenticates_local_password_in_hybrid_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = AuthConfigManager(str(Path(directory, "users.json")))
            manager.add_user("alice", "temporary-password")
            manager.update_auth_provider("hybrid", {"enabled": True})
            manager.enable_auth()

            request = PasswordChangeRequest(
                current_password="temporary-password",
                new_password="🔐" * 40,
            )
            old_local_token = types.SimpleNamespace(
                sub="alice", provider="local", token_version=0
            )
            self.assertTrue(manager.validate_token_principal(old_local_token))
            with patch("api.routers.auth.AUTH_CONFIG", manager):
                with self.assertRaises(HTTPException) as raised:
                    change_password(
                        request.model_copy(
                            update={"current_password": "incorrect-password"}
                        ),
                        current_user="alice",
                        logger=types.SimpleNamespace(info=lambda message: None),
                    )
                self.assertEqual(raised.exception.status_code, 401)
                self.assertTrue(
                    manager.config.users[0].hashed_password.startswith("$argon2id$")
                )

                result = change_password(
                    request,
                    current_user="alice",
                    logger=types.SimpleNamespace(info=lambda message: None),
                )

            self.assertEqual(result["message"], "Password updated successfully")
            self.assertTrue(
                manager.config.users[0].hashed_password.startswith("$argon2id$")
            )
            self.assertIsNotNone(manager.authenticate_user("alice", "🔐" * 40))
            self.assertFalse(manager.validate_token_principal(old_local_token))
            with patch.object(auth_utils, "_auth_config_manager", manager):
                new_token = auth_utils.create_token_pair(
                    "alice", token_version=manager.get_user("alice").token_version
                )
                decoded_new_token = auth_utils.decode_token(new_token.access_token)
            self.assertTrue(manager.validate_token_principal(decoded_new_token))

    def test_login_returns_retryable_status_when_password_kdf_is_busy(self):
        manager = types.SimpleNamespace(
            is_auth_enabled=lambda: True,
            local_login_enabled=lambda: True,
            authenticate_user=lambda username, password: (_ for _ in ()).throw(
                auth_utils.PasswordKDFCapacityError("busy")
            ),
        )
        logger = types.SimpleNamespace(warning=lambda message: None)

        with patch("api.routers.auth.AUTH_CONFIG", manager):
            with self.assertRaises(HTTPException) as raised:
                login(
                    LoginRequest(username="alice", password="correct-password"),
                    logger=logger,
                )

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.headers["Retry-After"], "1")

    def test_legacy_bcrypt_account_cannot_self_reset_via_ambiguous_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = AuthConfigManager(str(Path(directory, "users.json")))
            manager.add_user("alice", "temporary-password")
            manager.enable_auth()
            legacy_hash = bcrypt.hashpw(b"a" * 72, bcrypt.gensalt()).decode("ascii")
            manager.config.users[0].hashed_password = legacy_hash
            manager.save_config()

            request = PasswordChangeRequest(
                current_password="a" * 72 + "wrong suffix",
                new_password="attacker-selected password",
            )
            with patch("api.routers.auth.AUTH_CONFIG", manager):
                with self.assertRaises(HTTPException) as raised:
                    change_password(
                        request,
                        current_user="alice",
                        logger=types.SimpleNamespace(info=lambda message: None),
                    )

            self.assertEqual(raised.exception.status_code, 409)
            self.assertEqual(manager.config.users[0].hashed_password, legacy_hash)

    def test_local_shell_reset_can_replace_legacy_bcrypt_password(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = str(Path(directory, "users.json"))
            manager = AuthConfigManager(config_path)
            manager.add_user("alice", "temporary-password")
            manager.enable_auth()
            manager.config.users[0].hashed_password = bcrypt.hashpw(
                b"legacy-password", bcrypt.gensalt()
            ).decode("ascii")
            manager.save_config()

            reset_password("alice", "operator-selected new password", config_path)

            updated = AuthConfigManager(config_path)
            self.assertTrue(
                updated.config.users[0].hashed_password.startswith("$argon2id$")
            )
            self.assertIsNotNone(
                updated.authenticate_user("alice", "operator-selected new password")
            )
            self.assertFalse(
                updated.validate_token_principal(
                    types.SimpleNamespace(
                        sub="alice", provider="local", token_version=0
                    )
                )
            )

    def test_password_validation_uses_utf8_bytes_instead_of_bcrypt_character_limit(
        self,
    ):
        _validate_new_password("a" * 73)

        with self.assertRaises(HTTPException) as raised:
            _validate_new_password("🔐" * 1025)

        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("UTF-8 bytes", raised.exception.detail)

    def test_oidc_group_authorization_uses_token_claims(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = AuthConfigManager(str(Path(directory, "users.json")))
            manager.update_auth_provider(
                "hybrid",
                {
                    "enabled": True,
                    "allowed_groups": ["DUMB Admins"],
                },
            )

            allowed = types.SimpleNamespace(
                sub="alice", provider="oidc", groups=["dumb admins"]
            )
            denied = types.SimpleNamespace(
                sub="bob", provider="oidc", groups=["viewers"]
            )
            self.assertTrue(manager.validate_token_principal(allowed))
            self.assertFalse(manager.validate_token_principal(denied))

    def test_switching_provider_source_requires_a_new_client_secret(self):
        request = OIDCProviderRequest(
            mode="hybrid",
            source="custom_oidc",
            issuer_url="https://sso.example.com",
            client_id="dumb",
            redirect_uri="https://dumb.example.com/api/auth/oidc/callback",
        )
        with patch.object(
            AUTH_CONFIG,
            "get_oidc_config",
            return_value={
                "source": "managed",
                "client_secret": "existing-managed-secret",
            },
        ):
            with self.assertRaises(HTTPException) as raised:
                _validate_oidc_provider(request)

        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("client_secret", raised.exception.detail)

    def test_redirect_uri_requires_browser_facing_https_fqdn(self):
        for redirect_uri in (
            "http://localhost:3005/api/auth/oidc/callback",
            "https://127.0.0.1/api/auth/oidc/callback",
            "https://dumb/api/auth/oidc/callback",
            "https://dumb.example.com/api/auth/oidc/callback?next=/",
        ):
            with self.subTest(redirect_uri=redirect_uri):
                request = OIDCProviderRequest(
                    mode="hybrid",
                    source="custom_oidc",
                    issuer_url="https://sso.example.com",
                    client_id="dumb",
                    client_secret="test-client-secret",
                    redirect_uri=redirect_uri,
                )
                with patch.object(
                    AUTH_CONFIG,
                    "get_oidc_config",
                    return_value={"source": "custom_oidc"},
                ):
                    with self.assertRaises(HTTPException) as raised:
                        _validate_oidc_provider(request)

                self.assertEqual(raised.exception.status_code, 400)
                self.assertIn("HTTPS FQDN", raised.exception.detail)


class ManagedAutheliaConfigTests(unittest.TestCase):
    def test_initial_environment_does_not_enable_oidc_without_clients(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = authelia_environment({"config_dir": directory})

            self.assertNotIn(
                "AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET_FILE",
                environment,
            )

    def test_initial_config_omits_oidc_until_a_client_is_registered(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "utils.authelia_settings._private_jwk",
                return_value="test-private-jwk",
            ) as private_jwk:
                config_path = render_configuration(
                    {
                        "config_dir": directory,
                        "public_url": "https://auth.example.com",
                        "cookie_domain": "example.com",
                        "authorization_policy": "two_factor",
                        "notifier": {"type": "filesystem"},
                        "log_file": str(Path(directory, "authelia.log")),
                    },
                    {
                        "host": "127.0.0.1",
                        "port": 5432,
                        "user": "DUMB",
                        "password": "database-secret",
                    },
                )

            config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
            self.assertNotIn("identity_providers", config)
            private_jwk.assert_not_called()

    def test_rendered_config_uses_hashed_users_and_separate_client_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            bootstrap_user(
                directory,
                username="exampleadmin",
                password="example-authelia-password",
                display_name="Example Admin",
                email="admin@example.com",
                groups=["admins"],
            )
            client = ensure_oidc_client(
                directory,
                key="dumb",
                client_id="dumb",
                client_name="DUMB",
                redirect_uri="https://dumb.example.com/api/auth/oidc/callback",
            )
            with patch(
                "utils.authelia_settings._private_jwk",
                return_value="test-private-jwk",
            ):
                config_path = render_configuration(
                    {
                        "config_dir": directory,
                        "public_url": "https://auth.example.com",
                        "cookie_domain": "example.com",
                        "authorization_policy": "two_factor",
                        "notifier": {"type": "filesystem"},
                        "log_file": str(Path(directory, "authelia.log")),
                    },
                    {
                        "host": "127.0.0.1",
                        "port": 5432,
                        "user": "DUMB",
                        "password": "database-secret",
                    },
                )

            users_text = Path(directory, "users_database.yml").read_text(
                encoding="utf-8"
            )
            users_document = yaml.safe_load(users_text)
            config_text = Path(config_path).read_text(encoding="utf-8")
            config = yaml.safe_load(config_text)
            self.assertNotIn("example-authelia-password", users_text)
            authelia_hash = users_document["users"]["exampleadmin"]["password"]
            self.assertTrue(authelia_hash.startswith("$2b$"))
            self.assertTrue(
                bcrypt.checkpw(
                    b"example-authelia-password", authelia_hash.encode("ascii")
                )
            )
            self.assertNotIn(client["client_secret"], config_text)
            self.assertNotIn("database-secret", config_text)
            self.assertEqual(
                config["identity_providers"]["oidc"]["clients"][0]["client_id"],
                "dumb",
            )
            self.assertEqual(os.stat(config_path).st_mode & 0o777, 0o600)

    def test_oidc_environment_is_enabled_after_client_registration(self):
        with tempfile.TemporaryDirectory() as directory:
            ensure_oidc_client(
                directory,
                key="dumb",
                client_id="dumb",
                client_name="DUMB",
                redirect_uri="https://dumb.example.com/api/auth/oidc/callback",
            )

            environment = authelia_environment({"config_dir": directory})

            self.assertEqual(
                environment["AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET_FILE"],
                str(Path(directory, "secrets", "oidc-hmac")),
            )


if __name__ == "__main__":
    unittest.main()
