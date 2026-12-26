"""Exercise the cleanup planner and live checks without modifying real refs."""

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import unquote

spec = importlib.util.spec_from_file_location("dyn_cleanup", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(main)
from github_api import GitHub, GitHubError


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
REPO = "owner/dynamic-actions"
ROOT = "/repos/" + REPO


class FakeAPI(GitHub):
    def __init__(self):
        super().__init__("test")
        self.repo = {"default_branch": "main", "permissions": {"push": True}}
        self.lists = {key: [] for key in ("tags", "branches", "releases", "pulls")}
        self.runs = {status: [] for status in main.ACTIVE}
        self.run_counts = {}
        self.dates = {}
        self.sources = {}
        self.deleted = []
        self.release_reads = 0
        self.new_release = None

    def add(self, name, age=120, project=None, protected=False):
        sha = f"{len(self.dates) + 1:040x}"
        self.dates[sha] = (NOW - timedelta(days=age)).isoformat()
        entry = {"name": name, "commit": {"sha": sha}, "protected": protected}
        self.lists["branches" if project is None else "tags"].append(entry)
        if project:
            self.sources[sha] = {"schema_version": 1, "execution_repository": REPO,
                                 "policy": None, "source": {
                                     "repository": "owner/" + project, "repository_id": 1,
                                     "sha": "f" * 40, "ref_type": "tag", "ref_name": name.split("-")[0],
                                     "run_id": 1, "run_attempt": 1, "workflow": ".github/workflows/ci.yml"}}
        return sha

    def file(self, repository, path, ref):
        if path != ".github/source.json" or ref not in self.sources:
            raise GitHubError(404, path)
        return json.dumps(self.sources[ref]).encode()

    def get(self, path, **params):
        if path == ROOT:
            return self.repo
        key = path[len(ROOT) + 1:]
        if key.startswith("git/commits/"):
            return {"committer": {"date": self.dates[key.split("/")[-1]]}}
        if key.startswith("branches/"):
            return next(item for item in self.lists["branches"] if item["name"] == unquote(key[9:]))
        if key.startswith("git/ref/tags/"):
            tag = next(item for item in self.lists["tags"] if item["name"] == key[13:])
            return {"object": {"type": "commit", "sha": tag["commit"]["sha"]}}
        start = (params.get("page", 1) - 1) * 100
        if key == "actions/runs":
            runs = self.runs[params["status"]]
            count = self.run_counts.get(params["status"], len(runs))
            return {"total_count": count, "workflow_runs": runs[start:start + 100]}
        if key == "releases" and not start:
            self.release_reads += 1
            if self.release_reads == 2 and self.new_release:
                self.lists[key].append({"tag_name": self.new_release})
        return self.lists[key][start:start + 100]

    def request(self, method, path, attempts):
        if method != "DELETE" or attempts != 1 or not path.startswith(ROOT + "/git/refs/"):
            raise AssertionError(path)
        self.deleted.append(path[len(ROOT + "/git/refs/"):])


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()

    def cleanup(self, dry="false", keep=0):
        output = io.StringIO()
        main.cleanup(self.api, {"CLEANUP_REPOSITORY": REPO, "DRY_RUN": dry,
                                "KEEP_TAGS_PER_REPO": str(keep), "MAX_TAG_AGE_DAYS": "90",
                                "MAX_BRANCH_AGE_DAYS": "60"}, NOW, output)
        return output.getvalue()

    def test_every_release_page_and_state(self):
        releases = self.api.lists["releases"]
        releases.extend({"tag_name": str(index)} for index in range(100))
        for index, state in enumerate(("published", "draft", "prerelease")):
            name = f"v1.0.{index}-app"
            releases.append({"tag_name": name, "draft": state == "draft", "prerelease": state == "prerelease"})
            self.api.add(name, project="app")
        self.assertIn("Protected release tags: 103", self.cleanup())
        self.assertEqual(self.api.deleted, [])

    def test_recheck_before_delete(self):
        self.api.new_release = "v1.0.0-app"
        self.api.add(self.api.new_release, project="app")
        self.assertIn("Protected release tags: 1", self.cleanup())
        self.assertEqual(self.api.deleted, [])

    def test_newest_per_project_or_within_age(self):
        for project in ("app", "my-api"):
            for index, age in enumerate((91, 150, 100)):
                self.api.add(f"v1.0.{index}-{project}", age, project)
        for index, age in enumerate((1, 89, 90, 91)):
            self.api.add(f"v2.0.{index}-other", age, "other")
        self.cleanup(keep=2)
        self.assertCountEqual(self.api.deleted, ["tags/v1.0.1-app", "tags/v1.0.1-my-api", "tags/v2.0.3-other"])

    def test_only_confirmed_forwarding(self):
        for name in ("canary", "plate-text-engine-1.0.0", "v1.2.3", "v1.2.3-custom", "v1.2.3-rc.1"):
            self.api.add(name, project="")
        self.api.add("v1.2.3-other", project="app")
        self.cleanup()
        self.assertEqual(self.api.deleted, [])

    def test_inflated_run_count_stops_on_short_page(self):
        self.api.runs["in_progress"] = [{"head_branch": "topic", "head_sha": "abc"}]
        for count in (109, 1001):
            with self.subTest(count=count), patch.object(self.api, "get", wraps=self.api.get) as get:
                self.api.run_counts["in_progress"] = count
                self.assertEqual(main.active_runs(self.api, ROOT), ({"topic"}, {"abc"}))
                self.assertEqual(get.call_count, len(main.ACTIVE))

    def test_full_tenth_run_page_prevents_deletion(self):
        self.api.add("stale")
        for count in (1000, 1001):
            with self.subTest(count=count):
                self.api.runs["queued"] = [{"head_branch": "other", "head_sha": "abc"}] * count
                with self.assertRaisesRegex(RuntimeError, "Cannot safely enumerate all active runs"):
                    self.cleanup()
                self.assertEqual(self.api.deleted, [])

    def test_runs_by_name_or_sha_on_later_pages(self):
        for index, status in enumerate(main.ACTIVE):
            self.api.add(status)
            sha = self.api.add(f"v1.2.{index}-app", project="app")
            self.api.runs[status] = [{"head_branch": "other", "head_sha": "other"}] * 100
            self.api.runs[status].append({"head_branch": status, "head_sha": sha})
        self.cleanup()
        self.assertEqual(self.api.deleted, [])

    def test_branch_guards_and_dry_run(self):
        for name in ("main", "feature/pr", "base", "old/topic#1"):
            self.api.add(name)
        self.api.add("protected", protected=True)
        self.api.add("recent", 60)
        self.api.lists["pulls"].append({"head": {"ref": "feature/pr"}, "base": {"ref": "base"}})
        self.api.add("v1.2.3-app", project="app")
        report = self.cleanup("true")
        self.assertIn("| Branches | 5 | 1 | 0 |", report)
        self.assertIn("| Tags | 0 | 1 | 0 |", report)
        self.assertEqual(self.api.deleted, [])
        self.assertIn("| Branches | 5 | 0 | 1 |", self.cleanup())
        self.assertCountEqual(self.api.deleted, ["heads/old/topic%231", "tags/v1.2.3-app"])

    @patch.dict("os.environ", GITHUB_ACTIONS="true")
    def test_actions_token_without_push_metadata(self):
        self.api.lists["releases"].append({"tag_name": "draft", "draft": True})
        for metadata in ({"permissions": {"push": False}}, {"permissions": {}}, {}):
            with self.subTest(metadata=metadata):
                self.api.repo = {"default_branch": "main", **metadata}
                self.assertIn("Protected release tags: 1", self.cleanup("true"))

    @patch.dict("os.environ", GITHUB_ACTIONS="true")
    def test_actions_requires_default_branch_and_complete_releases(self):
        self.api.add("stale")
        self.api.repo = {}
        with self.assertRaisesRegex(RuntimeError, "default branch"):
            self.cleanup()
        self.api.repo["default_branch"] = "main"
        self.api.lists["releases"] = [{"tag_name": "draft"}] * 10000
        with self.assertRaisesRegex(RuntimeError, "pagination limit"):
            self.cleanup()
        self.assertEqual(self.api.deleted, [])

    @patch.dict("os.environ", GITHUB_ACTIONS="false")
    def test_fail_closed(self):
        self.api.add("stale")
        with self.assertRaises(ValueError):
            self.cleanup("typo")
        with self.assertRaises(ValueError):
            self.cleanup(keep=-1)
        self.api.repo["permissions"]["push"] = False
        with self.assertRaises(RuntimeError):
            self.cleanup()
        self.assertEqual(self.api.deleted, [])


if __name__ == "__main__":
    unittest.main()
