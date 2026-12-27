"""Regression coverage for the default no-configuration forwarding path."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dispatch import dispatch_description, dispatch_url, finish_dispatch, generation, prepare_dispatch
from receiver import group_owners, report_group
from source_metadata import checkout_ref, build_metadata
from test_protocol import BOT, ENV, FakeAPI, EXEC_SHA, POLICY


class AutomaticForwardingTests(unittest.TestCase):
    def test_dispatch_url_for_tag_and_missing_ref(self):
        source = {"repository": "owner/project", "ref_type": "tag", "ref_name": "release/v1+2"}
        self.assertEqual(dispatch_url("https://example.test", "executor/dynamic-actions", {"source": source}),
                         "https://example.test/executor/dynamic-actions/actions?query=branch%3Arelease%2Fv1%2B2-project")
        self.assertEqual(dispatch_url("https://example.test", "executor/dynamic-actions", {"source": {}}),
                         "https://example.test/executor/dynamic-actions/actions")

    def test_long_dispatch_preserves_generation(self):
        source = {"ref_name": "茶" * 200, "run_id": 100, "run_attempt": 2}
        text = dispatch_description(source, "executor/dynamic-actions", "success")
        self.assertEqual(len(text), 140)
        self.assertTrue(text.endswith(" → executor/dynamic-actions (#100.2)"))
        self.assertEqual(generation(text), (100, 2))
        text = dispatch_description(source, "x" * 39 + "/dynamic-actions", "success", "a" * 64)
        self.assertLessEqual(len(text), 140)
        self.assertTrue(text.endswith("@aaaaaaa (#100.2)"))

    def test_dispatch_description_with_empty_or_short_sha(self):
        source = {"ref_name": "main", "run_id": 100, "run_attempt": 2}
        for sha, suffix in ((None, ""), ("", ""), ("abc", "@abc")):
            with self.subTest(sha=sha):
                text = dispatch_description(source, "executor/dynamic-actions", "success", sha)
                self.assertEqual(text, f"Forwarded main → executor/dynamic-actions{suffix} (#100.2)")

    def test_default_injects_receipt_without_source_status_token(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".github"
            (directory / "workflows").mkdir(parents=True)
            sentinel = root / "receipt.yml"
            sentinel.write_text("receipt")
            metadata = prepare_dispatch(None, ENV, {"repository": {"id": 10}},
                                        "executor", "", directory, sentinel)
            self.assertIsNone(metadata["policy"])
            self.assertEqual((directory / "workflows/dyn-receipt.yml").read_text(), "receipt")
            self.assertEqual(checkout_ref(root, ENV["GITHUB_REPOSITORY"]), ENV["GITHUB_SHA"])
            self.assertEqual(checkout_ref(root, ENV["GITHUB_REPOSITORY"], explicit_ref="main"), "main")
            self.assertEqual(checkout_ref(root, "other/repository", explicit_ref="release"), "release")

    def test_auto_status_token_resets_only_same_run_rerun_workflows(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".github"
            (directory / "workflows").mkdir(parents=True)
            sentinel = root / "receipt.yml"
            sentinel.write_text("receipt")
            env = dict(ENV, GITHUB_RUN_ATTEMPT="2")
            api = FakeAPI()
            api.history = [
                {
                    "creator": {"login": "receiver", "type": "User"},
                    "context": "dynamic / Checks", "state": "success",
                    "description": "Source run 100, attempt 1: passed",
                    "target_url": "https://github.com/executor/dynamic-actions/actions/runs/500",
                },
                {
                    "creator": {"login": "receiver", "type": "User"},
                    "context": "dynamic / Branch only", "state": "success",
                    "description": "Source run 99, attempt 1: passed",
                    "target_url": "https://github.com/executor/dynamic-actions/actions/runs/499",
                },
                {
                    "creator": BOT, "context": "unrelated/check", "state": "success",
                    "description": "Source run 99, attempt 1: passed", "target_url": "https://example.test",
                },
                {
                    "creator": BOT, "context": "dynamic / Unowned", "state": "success",
                    "description": "different protocol", "target_url": "https://example.test",
                },
            ]
            prepare_dispatch(api, env, {"repository": {"id": 10}},
                             "executor", "", directory, sentinel)
            bodies = [body for _, body in api.posts]
            self.assertEqual([body["context"] for body in bodies], [
                "dynamic / dispatch", "dynamic / Checks",
            ])
            self.assertEqual(bodies[0]["state"], "pending")
            self.assertEqual(bodies[0]["description"], "Forwarding feature/test → executor/dynamic-actions (#100.2)")
            self.assertEqual(bodies[1]["state"], "pending")
            self.assertEqual(
                bodies[1]["description"], "Running on executor/dynamic-actions · feature/test (#100.2)"
            )
            self.assertEqual((directory / "workflows/dyn-receipt.yml").read_text(), "receipt")

    def test_newer_auto_generation_prevents_stale_reset(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".github"
            (directory / "workflows").mkdir(parents=True)
            sentinel = root / "receipt.yml"
            sentinel.write_text("receipt")
            api = FakeAPI()
            api.history = [{
                "creator": BOT, "context": "dynamic / Checks", "state": "success",
                "description": "Source run 101, attempt 1: passed",
                "target_url": "https://example.test",
            }]
            with self.assertRaisesRegex(ValueError, "newer source run"):
                prepare_dispatch(api, ENV, {"repository": {"id": 10}},
                                 "executor", "", directory, sentinel)
            self.assertEqual(api.posts, [])

    def test_auto_dispatch_finish_binds_commit_without_finalizing_details(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".github"
            (directory / "workflows").mkdir(parents=True)
            sentinel = root / "receipt.yml"
            sentinel.write_text("receipt")
            env = dict(ENV, GITHUB_RUN_ATTEMPT="2")
            api = FakeAPI()
            api.history = [{
                "creator": BOT, "context": "dynamic / Checks", "state": "success",
                "description": "Source run 100, attempt 1: passed",
                "target_url": "https://example.test",
            }]
            metadata = prepare_dispatch(
                api, env, {"repository": {"id": 10}}, "executor", "", directory, sentinel
            )
            finish_dispatch(api, env, metadata, "5d408390f09a0967d42074691b2a3face83a9bfd")
            self.assertEqual(api.posts[-1][1]["context"], "dynamic / dispatch")
            self.assertEqual(api.posts[-1][1]["description"],
                             "Forwarded feature/test → executor/dynamic-actions@5d40839 (#100.2)")
            self.assertEqual(api.posts[-1][1]["state"], "success")
            self.assertEqual(api.posts[-1][1]["target_url"],
                             "https://github.com/executor/dynamic-actions/actions?query=branch%3Aowner%2Fproject")
            self.assertFalse(any(
                body["context"] == "dynamic / Checks" and body["state"] == "success"
                for _, body in api.posts
            ))

    def test_auto_receipt_failure_closes_successful_dispatch_and_pending_details(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".github"
            (directory / "workflows").mkdir(parents=True)
            sentinel = root / "receipt.yml"
            sentinel.write_text("receipt")
            env = dict(ENV, GITHUB_RUN_ATTEMPT="2")
            api = FakeAPI()
            api.history = [{
                "creator": BOT, "context": "dynamic / Checks", "state": "success",
                "description": "Source run 100, attempt 1: passed",
                "target_url": "https://example.test",
            }]
            metadata = prepare_dispatch(
                api, env, {"repository": {"id": 10}}, "executor", "", directory, sentinel
            )
            finish_dispatch(api, env, metadata, "f" * 40)
            finish_dispatch(api, env, metadata)
            errors = [body for _, body in api.posts if body["state"] == "error"]
            self.assertEqual(
                [body["context"] for body in errors],
                ["dynamic / dispatch", "dynamic / Checks"],
            )
            self.assertEqual(errors[0]["description"], "Forward failed for feature/test → executor/dynamic-actions (#100.2)")
            self.assertEqual(errors[1]["description"],
                             "Failed (forwarding failed) on executor/dynamic-actions · feature/test (#100.2)")

    def test_finish_emits_source_owned_receipt_without_status_permission(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ".github"
            (directory / "workflows").mkdir(parents=True)
            sentinel = root / "receipt.yml"
            sentinel.write_text("receipt")
            metadata = prepare_dispatch(None, ENV, {"repository": {"id": 10}},
                                        "executor", "", directory, sentinel)
            (directory / "workflows/check.yml").write_text("name: Test\n")
            output = root / "output"
            env = dict(os.environ, **ENV, STATUS_POLICY="", RUNNER_TEMP=str(root),
                       GITHUB_OUTPUT=str(output))
            execution_sha = "f" * 40
            script = Path(__file__).resolve().parent.parent / "dyn-actions/forward.py"
            subprocess.run(["python3", str(script), "finish", "--metadata-dir", str(directory),
                            "--execution-sha", execution_sha], env=env, check=True, capture_output=True)
            receipt_path = output.read_text().strip().split("=", 1)[1]
            self.assertEqual(json.loads(Path(receipt_path).read_text()),
                             {"metadata": metadata, "execution_sha": execution_sha, "workflow_manifest":
                              {".github/workflows/check.yml": hashlib.sha256(b"name: Test\n").hexdigest()}})

    def test_central_group_is_owner_scoped_and_unique(self):
        config = {"schema_version": 1, "execution_repository": "executor/dynamic-actions",
                  "credential_groups": {"one": {"owners": ["Org"]}}}
        self.assertEqual(group_owners(config, "one", "executor/dynamic-actions"), ["org"])
        config["credential_groups"]["two"] = {"owners": ["org"]}
        with self.assertRaises(ValueError):
            group_owners(config, "one", "executor/dynamic-actions")

    def test_explicit_policy_finish_does_not_create_auto_artifact(self):
        script = Path(__file__).resolve().parent.parent / "dyn-actions/forward.py"
        spec = importlib.util.spec_from_file_location("forward_cli", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.dict(os.environ, dict(ENV, STATUS_POLICY="checks-v1", SOURCE_STATUS_TOKEN="token", GITHUB_API_URL="https://api.github.com")), \
             patch.object(module.sys, "argv", ["forward.py", "finish", "--execution-sha", "f" * 40]), \
             patch.object(module, "GitHub"), \
             patch.object(module, "read_metadata", return_value={"policy": "checks-v1"}), \
             patch.object(module, "finish_dispatch") as finish, \
             patch.object(module, "write_outputs") as outputs:
            module.main()
            finish.assert_called_once()
            outputs.assert_not_called()

    def test_retired_explicit_batch_is_skipped_without_any_reporter(self):
        execution, source = FakeAPI(), FakeAPI()
        metadata = build_metadata(ENV, {"repository": {"id": 10}}, "executor", "checks-v1")
        execution.files[("executor/dynamic-actions", ".github/source.json", EXEC_SHA)] = json.dumps(metadata).encode()
        config = {"schema_version": 1, "execution_repository": "executor/dynamic-actions",
                  "sources": {}, "credential_groups": {"one": {"owners": ["owner"]}}}
        with patch("receiver.AutoStatusReporter") as automatic, patch("receiver.StatusReporter") as explicit:
            result = report_group(execution, source, "executor/dynamic-actions", config,
                                  "one", EXEC_SHA, "https://github.com", "https://example.test")
        self.assertEqual(result["skipped"], "explicit aggregate source is not registered")
        automatic.assert_not_called()
        explicit.assert_not_called()
        self.assertEqual(source.posts, [])

    def test_registered_explicit_and_automatic_batches_keep_their_reporters(self):
        for policy in ("checks-v1", ""):
            execution, source = FakeAPI(), FakeAPI()
            metadata = build_metadata(ENV, {"repository": {"id": 10}}, "executor", policy)
            execution.files[("executor/dynamic-actions", ".github/source.json", EXEC_SHA)] = json.dumps(metadata).encode()
            config = {"schema_version": 1, "execution_repository": "executor/dynamic-actions",
                      "sources": {"project": POLICY},
                      "credential_groups": {"one": {"owners": ["owner"]}}}
            with self.subTest(policy=policy), patch("receiver.AutoStatusReporter") as automatic, patch("receiver.StatusReporter") as explicit:
                report_group(execution, source, "executor/dynamic-actions", config,
                             "one", EXEC_SHA, "https://github.com", "https://example.test")
                chosen, other = (explicit, automatic) if policy else (automatic, explicit)
                chosen.return_value.report.assert_called_once_with(EXEC_SHA)
                other.assert_not_called()
