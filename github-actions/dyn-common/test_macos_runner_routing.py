import tempfile
import unittest
from pathlib import Path

from macos_runner_routing import SELECT_JOB_ID, route_macos_workflows, transform_workflow_text
from vendor import yaml


class MacosRunnerRoutingTests(unittest.TestCase):
    def test_leaves_linux_and_windows_workflows_untouched(self):
        source = """name: Linux Only
on:
  push:
    branches: ["**"]
jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - run: echo ok
  win:
    runs-on: windows-latest
    steps:
      - run: echo ok
"""
        updated, changed = transform_workflow_text(source)
        self.assertFalse(changed)
        self.assertEqual(updated, source)

    def test_rewrites_macos_jobs_and_preserves_existing_needs_and_on_key(self):
        source = """name: "[labeldesktop] CI"
on:
  push:
    branches: ["**"]
jobs:
  prepare:
    runs-on: ubuntu-24.04
    steps:
      - run: echo prep
  build-macos:
    needs: prepare
    runs-on: macos-latest
    steps:
      - run: echo mac
  build-macos-15:
    needs: [prepare, build-macos]
    runs-on: macos-15
    steps:
      - run: echo mac15
  build-linux:
    runs-on: ubuntu-24.04
    steps:
      - run: echo linux
"""
        updated, changed = transform_workflow_text(source)
        self.assertTrue(changed)
        self.assertTrue("\non:\n" in updated or "\n'on':\n" in updated)
        parsed = yaml.safe_load(updated)
        self.assertIn("on", parsed)
        jobs = parsed["jobs"]
        self.assertIn(SELECT_JOB_ID, jobs)
        self.assertEqual(jobs[SELECT_JOB_ID]["runs-on"], "ubuntu-slim")
        step_with = jobs[SELECT_JOB_ID]["steps"][0]["with"]
        self.assertEqual(step_with["token"], "${{ secrets.RUNNER_PROBE_TOKEN }}")
        self.assertEqual(step_with["mode"], "online")
        self.assertEqual(step_with["prefer"], '["self-hosted","macOS","ARM64","fern"]')

        self.assertEqual(jobs["build-macos"]["needs"], ["prepare", SELECT_JOB_ID])
        self.assertIn("|| 'macos-latest'", jobs["build-macos"]["runs-on"])

        self.assertEqual(jobs["build-macos-15"]["needs"], ["prepare", "build-macos", SELECT_JOB_ID])
        self.assertIn("|| 'macos-15'", jobs["build-macos-15"]["runs-on"])

        self.assertEqual(jobs["build-linux"]["runs-on"], "ubuntu-24.04")
        self.assertNotIn("needs", jobs["build-linux"])

    def test_skips_expression_and_self_hosted_runs_on(self):
        source = """name: Dynamic
on: push
jobs:
  custom:
    runs-on: ${{ inputs.runner }}
    steps:
      - run: echo hi
  selfhosted:
    runs-on: [self-hosted, macOS, ARM64]
    steps:
      - run: echo hi
"""
        updated, changed = transform_workflow_text(source)
        self.assertFalse(changed)
        self.assertEqual(updated, source)

    def test_route_macos_workflows_directory_and_opt_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            wf_dir = Path(tmp)
            (wf_dir / "ci.yml").write_text(
                "name: CI\non: push\njobs:\n  mac:\n    runs-on: macos-latest\n    steps:\n      - run: echo 1\n",
                encoding="utf-8",
            )
            (wf_dir / "dyn-receipt.yml").write_text(
                "name: Receipt\non: push\njobs:\n  r:\n    runs-on: macos-latest\n    steps:\n      - run: echo 1\n",
                encoding="utf-8",
            )
            disabled = route_macos_workflows(wf_dir, enabled=False)
            self.assertEqual(disabled, [])

            rewritten = route_macos_workflows(wf_dir, enabled=True)
            self.assertEqual(rewritten, ["ci.yml"])
            self.assertIn(SELECT_JOB_ID, (wf_dir / "ci.yml").read_text(encoding="utf-8"))
            self.assertNotIn(SELECT_JOB_ID, (wf_dir / "dyn-receipt.yml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
