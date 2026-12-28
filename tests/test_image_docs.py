"""Run the Dockerfile's real sparse export against an offline, filtered Git server."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
REMOTE = "https://github.com/I-am-PUID-0/DUMB_docs.git"


class ImageDocsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="docs snapshot ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "fixture"
        self.repo.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        self.output = self.root / "export"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
        }
        self.git("init", "--quiet", "--template=", "--initial-branch=master")
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.files = {
            "index.md": b"Top level\n",
            "features/ai-assistant.md": b"Assistant\n",
            "guides/a b/-c\tfeature\nexample.md": b"$Id$\n",
        }
        for path, contents in self.files.items():
            target = self.repo / "docs" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents)
        (self.repo / "docs/media.bin").write_bytes(b"not needed")
        (self.repo / "README.md").write_text("not documentation content")
        (self.repo / ".gitattributes").write_text("*.md ident text eol=crlf\n")

    def git(self, *args, cwd=None, data=None):
        return (
            subprocess.run(
                ["git", *args],
                cwd=cwd or self.repo,
                env=self.env,
                input=data,
                check=True,
                capture_output=True,
                timeout=10,
            )
            .stdout.strip()
            .decode()
        )

    def snapshot(self):
        self.git("add", "-f", ".")
        return self.commit_tree(self.git("write-tree"))

    def commit_tree(self, tree):
        # A synthetic object, independent of the developer's Git identity.
        raw = f"tree {tree}\nauthor - <> 1 +0000\ncommitter - <> 1 +0000\n\nfixture\n"
        sha = self.git(
            "hash-object", "-t", "commit", "-w", "--stdin", data=raw.encode()
        )
        self.git("update-ref", "refs/heads/master", sha)
        return sha

    def export(self, ref, *, fault=""):
        source = (ROOT / "Dockerfile").read_text()
        block = source.split("FROM base AS dumb-docs-builder\n", 1)[1]
        command = block.split("<<'EXPORT_DOCS'\n", 1)[1].split("\nEXPORT_DOCS\n", 1)[0]
        self.assertIn("type=tmpfs,target=/tmp/docs-source,size=", block)
        self.assertIn("GIT_ALLOW_PROTOCOL=https", command)
        self.assertIn("GIT_LFS_SKIP_SMUDGE=1", command)
        self.assertIn("git remote add origin " + REMOTE, command)
        command = (
            command.replace(REMOTE, '"$FIXTURE_REMOTE"')
            .replace("GIT_ALLOW_PROTOCOL=https", "GIT_ALLOW_PROTOCOL=file")
            .replace("/tmp/docs-source", '"$FIXTURE_SOURCE"')
            .replace('"/dumb-docs/$relative"', '"$FIXTURE_OUTPUT/$relative"')
            .replace("/dumb-docs", '"$FIXTURE_OUTPUT"')
        )
        if fault:
            marker = 'mkdir -p "$FIXTURE_OUTPUT"'
            self.assertIn(marker, command)
            command = command.replace(marker, marker + "\n" + fault)
        return subprocess.run(
            ["/bin/bash", "-c", command],
            cwd=self.root,
            env={
                **self.env,
                "DUMB_DOCS_REF": ref,
                "FIXTURE_REMOTE": self.repo.as_uri(),
                "FIXTURE_SOURCE": str(self.source),
                "FIXTURE_OUTPUT": str(self.output),
            },
            text=True,
            capture_output=True,
            timeout=20,
        )

    def test_pinned_markdown_only_with_original_bytes_and_no_media_fetch(self):
        pin = self.snapshot()
        (self.repo / "docs/index.md").write_text("later revision")
        self.snapshot()
        result = self.export(pin)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(pin, result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.source), pin)
        self.assertEqual(
            {
                str(p.relative_to(self.output)): p.read_bytes()
                for p in self.output.rglob("*")
                if p.is_file()
            },
            self.files,
        )
        objects = self.git(
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname)",
            cwd=self.source,
        ).splitlines()
        for path in ("README.md", "docs/media.bin"):
            self.assertNotIn(self.git("rev-parse", f"{pin}:{path}"), objects)
            self.assertFalse((self.source / path).exists())

    def test_manual_default_and_rejected_refspecs(self):
        pin = self.snapshot()
        for ref in ("", "--upload-pack=other", "master:refs/heads/other", "*"):
            with self.subTest(ref=ref):
                self.assertNotEqual(self.export(ref).returncode, 0)
                self.assertFalse(self.output.exists())
        result = self.export("master")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(pin, result.stdout)

    def test_colliding_manual_branch_and_tag_require_an_explicit_ref(self):
        tag = self.snapshot()
        self.git("update-ref", "refs/tags/release", tag)
        (self.repo / "docs/index.md").write_text("branch")
        branch = self.snapshot()
        self.git("update-ref", "refs/heads/release", branch)
        self.assertNotEqual(self.export("release").returncode, 0)
        self.assertFalse(self.output.exists())
        self.source = self.root / "explicit checkout"
        self.source.mkdir()
        result = self.export("refs/heads/release")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(branch, result.stdout)

    def test_manual_tag_and_leading_plus_are_literal(self):
        tag = self.snapshot()
        self.git("update-ref", "refs/tags/+release", tag)
        (self.repo / "docs/index.md").write_text("branch")
        self.git("update-ref", "refs/heads/release", self.snapshot())
        result = self.export("+release")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(tag, result.stdout)

    def test_directory_link_cannot_silently_hide_pages(self):
        (self.repo / "docs/linked").symlink_to("features", target_is_directory=True)
        self.assertNotEqual(self.export(self.snapshot()).returncode, 0)

    def test_gitlink_cannot_silently_hide_pages(self):
        pin = self.snapshot()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{pin},docs/linked")
        tree = self.git("write-tree")
        target = self.commit_tree(tree)
        self.assertNotEqual(self.export(target).returncode, 0)

    def test_missing_ordinary_page_fails_the_export(self):
        self.assertNotEqual(
            self.export(self.snapshot(), fault="mv docs/guides missing").returncode, 0
        )

    def test_changed_bytes_fail_the_export(self):
        self.assertNotEqual(
            self.export(
                self.snapshot(), fault="echo changed > docs/index.md"
            ).returncode,
            0,
        )

    def test_markdown_symlink_is_not_followed_or_silently_omitted(self):
        (self.repo / "docs/link.md").symlink_to("../README.md")
        self.assertNotEqual(self.export(self.snapshot()).returncode, 0)
        self.assertFalse((self.output / "link.md").exists())
