"""Automatic macos-* runner routing for forwarded dyn-workflows."""

import json
import sys
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent / "vendor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))
import yaml  # noqa: E402


SELECT_JOB_ID = "dyn-select-macos-runner"
DEFAULT_PREFER = '["self-hosted","macOS","ARM64","fern"]'
DEFAULT_MODE = "online"
DEFAULT_PROBE_SECRET = "RUNNER_PROBE_TOKEN"
DEFAULT_ACTION_REF = "repotea-workspace/kangumi/github-actions/select-runner@main"


def _is_macos_hosted_label(value):
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped or "${{" in stripped:
        return False
    return stripped.lower().startswith("macos-")


def _normalize_needs(existing, added):
    if existing is None:
        return [added]
    if isinstance(existing, str):
        return [existing] if existing == added else [existing, added]
    if isinstance(existing, list):
        items = list(existing)
        if added not in items:
            items.append(added)
        return items
    return [added]


def _normalize_prefer_json(prefer_raw):
    text = (prefer_raw or "").strip()
    if not text:
        return DEFAULT_PREFER
    if text.startswith("["):
        parsed = json.loads(text)
        if isinstance(parsed, list) and parsed and all(isinstance(x, str) and x.strip() for x in parsed):
            return json.dumps([x.strip() for x in parsed], separators=(",", ":"))
        raise ValueError("macos_self_hosted_labels must be a non-empty JSON string array")
    labels = [part.strip() for part in text.split(",") if part.strip()]
    if not labels:
        raise ValueError("macos_self_hosted_labels must contain at least one label")
    return json.dumps(labels, separators=(",", ":"))


def _restore_top_level_on_key(data):
    """PyYAML safe_load parses unquoted YAML 1.1 `on:` keys as boolean True."""
    if not isinstance(data, dict) or True not in data:
        return data
    rebuilt = {}
    for key, value in data.items():
        rebuilt["on" if key is True else key] = value
    return rebuilt


def _build_selector_job(prefer_json, mode, probe_secret, action_ref):
    return {
        "name": "Select macOS Runner",
        "runs-on": "ubuntu-slim",
        "timeout-minutes": 2,
        "outputs": {
            "use-self-hosted": "${{ steps.select.outputs.use-self-hosted }}",
            "self-hosted-runs-on": "${{ steps.select.outputs.self-hosted-runs-on }}",
            "selected": "${{ steps.select.outputs.selected }}",
        },
        "steps": [
            {
                "id": "select",
                "uses": action_ref,
                "with": {
                    "org": "${{ github.repository_owner }}",
                    "token": f"${{{{ secrets.{probe_secret} }}}}",
                    "prefer": prefer_json,
                    "fallback": "macos-latest",
                    "mode": mode,
                },
            }
        ],
    }


def transform_workflow_text(text, *, prefer=DEFAULT_PREFER, mode=DEFAULT_MODE,
                            probe_secret=DEFAULT_PROBE_SECRET,
                            action_ref=DEFAULT_ACTION_REF):
    """Rewrite macos-* jobs in a workflow YAML string. Returns (new_text, changed)."""
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        return text, False
    jobs = data.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return text, False

    matched_jobs = [
        (job_id, job)
        for job_id, job in jobs.items()
        if job_id != SELECT_JOB_ID
        and isinstance(job, dict)
        and _is_macos_hosted_label(job.get("runs-on"))
    ]
    if not matched_jobs:
        return text, False

    prefer_json = _normalize_prefer_json(prefer)
    mode_norm = (mode or DEFAULT_MODE).strip().lower()
    if mode_norm not in ("online", "idle"):
        mode_norm = DEFAULT_MODE
    secret_name = (probe_secret or DEFAULT_PROBE_SECRET).strip() or DEFAULT_PROBE_SECRET

    data = _restore_top_level_on_key(data)
    new_jobs = {}
    if SELECT_JOB_ID not in jobs:
        new_jobs[SELECT_JOB_ID] = _build_selector_job(
            prefer_json=prefer_json,
            mode=mode_norm,
            probe_secret=secret_name,
            action_ref=action_ref,
        )

    matched_ids = {job_id for job_id, _ in matched_jobs}
    for job_id, job in jobs.items():
        if job_id in matched_ids:
            original_label = job["runs-on"].strip()
            escaped_label = original_label.replace("'", "''")
            updated = dict(job)
            updated["needs"] = _normalize_needs(updated.get("needs"), SELECT_JOB_ID)
            updated["runs-on"] = (
                f"${{{{ needs.{SELECT_JOB_ID}.outputs.use-self-hosted == 'true' "
                f"&& fromJson(needs.{SELECT_JOB_ID}.outputs.self-hosted-runs-on) "
                f"|| '{escaped_label}' }}}}"
            )
            new_jobs[job_id] = updated
        else:
            new_jobs[job_id] = job

    data["jobs"] = new_jobs
    dumped = yaml.safe_dump(
        data,
        sort_keys=False,
        allow_unicode=True,
        width=4096,
    )
    return dumped, True


def route_macos_workflows(workflows_dir, *, enabled=True, prefer=DEFAULT_PREFER,
                          mode=DEFAULT_MODE, probe_secret=DEFAULT_PROBE_SECRET,
                          action_ref=DEFAULT_ACTION_REF):
    """Rewrite all forwarded workflow files containing macos-* jobs."""
    if not enabled:
        return []
    directory = Path(workflows_dir)
    if not directory.is_dir():
        return []

    rewritten = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix not in (".yml", ".yaml") or path.name == "dyn-receipt.yml":
            continue
        original = path.read_text(encoding="utf-8")
        updated, changed = transform_workflow_text(
            original,
            prefer=prefer,
            mode=mode,
            probe_secret=probe_secret,
            action_ref=action_ref,
        )
        if changed:
            path.write_text(updated, encoding="utf-8")
            rewritten.append(path.name)
    return rewritten
