import os, shutil, copy, time, tempfile, json, re
from json import load, dump, JSONDecodeError
from jsonschema import validate, ValidationError
from dotenv import load_dotenv, find_dotenv
from collections import OrderedDict
from utils.frontend_source import canonical_frontend_repository
from utils.release_selection import normalize_release_selectors
from utils.infinidysk_release_controls import normalize_config
from utils.runtime_paths import default_config_file, default_schema_file
from utils.service_identity import INFINIDYSK_KEY, INFINIDYSK_LEGACY_KEY

DEFAULT_CONFIG_PATH = default_config_file()
DEFAULT_SCHEMA_PATH = default_schema_file()


def _resolve_existing_path(primary_path, fallback_path):
    if primary_path and os.path.exists(primary_path):
        return primary_path
    return fallback_path


class ConfigManager:
    def __init__(
        self,
        file_path="/config/dumb_config.json",
        schema_path=None,
    ):
        default_config_path = DEFAULT_CONFIG_PATH
        schema_path = _resolve_existing_path(schema_path, DEFAULT_SCHEMA_PATH)

        if not os.path.exists(file_path):
            file_parent = os.path.dirname(os.path.abspath(file_path))
            if os.path.isdir(file_parent):
                shutil.copyfile(default_config_path, file_path)
            elif file_path == "/config/dumb_config.json":
                file_path = default_config_path

        load_dotenv(find_dotenv("/config/.env"))

        self.file_path = os.path.abspath(file_path)
        self.schema_path = os.path.abspath(schema_path)
        self.default_config_path = os.path.abspath(default_config_path)

        self._legacy_infinidysk_identity = False

        if not os.path.exists(self.file_path):
            raise FileNotFoundError(f"Config file not found: {self.file_path}")
        if not os.path.exists(self.schema_path):
            raise FileNotFoundError(f"Schema file not found: {self.schema_path}")

        self.update_config_with_defaults()
        # self.update_config_with_top_level_defaults()
        self.schema = self._load_schema()
        self.config = self._load_and_validate_config()
        if "kometa" in self.config:
            from utils.kometa_settings import validate_kometa_instances

            validate_kometa_instances(self.config["kometa"]["instances"])

    @staticmethod
    def _map_infinidysk_identity(config, target_key):
        if not isinstance(config, dict):
            return config
        has_canonical = INFINIDYSK_KEY in config
        has_legacy = INFINIDYSK_LEGACY_KEY in config
        if has_canonical and has_legacy:
            raise ValueError(
                "Configuration contains both 'infinidysk' and 'nzbdav'. "
                "DUMB will not guess which service owns the existing data. "
                "Remove one entry or restore the last known-good configuration."
            )
        source_key = (
            INFINIDYSK_LEGACY_KEY if target_key == INFINIDYSK_KEY else INFINIDYSK_KEY
        )
        if source_key not in config or target_key in config:
            return config
        mapped = OrderedDict()
        for key, value in config.items():
            mapped[target_key if key == source_key else key] = value
        return mapped

    @staticmethod
    def _map_infinidysk_tokens(value, target, _top_level=True):
        if isinstance(value, dict):
            mapped = copy.deepcopy(value)
            for key, child in mapped.items():
                if _top_level and str(key).lower() == "zurg":
                    mapped[key] = copy.deepcopy(child)
                elif key in {"core_service", "key_type"} and isinstance(child, str):
                    mapped[key] = ",".join(
                        (
                            target
                            if part.strip().lower() in {"nzbdav", "infinidysk"}
                            else part
                        )
                        for part in child.split(",")
                    )
                elif key == "core_services" and isinstance(child, list):
                    mapped[key] = [
                        (
                            ",".join(
                                (
                                    target
                                    if part.strip().lower() in {"nzbdav", "infinidysk"}
                                    else part
                                )
                                for part in item.split(",")
                            )
                            if isinstance(item, str)
                            else item
                        )
                        for item in child
                    ]
                else:
                    mapped[key] = ConfigManager._map_infinidysk_tokens(
                        child, target, False
                    )
            return mapped
        if isinstance(value, list):
            return [
                ConfigManager._map_infinidysk_tokens(item, target, False)
                for item in value
            ]
        return value

    def _canonicalize_runtime_config(self, config):
        mapped = self._map_infinidysk_identity(config, INFINIDYSK_KEY)
        mapped = self._map_infinidysk_tokens(mapped, INFINIDYSK_KEY)
        kometa = mapped.get("kometa")
        if isinstance(kometa, dict) and "instances" not in kometa:
            mapped["kometa"] = {"instances": {"Default": kometa}}
        return normalize_release_selectors(normalize_config(mapped))

    def _serialize_config_for_disk(self, config):
        serialized = copy.deepcopy(config)
        normalize_config(serialized)
        normalize_release_selectors(serialized)
        if self._legacy_infinidysk_identity:
            serialized = self._map_infinidysk_tokens(serialized, INFINIDYSK_LEGACY_KEY)
            serialized = self._map_infinidysk_identity(
                serialized, INFINIDYSK_LEGACY_KEY
            )
        return serialized

    def uses_legacy_infinidysk_identity(self):
        return bool(self._legacy_infinidysk_identity)

    def adopt_infinidysk_identity(self):
        self._legacy_infinidysk_identity = False

    def restore_legacy_infinidysk_identity(self):
        self._legacy_infinidysk_identity = True

    def _atomic_write(self, data):
        """Write config atomically to prevent corruption on crash or kill signal.

        Writes to a temp file in the same directory, then calls os.replace()
        which maps to a single rename(2) syscall that cannot be interrupted.
        The previous file remains intact until the rename succeeds.

        Preserves the original file's mode and ownership (when permitted) so
        permissions don't silently degrade to mkstemp's default 0o600 over time.
        """
        dir_name = os.path.dirname(self.file_path)
        fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            try:
                st = os.stat(self.file_path)
                os.fchmod(fd, st.st_mode & 0o777)
                if hasattr(os, "fchown"):
                    os.fchown(fd, st.st_uid, st.st_gid)
            except OSError:
                pass
            with os.fdopen(fd, "w") as tmp_file:
                dump(self._serialize_config_for_disk(data), tmp_file, indent=4)
            os.replace(tmp_path, self.file_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _load_schema(self):
        with open(self.schema_path, "r") as schema_file:
            return load(schema_file)

    def _load_config(self):
        try:
            with open(self.file_path, "r") as config_file:
                return load(config_file)
        except JSONDecodeError as e:
            raise ValueError(
                f"JSON syntax error in {self.file_path}: {e.msg} at line {e.lineno}, column {e.colno}"
            )

    def _prune_extraneous_keys(self, config, reference):
        if not isinstance(config, dict) or not isinstance(reference, dict):
            return config
        if reference == {}:
            return config
        pruned = OrderedDict()

        for key, ref_val in reference.items():
            if key == "instances" and isinstance(ref_val, dict):
                default_template = next(iter(ref_val.values()))
                instances = config.get("instances", {})
                pruned_instances = OrderedDict()

                for inst_name, inst_cfg in instances.items():
                    pruned_instances[inst_name] = self._prune_extraneous_keys(
                        inst_cfg, default_template
                    )

                pruned["instances"] = pruned_instances
                continue

            # Service environment blocks are intentionally open-ended. Setup
            # code generates runtime secrets and operators may add supported
            # upstream variables that are not part of the default template.
            # Recursively pruning env against the defaults deletes those values
            # on the next ConfigManager initialization.
            if key == "env" and isinstance(config.get(key), dict):
                pruned[key] = copy.deepcopy(config[key])
                continue

            if key in config:
                cfg_val = config[key]
                if isinstance(cfg_val, dict) and isinstance(ref_val, dict):
                    pruned[key] = self._prune_extraneous_keys(cfg_val, ref_val)
                else:
                    pruned[key] = cfg_val

        return pruned

    def update_config_with_top_level_defaults(self):
        try:
            with open(self.default_config_path, "r") as default_file:
                default_config = load(default_file, object_pairs_hook=OrderedDict)

            existing_config = self._load_config()
            updated_config = OrderedDict()
            updated = False

            for key in default_config:
                if key in existing_config and existing_config[key]:
                    updated_config[key] = existing_config[key]
                else:
                    updated_config[key] = default_config[key]
                    updated = True

            for key in existing_config:
                if key not in updated_config:
                    updated_config[key] = existing_config[key]

            if updated:
                self._atomic_write(updated_config)
        except Exception as e:
            raise ValueError(f"Error during update_config_with_top_level_defaults: {e}")

    def update_config_with_defaults(self):
        try:
            with open(self.default_config_path, "r") as default_file:
                default_config = load(default_file, object_pairs_hook=OrderedDict)

            existing_config = self._load_config()
            if (
                INFINIDYSK_KEY in existing_config
                and INFINIDYSK_LEGACY_KEY in existing_config
            ):
                self._map_infinidysk_identity(existing_config, INFINIDYSK_KEY)
            self._legacy_infinidysk_identity = (
                INFINIDYSK_LEGACY_KEY in existing_config
                and INFINIDYSK_KEY not in existing_config
            )
            existing_disk_config = copy.deepcopy(existing_config)
            existing_config = self._canonicalize_runtime_config(existing_config)
            bazarr_config_migrated = False
            mediastorm_process_name_migrated = False
            nzbdav_repository_migrated = False
            clyde_repository_migrated = False

            # GitHub renamed the same repository. Keep all runtime identities,
            # release selectors and native data intact; custom forks stay put.
            dumb = existing_config.get("dumb")
            frontend = dumb.get("frontend") if isinstance(dumb, dict) else None
            if isinstance(frontend, dict):
                owner = str(frontend.get("repo_owner") or "").strip()
                name = str(frontend.get("repo_name") or "dmbdb").strip()
                repo = f"{owner}/{name}"
                canonical = canonical_frontend_repository(repo)
                if canonical != repo:
                    frontend["repo_owner"] = canonical.split("/", 1)[0]

                # A commit takes precedence over branch/release selection. Do
                # not inject the upstream pin into an older selected source.
                defaults = default_config.get("dumb", {}).get("frontend", {})
                if "commit_sha" not in frontend and (
                    frontend.get("branch_enabled")
                    or frontend.get("release_version_enabled")
                    or any(
                        key in frontend
                        and str(frontend[key]).strip().casefold()
                        != str(defaults.get(key)).strip().casefold()
                        for key in ("repo_owner", "repo_name")
                    )
                ):
                    frontend["commit_sha"] = ""

            cli_cfg = existing_config.get("cli_debrid")
            if (
                isinstance(cli_cfg, dict)
                and str(cli_cfg.get("repo_owner") or "").strip().casefold() == "godver3"
                and str(cli_cfg.get("repo_name") or "").strip().casefold()
                == "cli_debrid"
            ):
                cli_cfg["repo_name"] = "clyde"
                clyde_repository_migrated = True

            # Bazarr treats --config as its data root and stores the YAML file
            # in a nested config directory. Correct DUMB's former default so
            # existing installations expose the real path through /api/config.
            bazarr_cfg = existing_config.get("bazarr")
            if (
                isinstance(bazarr_cfg, dict)
                and bazarr_cfg.get("config_file") == "/bazarr/data/config.yaml"
            ):
                bazarr_cfg["config_file"] = "/bazarr/data/config/config.yaml"
                bazarr_config_migrated = True

            mediastorm_cfg = existing_config.get("mediastorm")
            if (
                isinstance(mediastorm_cfg, dict)
                and str(mediastorm_cfg.get("process_name") or "").casefold()
                == "mediastorm"
                and mediastorm_cfg.get("process_name") != "mediastorm"
            ):
                mediastorm_cfg["process_name"] = "mediastorm"
                mediastorm_process_name_migrated = True

            # Follow the NzbDAV project's maintained repository transitions.
            # Only exact former DUMB defaults migrate automatically; every
            # intentional custom owner/repository remains untouched.
            nzbdav_cfg = existing_config.get(INFINIDYSK_KEY)
            nzbdav_repository = (
                (
                    str(nzbdav_cfg.get("repo_owner") or "").strip().casefold(),
                    str(nzbdav_cfg.get("repo_name") or "").strip().casefold(),
                )
                if isinstance(nzbdav_cfg, dict)
                else ("", "")
            )
            if isinstance(nzbdav_cfg, dict) and nzbdav_repository in {
                ("nzbdav-dev", "nzbdav"),
                ("nzbdav", "nzbdav"),
            }:
                nzbdav_cfg["repo_owner"] = "infinidysk"
                nzbdav_cfg["repo_name"] = "infinidysk"
                nzbdav_repository_migrated = True

            # Migrate legacy Decypharr embedded toggle to mount_type before merge/prune
            dec_cfg = existing_config.get("decypharr")
            if isinstance(dec_cfg, dict):
                mount_type_val = str(dec_cfg.get("mount_type", "") or "").strip()
                if not mount_type_val and "use_embedded_rclone" in dec_cfg:
                    dec_cfg["mount_type"] = (
                        "rclone"
                        if dec_cfg.get("use_embedded_rclone")
                        else "external_rclone"
                    )
                if "use_embedded_rclone" in dec_cfg:
                    del dec_cfg["use_embedded_rclone"]
                existing_config["decypharr"] = dec_cfg

                # If mount_type is still empty on existing configs, don't inject defaults
                if not str(dec_cfg.get("mount_type", "") or "").strip():
                    if isinstance(default_config.get("decypharr"), dict):
                        default_config["decypharr"].pop("mount_type", None)
                        default_config["decypharr"].pop("dfs", None)

            # PostgreSQL is an explicit opt-in for Arr services. Existing
            # SQLite-backed instances must not silently switch databases just
            # because new option keys were introduced.
            for arr_key in ("sonarr", "radarr", "lidarr", "prowlarr", "whisparr"):
                arr_cfg = existing_config.get(arr_key)
                instances = (
                    arr_cfg.get("instances", {}) if isinstance(arr_cfg, dict) else {}
                )
                if not isinstance(instances, dict):
                    continue
                for inst_cfg in instances.values():
                    if (
                        isinstance(inst_cfg, dict)
                        and "postgres_enabled" not in inst_cfg
                    ):
                        inst_cfg["postgres_enabled"] = False

            # Routing belongs to a helper instance. Older defaults put the key
            # on its family, causing accepted instance choices to be pruned.
            # Only migrate an unambiguous single-instance legacy assignment;
            # keep explicit per-instance choices (including []) unchanged.
            for helper_key in ("neutarr", "profilarr"):
                helper = existing_config.get(helper_key) or {}
                legacy_targets = helper.get("arr_instances")
                helper_instances = helper.get("instances") or {}
                if isinstance(legacy_targets, list) and len(helper_instances) == 1:
                    instance = next(iter(helper_instances.values()))
                    if (
                        isinstance(instance, dict)
                        and instance.get("arr_instances") is None
                    ):
                        instance["arr_instances"] = copy.deepcopy(legacy_targets)

            merged_config = self._merge_configs(
                copy.deepcopy(existing_config), default_config
            )

            pruned_config = self._prune_extraneous_keys(merged_config, default_config)

            if (
                self._serialize_config_for_disk(pruned_config) != existing_disk_config
                or bazarr_config_migrated
                or mediastorm_process_name_migrated
                or nzbdav_repository_migrated
                or clyde_repository_migrated
            ):
                backup_path = self.file_path + ".bak"
                shutil.copyfile(self.file_path, backup_path)
                self._atomic_write(pruned_config)

            self.config = pruned_config
        except Exception as e:
            raise ValueError(f"Error during update_config_with_defaults: {e}")

    def _merge_configs(self, existing, default):
        if not isinstance(existing, dict) or not isinstance(default, dict):
            return existing

        merged = OrderedDict()

        for key, default_value in default.items():
            if key == "instances" and isinstance(default_value, dict):
                existing_instances = existing.get("instances", {})
                merged_instances = OrderedDict()
                default_template = next(iter(default_value.values()))

                if existing_instances:
                    for instance_name, instance_value in existing_instances.items():
                        merged_instances[instance_name] = self._merge_configs(
                            instance_value, default_template
                        )
                else:
                    merged_instances = default_value

                merged["instances"] = merged_instances
                continue

            if key in existing:
                existing_value = existing[key]
                if isinstance(existing_value, dict) and isinstance(default_value, dict):
                    merged[key] = self._merge_configs(existing_value, default_value)
                else:
                    merged[key] = existing_value
            else:
                merged[key] = default_value

        for key, existing_value in existing.items():
            if key not in merged:
                merged[key] = existing_value

        return merged

    def _load_and_validate_config(self):
        config = self._canonicalize_runtime_config(self._load_config())
        try:
            validate(instance=config, schema=self.schema)
        except ValidationError as e:
            error_path = (
                " -> ".join(map(str, e.absolute_path)) if e.absolute_path else "root"
            )
            raise ValueError(
                f"Configuration validation error at '{error_path}': {e.message}"
            )
        return self._merge_with_env(config)

    def _load_and_merge_config(self):
        config = self._canonicalize_runtime_config(self._load_config())
        return self._merge_with_env(config)

    def _merge_with_env(self, config, prefix=None):
        for key, value in config.items():
            current_keys = prefix + [key] if prefix else [key]
            if key == "whisparr_profiles" and current_keys[0] == "whisparr":
                # Saved libraries are controller state, not environment overrides.
                continue

            if isinstance(value, dict):
                config[key] = self._merge_with_env(value, current_keys)
            else:
                # print(f"settings.items: Key: {key}, Default: {value}")
                env_value = self._get_env_var(current_keys)
                # print(f"Key: {key}, Value: {env_value}")
                normalized_value = self._normalize_value(
                    key.lower(), env_value, value, schema_path=current_keys
                )
                # print(f"Normalized Value: {normalized_value}")
                config[key] = self._validate_value(key.lower(), normalized_value)

        return config

    def _get_env_var(self, keys):
        env_var = "_".join([str(k).upper() for k in keys])
        secret_file = f"/run/secrets/{env_var}"

        try:
            with open(secret_file, "r") as file:
                return file.read().strip()
        except IOError:
            pass

        value = os.getenv(env_var)
        if not value and keys[:3] == ["kometa", "instances", "Default"]:
            return self._get_env_var(["kometa", *keys[3:]])
        if not value and keys and str(keys[0]).lower() == INFINIDYSK_KEY:
            legacy_keys = [INFINIDYSK_LEGACY_KEY, *keys[1:]]
            legacy_env_var = "_".join(str(key).upper() for key in legacy_keys)
            legacy_secret_file = f"/run/secrets/{legacy_env_var}"
            try:
                with open(legacy_secret_file, "r") as file:
                    value = file.read().strip()
            except IOError:
                value = os.getenv(legacy_env_var)
        # print(f"_get_env_var Value for {env_var}: {value}")

        return value if value and value.strip() != "" else None

    def _normalize_value(self, key, value, default, schema_path=None):
        if value is None:
            return default

        if key in ["log_level", "loglevel"]:
            return value.strip().upper()

        if isinstance(default, bool):
            return value.lower() in ["true", "1", "yes"]

        if isinstance(default, str):
            return value.strip()

        if isinstance(default, list):
            return self._parse_collection_value(value, default, list)

        if isinstance(default, dict):
            return self._parse_collection_value(value, default, dict)

        if default is None and self._schema_declares_array(schema_path or [key]):
            path = schema_path or [key]
            try:
                parsed = json.loads(value)
            except (TypeError, json.JSONDecodeError) as error:
                raise ValueError(
                    f"Environment override for '{key}' must be a JSON array."
                ) from error
            if isinstance(parsed, list):
                return parsed
            if parsed is None and self._schema_declares_type(path, "null"):
                return None
            raise ValueError(f"Environment override for '{key}' must be a JSON array.")

        return self._cast_value(value, default)

    def _schema_declares_array(self, schema_path):
        """Check the exact config path for an array declaration in the schema."""
        return self._schema_declares_type(schema_path, "array")

    def _schema_declares_type(self, schema_path, expected_type):
        """Check a config path for a JSON schema type, including type unions."""
        schema = getattr(self, "schema", {})
        candidates = [schema]

        for segment in schema_path:
            next_candidates = []
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                properties = candidate.get("properties")
                matched_explicit_schema = False
                if isinstance(properties, dict) and segment in properties:
                    next_candidates.append(properties[segment])
                    matched_explicit_schema = True
                patterns = candidate.get("patternProperties")
                if isinstance(patterns, dict):
                    for pattern, definition in patterns.items():
                        try:
                            matches = re.search(pattern, str(segment)) is not None
                        except re.error:
                            matches = False
                        if matches:
                            next_candidates.append(definition)
                            matched_explicit_schema = True
                if not matched_explicit_schema and isinstance(
                    candidate.get("additionalProperties"), dict
                ):
                    next_candidates.append(candidate["additionalProperties"])

                for keyword in ("allOf", "anyOf", "oneOf"):
                    branches = candidate.get(keyword)
                    if isinstance(branches, list):
                        for branch in branches:
                            branch_matches_explicitly = False
                            branch_properties = branch.get("properties")
                            if (
                                isinstance(branch_properties, dict)
                                and segment in branch_properties
                            ):
                                next_candidates.append(branch_properties[segment])
                                branch_matches_explicitly = True
                            branch_patterns = branch.get("patternProperties")
                            if isinstance(branch_patterns, dict):
                                for pattern, definition in branch_patterns.items():
                                    try:
                                        matches = (
                                            re.search(pattern, str(segment)) is not None
                                        )
                                    except re.error:
                                        matches = False
                                    if matches:
                                        next_candidates.append(definition)
                                        branch_matches_explicitly = True
                            if not branch_matches_explicitly and isinstance(
                                branch.get("additionalProperties"), dict
                            ):
                                next_candidates.append(branch["additionalProperties"])
            candidates = next_candidates
            if not candidates:
                return False

        for candidate in candidates:
            declared = candidate.get("type") if isinstance(candidate, dict) else None
            if declared == expected_type or (
                isinstance(declared, list) and expected_type in declared
            ):
                return True
            for keyword in ("allOf", "anyOf", "oneOf"):
                branches = (
                    candidate.get(keyword, []) if isinstance(candidate, dict) else []
                )
                if any(
                    isinstance(branch, dict)
                    and (
                        branch.get("type") == expected_type
                        or (
                            isinstance(branch.get("type"), list)
                            and expected_type in branch["type"]
                        )
                    )
                    for branch in branches
                ):
                    return True
        return False

    def _parse_collection_value(self, value, default, expected_type):
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return default
        return parsed if isinstance(parsed, expected_type) else default

    def _validate_value(self, key, value):
        if key == "log_level":
            valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
            if value not in valid_levels:
                raise ValueError(f"Invalid log level: {value}")
        return value

    def _cast_value(self, value, default):
        if value is None:
            return default

        try:
            if isinstance(default, bool):
                return value.lower() in ["true", "1", "yes"]
            elif isinstance(default, int):
                return int(value)
            elif isinstance(default, float):
                return float(value)
            return value
        except ValueError:
            return default

    def fix_null_strings(data: dict, schema: dict):
        if not isinstance(data, dict) or not isinstance(schema, dict):
            return

        props = schema.get("properties", {})
        for key, val in list(data.items()):
            if key in props:
                sch = props[key]
                if sch.get("type") == "string" and val is None:
                    data[key] = ""
                elif isinstance(val, dict):
                    ConfigManager.fix_null_strings(val, sch)
                elif key == "instances" and isinstance(val, dict):
                    template_schema = next(iter(sch["properties"].values()))
                    for inst in val.values():
                        ConfigManager.fix_null_strings(inst, template_schema)

    def save_config(self, process_name=None):
        normalize_config(self.config)
        if process_name:
            section_config = find_service_config(self.config, process_name)
            if not section_config:
                raise ValueError(f"Process {process_name} does not exist in config.")

            full_config = None
            for attempt in range(3):
                try:
                    with open(self.file_path, "r") as config_file:
                        full_config = load(config_file)
                    break
                except JSONDecodeError as e:
                    if attempt == 2:
                        raise ValueError(
                            f"JSON syntax error in {self.file_path}: {e.msg} at line {e.lineno}, column {e.colno}"
                        )
                    time.sleep(0.2)

            def update_nested_config(data, target_name, updated_config):
                if isinstance(data, dict):
                    for key, value in data.items():
                        if (
                            isinstance(value, dict)
                            and value.get("process_name") == target_name
                        ):
                            ConfigManager.fix_null_strings(updated_config, self.schema)
                            data[key] = updated_config
                            return True
                        if update_nested_config(value, target_name, updated_config):
                            return True
                return False

            if not update_nested_config(full_config, process_name, section_config):
                raise ValueError(f"Failed to locate process {process_name} in file.")

            self._atomic_write(full_config)
        else:
            ConfigManager.fix_null_strings(self.config, self.schema)
            self._atomic_write(self.config)

    def get(self, key, section=None, normalize_case=False):
        value = (
            self.config.get(section, {}).get(key) if section else self.config.get(key)
        )

        if normalize_case and isinstance(value, str):
            return value.lower()

        return value

    def get_instance(self, instance_name=None, key=None):
        if instance_name:
            config = self.get(key).get("instances").get(instance_name)
        elif key and key == "dumb_frontend" or key == "dumb_api_service":
            section, key = key.split("_", 1)
            config = self.get(key, section)
        else:
            config = self.get(key)
        return config

    def set(self, section, key, value):
        if section:
            if section not in self.config:
                self.config[section] = {}
            self.config[section][key] = value
        else:
            self.config[key] = value

    def reload(self):
        config = self._load_config()
        self._legacy_infinidysk_identity = (
            INFINIDYSK_LEGACY_KEY in config and INFINIDYSK_KEY not in config
        )
        self.config = self._merge_with_env(self._canonicalize_runtime_config(config))

    def find_key_for_process(self, process_name):
        for key, value in self.config.items():
            if isinstance(value, dict) and value.get("process_name") == process_name:
                return key, None

            if isinstance(value, dict) and "instances" in value:
                for instance_name, instance_config in value["instances"].items():
                    if instance_config.get("process_name") == process_name:
                        return key, instance_name

            if key == "dumb" and isinstance(value, dict):
                for subkey, subvalue in value.items():
                    if (
                        isinstance(subvalue, dict)
                        and subvalue.get("process_name") == process_name
                    ):
                        return key + "_" + subkey, None

        return None, None


def find_service_config(config, process_name):
    if isinstance(config, dict):
        for key, value in config.items():
            if isinstance(value, dict) and value.get("process_name") == process_name:
                return value
            found = find_service_config(value, process_name)
            if found:
                return found
    return None


CONFIG_MANAGER = ConfigManager()
