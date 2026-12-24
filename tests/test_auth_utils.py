import importlib
import types
import unittest
from datetime import datetime, timedelta, timezone

try:
    auth = importlib.import_module("utils.auth")
except ImportError:  # pragma: no cover - host fallback; CI/devcontainer installs deps
    auth = None


@unittest.skipIf(auth is None, "auth dependencies are not installed")
class AuthUtilityTests(unittest.TestCase):
    def setUp(self):
        self.original_auth_config = auth._auth_config_manager
        auth._auth_config_manager = types.SimpleNamespace(
            get_jwt_secret=lambda: "test-secret-with-at-least-32-bytes"
        )

    def tearDown(self):
        auth._auth_config_manager = self.original_auth_config

    def test_create_and_decode_access_token(self):
        token = auth.create_access_token("alice", expires_delta=timedelta(minutes=5))

        payload = auth.decode_token(token)

        self.assertIsNotNone(payload)
        self.assertEqual(payload.sub, "alice")
        self.assertEqual(payload.type, "access")
        self.assertEqual(payload.token_version, 0)
        self.assertGreater(payload.exp, datetime.now(timezone.utc))

    def test_create_and_decode_refresh_token(self):
        token = auth.create_refresh_token("alice", expires_delta=timedelta(days=1))

        payload = auth.decode_token(token)

        self.assertIsNotNone(payload)
        self.assertEqual(payload.sub, "alice")
        self.assertEqual(payload.type, "refresh")
        self.assertEqual(payload.token_version, 0)

    def test_decode_token_rejects_expired_token(self):
        token = auth.create_access_token("alice", expires_delta=timedelta(seconds=-1))

        self.assertIsNone(auth.decode_token(token))

    def test_decode_token_rejects_invalid_token(self):
        self.assertIsNone(auth.decode_token("not-a-valid-token"))

    def test_create_token_pair_returns_bearer_pair(self):
        pair = auth.create_token_pair("alice")

        self.assertEqual(pair.token_type, "bearer")
        self.assertEqual(auth.decode_token(pair.access_token).type, "access")
        self.assertEqual(auth.decode_token(pair.refresh_token).type, "refresh")

    def test_oidc_token_pair_retains_provider_and_groups(self):
        pair = auth.create_token_pair(
            "alice@example.com", provider="oidc", groups=["admins", "operators"]
        )

        access = auth.decode_token(pair.access_token)
        refresh = auth.decode_token(pair.refresh_token)
        self.assertEqual(access.provider, "oidc")
        self.assertEqual(access.groups, ["admins", "operators"])
        self.assertEqual(refresh.provider, "oidc")

    def test_password_hash_verifies_correct_password_only(self):
        hashed = auth.get_password_hash("correct horse battery staple")

        self.assertTrue(hashed.startswith("$argon2id$"))
        self.assertTrue(auth.verify_password("correct horse battery staple", hashed))
        self.assertFalse(auth.verify_password("wrong horse battery staple", hashed))

    def test_argon2id_distinguishes_unicode_passwords_longer_than_bcrypt_limit(self):
        password = "é" * 40
        different_password = "é" * 36 + "different suffix"
        hashed = auth.get_password_hash(password)

        self.assertTrue(auth.verify_password(password, hashed))
        self.assertFalse(auth.verify_password(different_password, hashed))

    def test_password_hash_rejects_input_over_the_safety_limit(self):
        with self.assertRaisesRegex(ValueError, "4096 UTF-8 bytes"):
            auth.get_password_hash("é" * 2049)

    def test_legacy_bcrypt_hash_keeps_historical_verification_behavior(self):
        import bcrypt

        prefix = b"a" * 72
        hashed = bcrypt.hashpw(prefix, bcrypt.gensalt()).decode("ascii")

        self.assertTrue(auth.verify_password("a" * 72 + "first suffix", hashed))
        self.assertTrue(auth.verify_password("a" * 72 + "other suffix", hashed))
        self.assertFalse(auth.verify_password("a" * 71 + "b", hashed))

    def test_argon2id_rejects_unexpected_parameters_before_verification(self):
        hashed = auth.get_password_hash("safe test password")
        unexpected_cost = hashed.replace("m=19456,t=2,p=1", "m=65536,t=2,p=1")

        self.assertFalse(auth.verify_password("safe test password", unexpected_cost))

    def test_argon2id_accepts_a_bounded_stronger_parameter_set(self):
        from argon2 import PasswordHasher
        from argon2.low_level import Type

        stronger_hasher = PasswordHasher(
            time_cost=3,
            memory_cost=32_768,
            parallelism=1,
            hash_len=32,
            salt_len=16,
            type=Type.ID,
        )
        hashed = stronger_hasher.hash("safe test password")

        self.assertTrue(auth.verify_password("safe test password", hashed))

    def test_argon2id_verification_caps_concurrent_memory_hard_work(self):
        hashed = auth.get_password_hash("safe test password")
        slots = auth._argon2id_kdf_slots
        acquired = [slots.acquire(blocking=False) for _ in range(2)]
        try:
            self.assertEqual(acquired, [True, True])
            with self.assertRaises(auth.PasswordKDFCapacityError):
                auth.verify_password("safe test password", hashed)
            with self.assertRaises(auth.PasswordKDFCapacityError):
                auth.get_password_hash("another safe password")
        finally:
            for slot_acquired in acquired:
                if slot_acquired:
                    slots.release()

    def test_application_bcrypt_hash_helper_enforces_bcrypt_limit(self):
        import bcrypt

        hashed = auth.get_bcrypt_password_hash("authelia password")

        self.assertTrue(hashed.startswith("$2b$"))
        self.assertTrue(bcrypt.checkpw(b"authelia password", hashed.encode("ascii")))
        with self.assertRaisesRegex(ValueError, "72 UTF-8 bytes"):
            auth.get_bcrypt_password_hash("é" * 37)


if __name__ == "__main__":
    unittest.main()
