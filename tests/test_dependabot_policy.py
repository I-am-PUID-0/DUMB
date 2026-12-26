"""The owner credential never chooses what to trust; all network calls are fake."""

import base64
from copy import deepcopy
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

from scripts.dependabot_policy import api, policy

HEAD = "a" * 40
PARENT = "b" * 40
ROOT = f"repos/{policy.OWNER}/DUMB_docs"


def pull(repo="DUMB_docs"):
    project_id, branch = policy.PROJECTS[repo]
    remote = {
        "id": project_id,
        "owner": {"id": policy.OWNER_ID},
        "full_name": f"{policy.OWNER}/{repo}",
        "fork": False,
    }
    ecosystem = "npm_and_yarn" if repo == "dmbdb" else "pip"
    return {
        "number": 12,
        "commits": 1,
        "changed_files": 1,
        "state": "open",
        "merged": False,
        "draft": False,
        "auto_merge": None,
        "labels": [],
        "user": {"login": policy.BOT, "id": 49699333, "type": "Bot"},
        "head": {
            "repo": deepcopy(remote),
            "ref": f"dependabot/{ecosystem}/example",
            "sha": HEAD,
        },
        "base": {"repo": remote, "ref": branch, "sha": PARENT},
    }


class PolicyTests(unittest.TestCase):
    def test_limits_are_positive_repo_specific_lists(self):
        for repo, package, old, new in [
            ("DUMB", "fastapi", "0.168.3", "0.168.4"),
            ("DUMB", "colorlog", "1.1.9", "1.2.0"),
            ("dmbdb", "vue-screen", "1.1.0", "1.2.0"),
            ("DUMB_docs", "pyyaml", "6.0.3", "6.0.5"),
        ]:
            with self.subTest(repo=repo, name=package):
                self.assertTrue(policy.version_allowed(repo, package, old, new))
                self.assertFalse(policy.version_allowed(repo, package, new, old))
        for name in (
            "cryptography",
            "pyjwt",
            "psycopg",
            "bcrypt",
            "requests-unknown",
            "actions/checkout",
        ):
            for repo in policy.PROJECTS:
                self.assertFalse(policy.version_allowed(repo, name, "1.2.3", "1.2.4"))
        for new in (
            "1.2.3",
            "1.2.4rc1",
            "1.2.4+build",
            "01.2.4",
            "1.2",
            "2.0.0",
            "1.3.0",
        ):
            self.assertFalse(
                policy.version_allowed("DUMB_docs", "pyyaml", "1.2.3", new)
            )
        self.assertFalse(policy.version_allowed("DUMB", "colorlog", "0.1.2", "0.2.0"))

    def test_manual_holds_and_untrusted_revisions_stop_before_any_fetch(self):
        for repo in policy.PROJECTS:
            policy.identity(repo, pull(repo))
        for change in (
            lambda p: p["user"].update(id=1),
            lambda p: p["user"].update(type="User"),
            lambda p: p["user"].update(login="other"),
            lambda p: p["head"]["repo"].update(fork=True),
            lambda p: p["head"]["repo"].update(full_name="other/DUMB_docs"),
            lambda p: p["base"]["repo"].update(id=1),
            lambda p: p["base"]["repo"]["owner"].update(id=1),
            lambda p: p["base"].update(ref="dev"),
            lambda p: p["head"].update(sha="short"),
            lambda p: p["head"].update(ref="dependabot/github_actions/example"),
            lambda p: p.update(draft=True),
            lambda p: p.update(state="closed"),
            lambda p: p.update(merged=True),
            lambda p: p.update(commits=2),
            lambda p: p.update(auto_merge={}),
        ):
            candidate = pull()
            change(candidate)
            with self.subTest(change=change), self.assertRaises(policy.Manual):
                policy.classify("DUMB_docs", candidate, self.fail)
        for label in (
            "HOLD",
            "Do Not Merge",
            "manual merge",
            "No-Automerge",
            "Security",
        ):
            with self.subTest(label=label), self.assertRaises(policy.Manual):
                policy.classify(
                    "DUMB_docs", {**pull(), "labels": [{"name": label}]}, self.fail
                )

    def setUp(self):
        # Synthetic immutable Git objects exercise the parser/registry handoff.
        self.pr = pull()
        self.commit = {
            "sha": HEAD,
            "parents": [{"sha": PARENT}],
            "author": self.pr["user"].copy(),
            "committer": {"id": 19864447, "login": "web-flow"},
            "commit": {"verification": {"verified": True, "reason": "valid"}},
        }
        self.data = {f"{ROOT}/commits/{HEAD}": self.commit}
        self.files = {}
        manifest = '[project]\ndependencies = ["pyyaml (>=6.0.3,<7.0.0)"]'
        project = {
            "project": {"dependencies": ["pyyaml (>=6.0.3,<7.0.0)"]},
            "tool": {"poetry": {}},
        }
        content_hash = hashlib.sha256(
            json.dumps(project, sort_keys=True).encode()
        ).hexdigest()
        for rev, version in ((PARENT, "6.0.3"), (HEAD, "6.0.5")):
            filename = f"pyyaml-{version}.tar.gz"
            digest = hashlib.sha256(filename.encode()).hexdigest()
            lock = f"""
[[package]]
name = "pyyaml"
version = "{version}"
files = [{{file="{filename}",hash="sha256:{digest}"}}]
[metadata]
lock-version = "2.1"
content-hash = "{content_hash}"
"""
            tree = [
                {"path": "scripts", "type": "tree", "mode": "040000", "sha": "c" * 40}
            ]
            for key, value in (("pyproject.toml", manifest), ("poetry.lock", lock)):
                raw = value.encode()
                oid = hashlib.sha256(raw).hexdigest()[:40]
                tree.append({"path": key, "type": "blob", "mode": "100644", "sha": oid})
                self.data[f"{ROOT}/git/blobs/{oid}"] = {
                    "sha": oid,
                    "size": len(raw),
                    "encoding": "base64",
                    "content": base64.encodebytes(raw).decode(),
                }
            self.files[rev] = tree
            self.data[f"{ROOT}/git/trees/{rev}"] = {"truncated": False, "tree": tree}
        self.release = {
            "info": {"name": "PyYAML", "version": "6.0.5", "yanked": False},
            "vulnerabilities": [],
            "urls": [
                {"filename": filename, "digests": {"sha256": digest}, "yanked": False}
            ],
        }
        self.lookup = Mock(return_value=self.release)

    def classify(self):
        return policy.classify("DUMB_docs", self.pr, self.data.__getitem__, self.lookup)

    def test_only_the_classified_diff_drives_the_candidate(self):
        self.pr.update(title="bump something else", body="untrusted")
        self.assertEqual(
            self.classify(),
            policy.Candidate(
                12,
                HEAD,
                PARENT,
                (("pyyaml", "6.0.3", "6.0.5"),),
                (
                    policy._receipt(
                        {
                            self.release["urls"][0]["filename"]: "sha256:"
                            + self.release["urls"][0]["digests"]["sha256"]
                        }
                    ),
                ),
            ),
        )
        self.lookup.assert_called_once_with("DUMB_docs", "pyyaml", "6.0.5")

    def test_yank_or_changed_registry_integrity_after_planning_blocks_apply(self):
        candidate = self.classify()

        def check():
            policy.recheck_registry("DUMB_docs", candidate.changes, candidate.receipts)

        with patch.object(policy, "registry", self.lookup):
            check()
            for target, change in (
                (self.release["info"], {"yanked": True}),
                (self.release, {"vulnerabilities": [{}]}),
                (self.release["urls"][0], {"yanked": True}),
                (self.release["urls"][0]["digests"], {"sha256": "f" * 64}),
            ):
                with patch.dict(target, change), self.assertRaises(policy.Manual):
                    check()
            with self.assertRaises(policy.Manual):
                policy.recheck_registry("DUMB_docs", candidate.changes, [])
        release = {"name": "vue", "version": "3.0.1", "dist": {"integrity": "sha512-a"}}
        changes = [("vue", "3.0.0", "3.0.1")]
        receipts = [policy._receipt({"vue": "sha512-a"})]
        with patch.object(policy, "registry", return_value=release):
            policy.recheck_registry("dmbdb", changes, receipts)
            for change in (
                {"deprecated": "retired"},
                {"dist": {"integrity": "sha512-b"}},
            ):
                with patch.dict(release, change), self.assertRaises(policy.Manual):
                    policy.recheck_registry("dmbdb", changes, receipts)

    def test_whole_group_must_pass_before_any_registry_lookup(self):
        allowed = ("pyyaml", "6.0.3", "6.0.5")
        for changes in (
            [],
            [allowed] * 21,
            [allowed, ("cryptography", "1.0.0", "1.0.1")],
            [allowed, ("zensical-ui", "1.0.0", "2.0.0")],
        ):
            with (
                self.subTest(changes=changes),
                patch(
                    "scripts.dependabot_policy.poetry.classify", return_value=changes
                ),
                self.assertRaises(policy.Manual),
            ):
                self.classify()
        self.lookup.assert_not_called()

    def test_commit_attribution_requires_both_identities_signature_and_one_parent(self):
        for key, change in (
            ("author", {"login": "other"}),
            ("author", {"id": 1}),
            ("committer", {"login": "other"}),
            ("committer", {"id": 1}),
            ("commit", {"verification": {"verified": False, "reason": "valid"}}),
            ("commit", {"verification": {"verified": True, "reason": "unverified"}}),
        ):
            with (
                self.subTest(key=key, change=change),
                patch.dict(self.commit[key], change),
                self.assertRaises(policy.Manual),
            ):
                self.classify()
        for change in (
            {"sha": PARENT},
            {"parents": [{"sha": PARENT}] * 2},
            {"parents": [{"sha": "bad"}]},
        ):
            with patch.dict(self.commit, change), self.assertRaises(policy.Manual):
                self.classify()
        self.lookup.assert_not_called()

    def test_root_tree_and_blobs_have_exact_type_scope_and_size(self):
        tree = self.data[f"{ROOT}/git/trees/{HEAD}"]
        folder, manifest, lock = self.files[HEAD]
        blob = self.data[f"{ROOT}/git/blobs/{lock['sha']}"]
        for target, change in (
            (self.pr, {"changed_files": 2}),
            (tree, {"truncated": True}),
            (tree, {"tree": [folder, manifest, lock, lock]}),
            (tree, {"tree": [manifest, lock]}),
            (folder, {"sha": "f" * 40}),
            (lock, {"mode": "120000"}),
            (manifest, {"type": "tree"}),
            (blob, {"size": 2_000_001}),
            (blob, {"size": 1}),
            (blob, {"encoding": "utf8"}),
            (blob, {"sha": HEAD}),
            (blob, {"content": "not base64!"}),
        ):
            with (
                self.subTest(change=change),
                patch.dict(target, change),
                self.assertRaises(ValueError),
            ):
                self.classify()
        self.lookup.assert_not_called()

    def test_registry_must_confirm_all_artifacts_not_just_one(self):
        artifact = self.release["urls"][0]
        for target, change in (
            (self.release, {"vulnerabilities": [{}]}),
            (self.release["info"], {"yanked": True}),
            (self.release["info"], {"version": "6.0.4"}),
            (artifact, {"filename": "other.tar.gz"}),
            (artifact, {"yanked": True}),
            (artifact["digests"], {"sha256": "0" * 64}),
        ):
            with (
                self.subTest(change=change),
                patch.dict(target, change),
                self.assertRaises(policy.Manual),
            ):
                self.classify()
        self.release["urls"].append({**artifact, "filename": "unlocked.tar.gz"})
        self.classify()
        with self.assertRaises(policy.Manual):
            policy._verify_registry(
                "DUMB_docs",
                "pyyaml",
                "6.0.5",
                {
                    artifact["filename"]: "sha256:" + artifact["digests"]["sha256"],
                    "unexpected.whl": "sha256:" + "f" * 64,
                },
                self.lookup,
            )

    def test_npm_release_must_be_current_exact_and_not_deprecated(self):
        item = {
            "name": "vue",
            "version": "3.0.1",
            "dist": {"integrity": "sha512-example"},
        }

        def check():
            policy._verify_registry(
                "dmbdb", "vue", "3.0.1", {"sha512-example"}, Mock(return_value=item)
            )

        check()
        for change in (
            {"name": "other"},
            {"version": "3.0.2"},
            {"deprecated": "retired"},
            {"dist": {"integrity": "other"}},
        ):
            with patch.dict(item, change), self.assertRaises(policy.Manual):
                check()


class NetworkBoundaryTests(unittest.TestCase):
    def setUp(self):
        client = patch.object(api, "HTTPSConnection")
        self.factory = client.start()
        self.addCleanup(client.stop)
        self.conn = self.factory.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b"{}"
        self.github = api.GitHub("test-credential")

    def test_registry_lookup_never_receives_owner_credentials(self):
        with self.assertRaises(api.Unavailable):
            api.GitHub("")
        with self.assertRaises(ValueError):
            api._request("other.invalid", "project", "test-credential")
        self.factory.assert_not_called()
        for repo, name, domain, path in (
            ("dmbdb", "@scope/pkg", "registry.npmjs.org", "/@scope%2Fpkg/1.0.0"),
            ("DUMB", "pyyaml", "pypi.org", "/pypi/pyyaml/1.0.0/json"),
        ):
            api.registry(repo, name, "1.0.0")
            self.assertEqual(self.factory.call_args.args[0], domain)
            method, url, body, headers = self.conn.request.call_args.args
            self.assertEqual((method, url, body), ("GET", path, None))
            self.assertNotIn("Authorization", headers)

    def test_no_redirect_and_no_raw_failure_text(self):
        self.response.status = 302
        with self.assertRaisesRegex(api.Unavailable, "^HTTP 302$"):
            self.github.get("example")
        self.conn.request.assert_called_once()
        self.conn.close.assert_called_once()
        self.response.status = 200
        self.response.read.return_value = b"private error text"
        with self.assertRaisesRegex(
            api.Unavailable, "^Invalid or unavailable response$"
        ):
            self.github.get("example")

    def test_unknown_destination_or_large_reply_is_not_a_valid_result(self):
        for path in ("/other", "line\rother", "line\nother"):
            with self.assertRaises(ValueError):
                self.github.get(path)
        self.factory.assert_not_called()
        self.response.read.return_value = b" " * 12_000_000 + b"1"
        with self.assertRaisesRegex(api.Unavailable, "Response too large"):
            self.github.get("example")
        self.response.read.assert_called_once_with(12_000_001)

    def test_graphql_errors_do_not_return_partial_data(self):
        self.response.read.return_value = b'{"errors":[{}],"data":{"partial":true}}'
        with self.assertRaises(api.Unavailable):
            self.github.graphql("query", {"number": 12})
        self.response.read.return_value = b'{"data":{"complete":true}}'
        self.assertEqual(self.github.graphql("query", {}), {"complete": True})

    def test_rebase_is_only_a_confirmed_refresh_request(self):
        message = "@dependabot rebase"
        self.response.read.return_value = json.dumps(
            {"id": 7, "body": message}
        ).encode()
        self.github.rebase(ROOT, 12, message)
        method, path, body, _ = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", f"/{ROOT}/issues/12/comments"))
        self.assertEqual(json.loads(body), {"body": message})
        for reply in ({"id": 7, "body": "different"}, {"body": message}):
            self.response.read.return_value = json.dumps(reply).encode()
            with self.assertRaises(api.Unavailable):
                self.github.rebase(ROOT, 12, message)

    def test_squash_is_head_pinned_and_needs_confirmed_result(self):
        self.response.read.return_value = json.dumps(
            {"merged": True, "sha": PARENT}
        ).encode()
        self.assertEqual(self.github.squash(ROOT, 12, HEAD, "title"), PARENT)
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual(self.factory.call_args.args[0], "api.github.com")
        self.assertEqual(headers["Authorization"], "Bearer test-credential")
        self.assertEqual((method, path), ("PUT", f"/{ROOT}/pulls/12/merge"))
        self.assertEqual(
            json.loads(body),
            {
                "merge_method": "squash",
                "sha": HEAD,
                "commit_title": "title",
                "commit_message": "",
            },
        )
        for reply in (
            {"merged": False, "sha": HEAD},
            {"merged": True, "sha": "unknown"},
        ):
            self.response.read.return_value = json.dumps(reply).encode()
            with self.assertRaises(api.Unavailable):
                self.github.squash(ROOT, 12, HEAD, "title")
