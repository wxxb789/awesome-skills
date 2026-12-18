"""Unit tests for scripts/sync.py."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SYNC_PATH = REPO_ROOT / "scripts" / "sync.py"

spec = importlib.util.spec_from_file_location("awesome_skills_sync", SYNC_PATH)
assert spec and spec.loader
sync = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sync
spec.loader.exec_module(sync)

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_NEW_1 = "1" * 40
SHA_NEW_2 = "2" * 40
SHA_NEW_3 = "3" * 40

SAMPLE_CATALOG = f"""\
schema_version: 1
repos:
  - name: existing-pin
    repo: example/existing-pin
    url: https://github.com/example/existing-pin
    branch: main
    category: eng skills
    pinned_sha: {SHA_A}
    what_it_is: Existing pin entry.

  - name: empty-pin
    repo: example/empty-pin
    url: https://github.com/example/empty-pin
    branch: main
    category: eng skills
    pinned_sha: ""
    what_it_is: Empty quoted pin entry.

  - name: missing-pin
    repo: example/missing-pin
    url: https://github.com/example/missing-pin
    branch: main
    category: eng skills
    what_it_is: Entry without a pinned_sha line.

links:
  - repo: example/link-only
    what_it_is: Link-only entry.
"""


class SyncTests(unittest.TestCase):
    def test_rewrite_handles_existing_empty_and_missing_pinned_sha(self) -> None:
        updates = {
            "existing-pin": SHA_NEW_1,
            "empty-pin": SHA_NEW_2,
            "missing-pin": SHA_NEW_3,
        }
        rewritten = sync._rewrite_pinned_shas(SAMPLE_CATALOG, updates)
        parsed = yaml.safe_load(rewritten)
        by_name = {entry["name"]: entry["pinned_sha"] for entry in parsed["repos"]}
        self.assertEqual(by_name, updates)
        self.assertEqual(parsed["links"][0]["repo"], "example/link-only")

    def test_refresh_pins_writes_and_returns_nonzero_on_partial_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "catalog.yaml"
            cat.write_text(SAMPLE_CATALOG, encoding="utf-8")

            def fake_resolve(item: dict[str, object]) -> tuple[str, str | None, str]:
                name = str(item["name"])
                if name == "existing-pin":
                    return name, SHA_NEW_1, ""
                if name == "empty-pin":
                    return name, SHA_NEW_2, ""
                return name, None, "upstream 404"

            with mock.patch.object(sync, "_resolve_remote_head", side_effect=fake_resolve):
                rc = sync.main(["--catalog", str(cat), "refresh-pins", "--allow-partial"])

            self.assertEqual(rc, 1)
            parsed = yaml.safe_load(cat.read_text(encoding="utf-8"))
            by_name = {entry["name"]: entry.get("pinned_sha") for entry in parsed["repos"]}
            self.assertEqual(by_name["existing-pin"], SHA_NEW_1)
            self.assertEqual(by_name["empty-pin"], SHA_NEW_2)
            self.assertIsNone(by_name["missing-pin"])

    def test_refresh_pins_inserts_missing_pin_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "catalog.yaml"
            cat.write_text(SAMPLE_CATALOG, encoding="utf-8")

            mapping = {
                "existing-pin": SHA_NEW_1,
                "empty-pin": SHA_NEW_2,
                "missing-pin": SHA_NEW_3,
            }
            with mock.patch.object(
                sync,
                "_resolve_remote_head",
                side_effect=lambda item: (str(item["name"]), mapping[str(item["name"])], ""),
            ):
                rc = sync.main(["--catalog", str(cat), "refresh-pins"])

            self.assertEqual(rc, 0)
            parsed = yaml.safe_load(cat.read_text(encoding="utf-8"))
            by_name = {entry["name"]: entry["pinned_sha"] for entry in parsed["repos"]}
            self.assertEqual(by_name, mapping)

    def test_clone_refuses_existing_non_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / ".repos"
            bad_dir = dest / "existing-pin"
            bad_dir.mkdir(parents=True)
            (bad_dir / "README.md").write_text("not a git repo\n", encoding="utf-8")

            item = {
                "name": "existing-pin",
                "url": "https://github.com/example/existing-pin",
                "branch": "main",
                "pinned_sha": SHA_A,
            }
            with mock.patch.object(sync.subprocess, "run") as mocked_run:
                name, rc, msg = sync._clone_or_update_one(item, dest, at_pin=False)

            self.assertEqual(name, "existing-pin")
            self.assertEqual(rc, 1)
            self.assertIn("missing .git", msg)
            mocked_run.assert_not_called()

    def test_validate_repo_entry_rejects_malicious_inputs(self) -> None:
        bad_entries = [
            {"name": "-flag", "url": "https://github.com/a/b", "branch": "main"},
            {"name": "../escape", "url": "https://github.com/a/b", "branch": "main"},
            {"name": "ok", "url": "--upload-pack=evil", "branch": "main"},
            {"name": "ok", "url": "https://github.com/a/b", "branch": "-bad"},
            {"name": "ok", "url": "https://github.com/a/b", "branch": "main", "pinned_sha": "not-a-sha"},
        ]
        for entry in bad_entries:
            with self.assertRaises(ValueError):
                sync._validate_repo_entry(entry)

    def test_real_catalog_validates(self) -> None:
        data = sync.load_catalog()
        repos = data["repos"]
        self.assertGreater(len(repos), 0)
        seen_names: set[str] = set()
        for item in repos:
            name, url, branch, sha = sync._validate_repo_entry(item)
            repo = str(item.get("repo") or "").strip()
            self.assertTrue(repo, f"missing repo field for {name}")
            self.assertNotIn(name, seen_names, f"duplicate repo name: {name}")
            seen_names.add(name)
            self.assertTrue(name and url and branch and sha)
            self.assertRegex(sha, r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
