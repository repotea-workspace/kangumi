"""Source-owned forwarding receipts and failed-trigger finalization."""

import re
from pathlib import Path
from urllib.parse import quote

from github_api import is_source_bot, post_status
from source_metadata import (LEGACY_FORMAT, LEGACY_SCHEMA_VERSION, SCHEMA_VERSION,
                             SHA, build_metadata, write_metadata)


AUTO_CONTEXT_PREFIX = "dynamic / "
DISPATCH_CONTEXT = "dynamic / dispatch"


def latest_dispatch(api, repository, sha):
    contexts = (DISPATCH_CONTEXT, repository.split("/", 1)[1] + "/dynamic-dispatch")
    return next((item for item in api.statuses(repository, sha) if item["context"] in contexts), None)


def generation(value):
    value = value or ""
    match = (re.match(r"^(?:Source run |Dynamic dispatch: source run )(\d+), attempt (\d+)(?::|$)", value)
             or re.search(r"\(#(\d+)\.(\d+)\)$", value))
    return tuple(map(int, match.groups())) if match else None


def description(source, text, target="", sha=None):
    suffix = (f"@{sha}" if sha else "") + f' (#{source["run_id"]}.{source["run_attempt"]})'
    if len(target) + len(suffix) > 140:
        text += target
    else:
        suffix = target + suffix
    return text[:140 - len(suffix)] + suffix


def dispatch_description(source, execution, state, sha=None, *, legacy_full_sha=False):
    verb = {"pending": "Forwarding", "success": "Forwarded"}.get(state, "Forward failed for")
    if sha and not legacy_full_sha:
        sha = sha[:7]
    return description(source, f'{verb} {source.get("ref_name") or ""}', f' → {execution}', sha)


def execution_ref(metadata):
    source = metadata["source"]
    repository = source.get("repository")
    if source.get("ref_type") == "branch":
        return repository
    if source.get("ref_type") == "tag" and source.get("ref_name") and repository:
        return source["ref_name"] + "-" + repository.rsplit("/", 1)[-1]
    return None


def dispatch_url(server, execution, metadata):
    url = f"{server}/{execution}/actions"
    target_ref = execution_ref(metadata)
    return url + "?query=branch%3A" + quote(target_ref, safe="") if target_ref else url


def source_run_url(server, repository, run_id):
    return f"{server}/{repository}/actions/runs/{run_id}"


def automatic_description(source, execution, state, conclusion=None):
    result = {"pending": "Running", "success": "Passed"}.get(state, f"Failed ({conclusion or 'unknown'})")
    return description(source, f'{result} on {execution} · {source["ref_name"]}')


def latest_automatic_statuses(api, repository, sha):
    """Return the latest status for each context owned by automatic reporting."""
    statuses = []
    seen = set()
    for status in api.statuses(repository, sha):
        context = status.get("context")
        if not isinstance(context, str) or context in seen:
            continue
        seen.add(context)
        if context.startswith(AUTO_CONTEXT_PREFIX) and context.casefold() != DISPATCH_CONTEXT:
            parsed = generation(status.get("description"))
            if parsed:
                statuses.append((status, parsed))
    return statuses


def _prepare_automatic_statuses(api, env, source, prior, execution):
    url = source_run_url(
        env["GITHUB_SERVER_URL"], source["repository"], source["run_id"]
    )
    description = automatic_description(source, execution, "pending")
    current_generation = (source["run_id"], source["run_attempt"])
    for status, generation in prior:
        # Only a rerun of the same source workflow run is known to have the
        # same ref and event selection. A different source run may target the
        # same SHA through a tag or another Trigger whose workflows are filtered.
        if generation[0] == current_generation[0] and generation[1] < current_generation[1]:
            post_status(api, source["repository"], source["sha"],
                        status["context"], "pending", description, url)


def prepare_dispatch(api, env, event, owner, policy, metadata_dir, sentinel_path,
                     metadata_format=LEGACY_FORMAT):
    schema_version = (
        LEGACY_SCHEMA_VERSION if metadata_format == LEGACY_FORMAT else SCHEMA_VERSION
    )
    metadata = build_metadata(env, event, owner, policy, schema_version=schema_version)
    directory = Path(metadata_dir)
    directory.mkdir(parents=True, exist_ok=True)
    write_metadata(directory, metadata, metadata_format)
    source = metadata["source"]
    if not policy:
        inject_receipt(directory, sentinel_path)
        if api is None:
            return metadata
    current = latest_dispatch(api, source["repository"], source["sha"])
    if current and is_source_bot(current):
        parsed = generation(current.get("description"))
        if parsed and parsed > (source["run_id"], source["run_attempt"]):
            raise ValueError("a newer source run already owns this SHA")
    prior = []
    if not policy:
        prior = latest_automatic_statuses(
            api, source["repository"], source["sha"]
        )
        current_generation = (source["run_id"], source["run_attempt"])
        if any(item_generation > current_generation for _, item_generation in prior):
            raise ValueError("a newer source run already owns an automatic status")
    else:
        post_status(api, source["repository"], source["sha"],
                    source["repository"].split("/", 1)[1] + "/dynamic-checks",
                    "pending", "Waiting for dynamic execution",
                    source_run_url(env["GITHUB_SERVER_URL"], source["repository"], source["run_id"]))
    status = post_status(
        api, source["repository"], source["sha"], DISPATCH_CONTEXT,
        "pending", dispatch_description(source, metadata["execution_repository"], "pending"),
        source_run_url(env["GITHUB_SERVER_URL"], source["repository"], source["run_id"]),
    )
    if not is_source_bot(status):
        raise ValueError("status_token must be the source repository GITHUB_TOKEN")
    if not policy:
        _prepare_automatic_statuses(api, env, source, prior, metadata["execution_repository"])
    else:
        inject_receipt(directory, sentinel_path)
    return metadata


def inject_receipt(directory, sentinel_path):
    target = directory / "workflows" / "dyn-receipt.yml"
    if target.exists():
        raise ValueError("dyn-receipt.yml is reserved by the forwarding protocol")
    target.write_bytes(Path(sentinel_path).read_bytes())


def finish_dispatch(api, env, metadata, execution_sha=None):
    if api is None:
        return
    source = metadata["source"]
    current_generation = (source["run_id"], source["run_attempt"])
    current = latest_dispatch(api, source["repository"], source["sha"])
    expected_url = source_run_url(env["GITHUB_SERVER_URL"], source["repository"], source["run_id"])
    execution = metadata["execution_repository"]
    actions_url = dispatch_url(env["GITHUB_SERVER_URL"], execution, metadata)
    if not current or not is_source_bot(current) or generation(current["description"]) != current_generation:
        return  # A newer source run owns this SHA now.
    if execution_sha:
        if current["state"] != "pending" or current["target_url"] != expected_url:
            return
        if not SHA.fullmatch(execution_sha):
            raise ValueError("execution SHA must be immutable")
        url = actions_url
        state = "success"
    else:
        forwarded_prefix = f'{env["GITHUB_SERVER_URL"]}/{execution}/commit/'
        target = current.get("target_url", "")
        pending = current.get("state") == "pending" and target == expected_url
        forwarded = (
            current.get("state") == "success"
            and (target == actions_url
                 or (target.startswith(forwarded_prefix) and SHA.fullmatch(target[len(forwarded_prefix):])))
        )
        if not pending and not forwarded:
            return
        url = expected_url
        state = "error"
    post_status(api, source["repository"], source["sha"], DISPATCH_CONTEXT, state,
                dispatch_description(source, execution, state, execution_sha), url)
    if not execution_sha and metadata["policy"]:
        post_status(api, source["repository"], source["sha"],
                    source["repository"].split("/", 1)[1] + "/dynamic-checks",
                    "error", "Dynamic forwarding did not complete", url)
    elif not execution_sha:
        for status, status_generation in latest_automatic_statuses(
                api, source["repository"], source["sha"]):
            if (status_generation == current_generation
                    and status.get("state") == "pending"
                    and status.get("target_url") == expected_url):
                post_status(
                    api, source["repository"], source["sha"], status["context"],
                    "error", automatic_description(source, execution, "error", "forwarding failed"), expected_url,
                )


def finalize_failed_trigger(api, env, event, trigger_path, policy="checks-v1"):
    run = event.get("workflow_run", {})
    repository = event.get("repository", {})
    if env.get("GITHUB_EVENT_NAME") != "workflow_run" or run.get("status") != "completed":
        raise ValueError("dispatch finalizer requires a completed workflow_run")
    if run.get("path") != trigger_path or run.get("conclusion") == "success":
        return
    source_repository = env["GITHUB_REPOSITORY"]
    if repository.get("full_name") != source_repository or run.get("repository", {}).get("id") != repository.get("id"):
        raise ValueError("workflow_run repository mismatch")
    sha = run.get("head_sha", "")
    if not SHA.fullmatch(sha):
        raise ValueError("invalid source SHA")
    current = latest_dispatch(api, source_repository, sha)
    expected = (run["id"], run["run_attempt"])
    url = source_run_url(env["GITHUB_SERVER_URL"], source_repository, run["id"])
    if current is not None and not (
        is_source_bot(current) and current["state"] == "pending"
        and current["target_url"] == url and generation(current["description"]) == expected
    ):
        return
    source = {"run_id": run["id"], "run_attempt": run["run_attempt"],
              "ref_name": run.get("head_branch") or sha[:7]}
    execution = env.get("EXECUTION_OWNER", "0xfe10") + "/dynamic-actions"
    if current and current["description"].startswith("Forwarding "):
        target = current["description"].rpartition(" → ")[2].split(" ", 1)[0]
        if re.fullmatch(r"[A-Za-z0-9-]{1,39}/dynamic-actions", target):
            execution = target
    post_status(api, source_repository, sha, DISPATCH_CONTEXT, "error",
                dispatch_description(source, execution, "error"), url)
    if policy:
        post_status(api, source_repository, sha, source_repository.split("/", 1)[1] + "/dynamic-checks",
                    "error", f'Dynamic forwarding {run.get("conclusion") or "failed"}', url)
    for status, status_generation in latest_automatic_statuses(api, source_repository, sha):
        if (status_generation == expected and status.get("state") == "pending"
                and status.get("target_url") == url):
            post_status(api, source_repository, sha, status["context"], "error",
                        automatic_description(source, execution, "error", run.get("conclusion")), url)
