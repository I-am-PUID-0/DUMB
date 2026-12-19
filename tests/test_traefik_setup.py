import sys
import types
import unittest
import re


class _Logger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


class _ConfigManager:
    def __init__(self):
        self.config = {}

    def get(self, key, default=None):
        return self.config.get(key, default)


def _install_runtime_stubs():
    config_loader = types.ModuleType("utils.config_loader")
    config_loader.CONFIG_MANAGER = _ConfigManager()
    sys.modules["utils.config_loader"] = config_loader

    download = types.ModuleType("utils.download")
    download.Downloader = lambda *args, **kwargs: object()
    sys.modules["utils.download"] = download

    global_logger = types.ModuleType("utils.global_logger")
    global_logger.logger = _Logger()
    sys.modules["utils.global_logger"] = global_logger

    versions = types.ModuleType("utils.versions")
    versions.Versions = lambda *args, **kwargs: object()
    sys.modules["utils.versions"] = versions


_install_runtime_stubs()

sys.modules.pop("utils.traefik_setup", None)
from utils import traefik_setup


class TraefikSetupHelperTests(unittest.TestCase):
    def setUp(self):
        traefik_setup.CONFIG_MANAGER.config = {}

    def test_cleanuparr_embedded_routes_keep_the_native_base_for_every_request(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "cleanuparr": {
                "instances": {
                    "Library": {
                        "enabled": True,
                        "process_name": "Cleanuparr Library",
                        "port": 11011,
                    },
                    "Other": {
                        "enabled": True,
                        "process_name": "Cleanuparr Other",
                        "port": 11012,
                    },
                }
            }
        }
        services = [
            service
            for service in traefik_setup.build_ui_services()
            if service["config_key"] == "cleanuparr"
        ]
        self.assertEqual(len(services), 2)
        generated = traefik_setup.generate_traefik_config(services)["http"]

        def native_path(router, path):
            for name in router["middlewares"]:
                middleware = generated["middlewares"][name]
                if "stripPrefix" in middleware:
                    for prefix in middleware["stripPrefix"]["prefixes"]:
                        if path.startswith(prefix):
                            path = path[len(prefix) :] or "/"
                            break
                elif "replacePathRegex" in middleware:
                    rule = middleware["replacePathRegex"]
                    # Traefik uses Go/RE2; Python's accepted lookarounds must
                    # not let a generated, invalid Traefik rule pass this test.
                    self.assertNotIn("(?", rule["regex"])
                    path = re.sub(rule["regex"], rule["replacement"], path)
                elif "addPrefix" in middleware:
                    path = middleware["addPrefix"]["prefix"] + path
            return path

        requests = {
            "/": "/cleanuparr/",
            "/main-native.js": "/cleanuparr/main-native.js",
            "/styles-native.css": "/cleanuparr/styles-native.css",
            "/api/auth/status": "/cleanuparr/api/auth/status",
            "/api/auth/login": "/cleanuparr/api/auth/login",
            "/api/hubs/app": "/cleanuparr/api/hubs/app",
            "/cleanuparr/api/auth/status": "/cleanuparr/api/auth/status",
            "/cleanuparr": "/cleanuparr/",
            "/cleanuparrish/main.js": "/cleanuparr/cleanuparrish/main.js",
        }
        for service in services:
            name = traefik_setup._sanitize_service_name(service["name"])
            router = generated["routers"][name + "_router"]
            self.assertEqual(
                generated["services"][name + "_service"]["loadBalancer"]["servers"],
                [{"url": "http://127.0.0.1:" + str(service["port"])}],
            )
            for path, expected in requests.items():
                with self.subTest(service=name, path=path):
                    self.assertEqual(
                        native_path(router, "/service/ui/" + name + path), expected
                    )

    def test_native_infinidysk_metadata_preserves_direct_url_and_native_csp(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "infinidysk": {
                "enabled": True,
                "runtime_generation": "2",
                "frontend_port": 3333,
                "direct_url": "https://infinidysk.example.com/",
            }
        }
        service = traefik_setup._resolve_ui_service(
            {"name": "InfiniDysk", "config_key": "infinidysk"}
        )[0]
        self.assertEqual(service["runtime_generation"], "2")
        self.assertEqual(service["embedded_ui_protocol"], 1)
        self.assertEqual(service["direct_url"], "https://infinidysk.example.com/")
        generated = traefik_setup.generate_traefik_config([service])
        middlewares = generated["http"]["routers"]["infinidysk_router"]["middlewares"]
        self.assertNotIn("ui_frame_headers", middlewares)
        self.assertIn("infinidysk_strip", middlewares)

    def test_legacy_infinidysk_keeps_existing_frame_headers(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "infinidysk": {"enabled": True, "frontend_port": 3333}
        }
        service = traefik_setup._resolve_ui_service(
            {"name": "InfiniDysk", "config_key": "infinidysk"}
        )[0]
        self.assertEqual(service["runtime_generation"], "1")
        self.assertNotIn("embedded_ui_protocol", service)
        generated = traefik_setup.generate_traefik_config([service])
        self.assertIn(
            "ui_frame_headers",
            generated["http"]["routers"]["infinidysk_router"]["middlewares"],
        )

    def test_normalize_version_adds_v_prefix_and_lowercases(self):
        self.assertEqual(traefik_setup._normalize_version("3.3.6"), "v3.3.6")
        self.assertEqual(traefik_setup._normalize_version(" V3.3.6 "), "v3.3.6")
        self.assertIsNone(traefik_setup._normalize_version("  "))
        self.assertIsNone(traefik_setup._normalize_version(None))

    def test_parse_entrypoint_port_uses_trailing_port_or_fallback(self):
        self.assertEqual(traefik_setup._parse_entrypoint_port(":18080", 80), 18080)
        self.assertEqual(
            traefik_setup._parse_entrypoint_port("127.0.0.1:19090", 80), 19090
        )
        self.assertEqual(traefik_setup._parse_entrypoint_port("web", 80), 80)
        self.assertEqual(traefik_setup._parse_entrypoint_port(":bad", 80), 80)

    def test_synchronize_web_port_updates_entrypoint_after_port_reservation(self):
        config = {
            "port": 18082,
            "entrypoints": {
                "web": {
                    "address": ":18080",
                    "http": {"encodedCharacters": {"allowEncodedSlash": False}},
                }
            },
        }

        port, changed = traefik_setup.synchronize_traefik_web_port(config)

        self.assertEqual(port, 18082)
        self.assertTrue(changed)
        self.assertEqual(config["entrypoints"]["web"]["address"], ":18082")
        self.assertFalse(
            config["entrypoints"]["web"]["http"]["encodedCharacters"][
                "allowEncodedSlash"
            ]
        )

    def test_synchronize_web_port_preserves_bound_host(self):
        config = {
            "port": 19090,
            "entrypoints": {"web": {"address": "127.0.0.1:18080"}},
        }

        port, changed = traefik_setup.synchronize_traefik_web_port(config)

        self.assertEqual(port, 19090)
        self.assertTrue(changed)
        self.assertEqual(config["entrypoints"]["web"]["address"], "127.0.0.1:19090")

    def test_proxy_url_uses_reassigned_web_port_and_loopback_for_wildcard(self):
        config = {
            "port": 18082,
            "entrypoints": {"web": {"address": ":18080"}},
        }

        result = traefik_setup.get_traefik_proxy_url(config)

        self.assertEqual(result, "http://127.0.0.1:18082")
        self.assertEqual(config["entrypoints"]["web"]["address"], ":18082")

    def test_proxy_url_preserves_explicit_ipv6_bind_host(self):
        config = {
            "port": 19090,
            "entrypoints": {"web": {"address": "[::1]:19090"}},
        }

        self.assertEqual(
            traefik_setup.get_traefik_proxy_url(config),
            "http://[::1]:19090",
        )

    def test_prepare_entrypoints_allows_only_encoded_slashes_by_default(self):
        configured = {"web": {"address": ":18080"}}

        result = traefik_setup._prepare_entrypoints(configured)

        self.assertEqual(
            result["web"]["http"]["encodedCharacters"],
            {"allowEncodedSlash": True},
        )
        self.assertNotIn("http", configured["web"])

    def test_prepare_entrypoints_preserves_explicit_encoded_slash_hardening(self):
        result = traefik_setup._prepare_entrypoints(
            {
                "web": {
                    "address": ":18080",
                    "http": {"encodedCharacters": {"allowEncodedSlash": False}},
                }
            }
        )

        self.assertFalse(
            result["web"]["http"]["encodedCharacters"]["allowEncodedSlash"]
        )

    def test_resolve_traefik_service_uses_dashboard_api_port(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "traefik": {"entrypoints": {"web": {"address": ":18080"}}}
        }

        services = traefik_setup._resolve_ui_service(
            {
                "name": "traefik",
                "config_key": "traefik",
                "path": "/dashboard/",
                "path_prefix": "/dashboard",
                "internal_service": "api@internal",
            }
        )

        self.assertEqual(services[0]["port"], 18081)
        self.assertEqual(services[0]["internal_service"], "api@internal")

    def test_resolve_dumb_subkey_service_normalizes_wildcard_host(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "dumb": {
                "api_service": {
                    "enabled": True,
                    "host": "0.0.0.0",
                    "port": 8000,
                    "process_name": "DUMB API",
                }
            }
        }

        services = traefik_setup._resolve_ui_service(
            {"name": "dumb_api_service", "config_key": "dumb", "subkey": "api_service"}
        )

        self.assertEqual(services[0]["host"], "127.0.0.1")
        self.assertEqual(services[0]["process_name"], "DUMB API")

    def test_resolve_multi_instance_service_returns_only_enabled_instances(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "sonarr": {
                "host": "0.0.0.0",
                "instances": {
                    "main": {
                        "enabled": True,
                        "port": 8989,
                        "process_name": "Sonarr Main",
                    },
                    "disabled": {
                        "enabled": False,
                        "port": 8990,
                        "process_name": "Sonarr Disabled",
                    },
                },
            }
        }

        services = traefik_setup._resolve_ui_service(
            {"name": "sonarr", "config_key": "sonarr"}
        )

        self.assertEqual(len(services), 1)
        self.assertEqual(services[0]["name"], "Sonarr Main")
        self.assertEqual(services[0]["host"], "127.0.0.1")
        self.assertEqual(services[0]["port"], 8989)

    def test_build_ui_services_includes_enabled_authelia_portal(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "authelia": {
                "enabled": True,
                "host": "0.0.0.0",
                "port": 9091,
                "process_name": "Authelia",
                "public_url": "https://auth.example.com",
            }
        }

        services = traefik_setup.build_ui_services()

        authelia = next(
            service for service in services if service["config_key"] == "authelia"
        )
        self.assertEqual(authelia["name"], "authelia")
        self.assertEqual(authelia["process_name"], "Authelia")
        self.assertEqual(authelia["host"], "127.0.0.1")
        self.assertEqual(authelia["port"], 9091)
        self.assertEqual(authelia["public_url"], "https://auth.example.com")

        generated = traefik_setup.generate_traefik_config([authelia])
        self.assertEqual(
            generated["http"]["middlewares"]["authelia_public_origin"],
            {
                "headers": {
                    "customRequestHeaders": {
                        "X-Forwarded-Host": "auth.example.com",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Ssl": "on",
                    }
                }
            },
        )
        self.assertEqual(
            generated["http"]["routers"]["authelia_router"]["middlewares"],
            ["authelia_strip", "authelia_public_origin", "ui_frame_headers"],
        )

    def test_authelia_embedded_route_ignores_unsafe_public_origin(self):
        generated = traefik_setup.generate_traefik_config(
            [
                {
                    "name": "authelia",
                    "config_key": "authelia",
                    "host": "127.0.0.1",
                    "port": 9091,
                    "public_url": "http://localhost:9091",
                }
            ]
        )

        self.assertNotIn("authelia_public_origin", generated["http"]["middlewares"])

    def test_navidrome_and_kavita_use_re2_compatible_baseurl_subpaths(self):
        traefik_setup.CONFIG_MANAGER.config = {
            "navidrome": {
                "enabled": True,
                "process_name": "Navidrome",
                "port": 4533,
            },
            "kavita": {
                "enabled": True,
                "process_name": "Kavita",
                "port": 5000,
            },
        }

        services = traefik_setup.build_ui_services()
        generated = traefik_setup.generate_traefik_config(services)["http"]

        for config_key, prefix, port in (
            ("navidrome", "/navidrome", 4533),
            ("kavita", "/kavita", 5000),
        ):
            with self.subTest(service=config_key):
                service = next(
                    item for item in services if item["config_key"] == config_key
                )
                name = traefik_setup._sanitize_service_name(service["name"])
                self.assertEqual(service["port"], port)
                route = generated["routers"][name + "_router"]
                self.assertEqual(
                    route["rule"],
                    f"Path(`/service/ui/{name}`) || PathPrefix(`/service/ui/{name}/`)",
                )
                middlewares = generated["middlewares"]
                native_base = middlewares[name + "_native_base"][
                    "replacePathRegex"
                ]
                self.assertEqual(native_base["replacement"], "/")
                self.assertNotIn("(?", native_base["regex"])
                self.assertEqual(
                    middlewares[name + "_prefix"]["addPrefix"]["prefix"],
                    prefix,
                )


if __name__ == "__main__":
    unittest.main()
