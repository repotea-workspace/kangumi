#!/usr/bin/env python3
"""CLI wiring for source-owned forwarding receipts."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dyn-common"))
from dispatch import finish_dispatch, prepare_dispatch
from github_api import GitHub
from macos_runner_routing import (DEFAULT_MODE, DEFAULT_PREFER, DEFAULT_PROBE_SECRET,
                                  route_macos_workflows)
from status_policy import requested_checks
from source_metadata import SHA, read_metadata, write_outputs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("prepare", "finish", "fail"))
    parser.add_argument("--metadata-dir", default=".github")
    parser.add_argument("--execution-sha")
    args = parser.parse_args()
    env = os.environ
    policy = requested_checks(env.get("CHECKS", ""), env.get("STATUS_POLICY", ""))
    token = env.get("SOURCE_STATUS_TOKEN", "")
    api = GitHub(token, env["GITHUB_API_URL"]) if policy or token else None
    if args.operation == "prepare":
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
        prepare_dispatch(
            api, env, event, env["EXECUTION_OWNER"], policy, args.metadata_dir,
            Path(__file__).with_name("receipt.yml"),
            metadata_format=env.get("METADATA_FORMAT", "legacy"),
        )
        routing_enabled = (env.get("MACOS_RUNNER_ROUTING", "true") or "true").strip().lower() not in (
            "0", "false", "no", "off",
        )
        rewritten = route_macos_workflows(
            Path(args.metadata_dir) / "workflows",
            enabled=routing_enabled,
            prefer=env.get("MACOS_SELF_HOSTED_LABELS") or DEFAULT_PREFER,
            mode=env.get("MACOS_RUNNER_MODE") or DEFAULT_MODE,
            probe_secret=env.get("MACOS_RUNNER_PROBE_SECRET") or DEFAULT_PROBE_SECRET,
        )
        if rewritten:
            print(f"Configured macos-* runner routing for: {', '.join(rewritten)}")
    else:
        metadata = read_metadata(args.metadata_dir, env["GITHUB_REPOSITORY"])
        finish_dispatch(api, env, metadata, args.execution_sha if args.operation == "finish" else None)
        if args.operation == "finish" and not metadata["policy"]:
            if not SHA.fullmatch(args.execution_sha or ""):
                raise ValueError("execution SHA must be immutable")
            directory = Path(env["RUNNER_TEMP"]) / ("dyn-dispatch-" + env["GITHUB_RUN_ID"] + "-" + env["GITHUB_RUN_ATTEMPT"])
            directory.mkdir(parents=True, exist_ok=True)
            receipt = directory / "receipt.json"
            manifest = {
                ".github/workflows/" + path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted((Path(args.metadata_dir) / "workflows").iterdir())
                if path.is_file() and path.suffix in (".yml", ".yaml") and path.name != "dyn-receipt.yml"
            }
            receipt.write_text(json.dumps({"metadata": metadata, "execution_sha": args.execution_sha,
                                           "workflow_manifest": manifest}) + "\n")
            write_outputs(env["GITHUB_OUTPUT"], {"receipt": receipt})


if __name__ == "__main__":
    main()
