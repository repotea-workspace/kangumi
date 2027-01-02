#!/usr/bin/env python3
"""Select self-hosted organization runners when online, else fall back cleanly."""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_PREFER = ["self-hosted", "macOS", "ARM64", "fern"]
DEFAULT_FALLBACK = "macos-latest"
DEFAULT_API_URL = "https://api.github.com"


def parse_prefer(raw):
    text = (raw or "").strip()
    if not text:
        return list(DEFAULT_PREFER)
    if text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list) or not all(isinstance(x, str) and x.strip() for x in parsed):
            raise ValueError("prefer JSON must be a non-empty list of strings")
        return [x.strip() for x in parsed]
    labels = [part.strip() for part in text.split(",") if part.strip()]
    if not labels:
        raise ValueError("prefer must contain at least one label")
    return labels


def parse_fallback(raw):
    text = (raw or "").strip()
    if not text:
        return DEFAULT_FALLBACK
    if text.startswith("[") or text.startswith('"'):
        parsed = json.loads(text)
        if isinstance(parsed, str) and parsed.strip():
            return parsed.strip()
        if isinstance(parsed, list) and parsed and all(isinstance(x, str) and x.strip() for x in parsed):
            return [x.strip() for x in parsed]
        raise ValueError("fallback JSON must be a non-empty string or list of strings")
    return text


def list_org_runners(api_url, org, token, opener=None, timeout=15):
    base = (api_url or DEFAULT_API_URL).rstrip("/")
    encoded_org = urllib.parse.quote(org, safe="")
    runners = []
    page = 1
    while True:
        url = f"{base}/orgs/{encoded_org}/actions/runners?per_page=100&page={page}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "kangumi-select-runner",
            },
        )
        open_fn = opener or urllib.request.urlopen
        with open_fn(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        batch = payload.get("runners") or []
        runners.extend(batch)
        total = payload.get("total_count")
        if len(batch) < 100 or (isinstance(total, int) and len(runners) >= total):
            break
        page += 1
    return runners


def count_matching_runners(runners, required_labels):
    required = {label.lower() for label in required_labels}
    online = 0
    idle = 0
    for runner in runners:
        if not isinstance(runner, dict):
            continue
        if (runner.get("status") or "").lower() != "online":
            continue
        labels = {
            item["name"].lower()
            for item in (runner.get("labels") or [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        if required.issubset(labels):
            online += 1
            if not runner.get("busy", False):
                idle += 1
    return online, idle


def select_runner(org, token, prefer_raw, fallback_raw, mode="online",
                  api_url=DEFAULT_API_URL, opener=None):
    prefer = parse_prefer(prefer_raw)
    fallback = parse_fallback(fallback_raw)
    mode_norm = (mode or "online").strip().lower()
    if mode_norm not in ("online", "idle"):
        mode_norm = "online"

    org_clean = (org or "").strip()
    token_clean = (token or "").strip()
    online_count = 0
    idle_count = 0
    reason = ""

    if not org_clean:
        reason = "organization is empty; using fallback runner"
    elif not token_clean:
        reason = "probe token is empty; using fallback runner"
    else:
        try:
            runners = list_org_runners(api_url, org_clean, token_clean, opener=opener)
            online_count, idle_count = count_matching_runners(runners, prefer)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
            reason = f"runner probe failed ({exc}); using fallback runner"

    available = idle_count if mode_norm == "idle" else online_count
    use_self_hosted = available > 0
    chosen = prefer if use_self_hosted else fallback
    selected = "self-hosted" if use_self_hosted else "fallback"

    if not reason:
        reason = (
            f"org={org_clean} mode={mode_norm} online={online_count} idle={idle_count} -> {selected}"
        )

    return {
        "runs-on": json.dumps(chosen, separators=(",", ":")),
        "use-self-hosted": "true" if use_self_hosted else "false",
        "self-hosted-runs-on": json.dumps(prefer, separators=(",", ":")),
        "selected": selected,
        "online-count": str(online_count),
        "idle-count": str(idle_count),
        "reason": reason,
    }


def write_outputs(path, outputs):
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


def main():
    env = os.environ
    result = select_runner(
        org=env.get("SELECT_RUNNER_ORG", ""),
        token=env.get("SELECT_RUNNER_TOKEN", ""),
        prefer_raw=env.get("SELECT_RUNNER_PREFER", ""),
        fallback_raw=env.get("SELECT_RUNNER_FALLBACK", ""),
        mode=env.get("SELECT_RUNNER_MODE", "online"),
        api_url=env.get("SELECT_RUNNER_API_URL", DEFAULT_API_URL),
    )
    print(f"::notice title=select-runner::{result['reason']}")
    output_file = env.get("GITHUB_OUTPUT", "")
    payload = {k: v for k, v in result.items() if k != "reason"}
    if output_file:
        write_outputs(output_file, payload)
    else:
        print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
