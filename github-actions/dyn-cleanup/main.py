#!/usr/bin/env python3
"""Plan cleanup from complete inventories, then recheck candidates before deletion."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from html import escape
import os
from pathlib import Path
import re
import sys
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dyn-common"))
from github_api import GitHub
from source_metadata import REPOSITORY, read_remote_metadata


FORWARDED = re.compile(r"(v[0-9]+\.[0-9]+\.[0-9]+)-([A-Za-z0-9_.-]+)")
ACTIVE = ("in_progress", "queued", "waiting")


def active_runs(api, root):
    names, shas = set(), set()
    for status in ACTIVE:
        runs = api.get(root + "/actions/runs", status=status, per_page=100)
        if runs["total_count"] > 1000:
            raise RuntimeError("Cannot safely enumerate all active runs")
        items = runs["workflow_runs"]
        for page in range(2, (runs["total_count"] + 99) // 100 + 1):
            items.extend(api.get(root + "/actions/runs", status=status,
                                 per_page=100, page=page)["workflow_runs"])
        if len(items) != runs["total_count"]:
            raise RuntimeError("Incomplete active run inventory")
        for run in items:
            names.add(run["head_branch"])
            shas.add(run["head_sha"])
    return names, shas


def protections(api, root, kind=None):
    repo = api.get(root)
    if not repo.get("default_branch"):
        raise RuntimeError("Need default branch for cleanup")
    if os.environ.get("GITHUB_ACTIONS") != "true" and repo.get("permissions", {}).get("push") is not True:
        raise RuntimeError("Need push access to see draft releases")
    branches = {repo["default_branch"]}
    if kind != "tags":
        for pull in api.pages(root + "/pulls", state="open"):
            branches.update((pull["head"]["ref"], pull["base"]["ref"]))
    names, shas = active_runs(api, root)
    releases = set()
    if kind != "heads":
        releases.update(release["tag_name"] for release in api.pages(root + "/releases"))
    return releases, branches, names, shas


def inventory(api, repository, root, keep, tag_cutoff, branch_cutoff):
    groups = defaultdict(list)
    dates = {}

    def committed(sha):
        if sha not in dates:
            value = api.get(root + "/git/commits/" + sha)["committer"]["date"]
            dates[sha] = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dates[sha]

    for tag in api.pages(root + "/tags"):
        name, sha = tag["name"], tag["commit"]["sha"]
        match = FORWARDED.fullmatch(name)
        if match:
            version, project = match.groups()
            metadata = read_remote_metadata(api, repository, sha)
            if metadata and metadata["execution_repository"].lower() == repository.lower():
                source = metadata["source"]
                if (source["ref_type"] == "tag" and source["ref_name"] == version
                        and source["repository"].split("/")[1] == project):
                    groups[project.lower()].append((committed(sha), name, sha))
                    continue
        yield "tags", name, sha, "not forwarded"

    for entries in groups.values():
        for index, (date, name, sha) in enumerate(sorted(entries, reverse=True)):
            reason = "newest" if index < keep else "recent" if date >= tag_cutoff else ""
            yield "tags", name, sha, reason

    for branch in api.pages(root + "/branches"):
        name, sha = branch["name"], branch["commit"]["sha"]
        reason = "protected" if branch["protected"] is not False else ""
        if not reason and committed(sha) >= branch_cutoff:
            reason = "recent"
        yield "heads", name, sha, reason


def guard(kind, name, sha, snapshot):
    releases, branches, names, shas = snapshot
    if kind == "tags" and name in releases:
        return "release"
    if kind == "heads" and name in branches:
        return "default or open PR"
    if name in names or sha in shas:
        return "active run"
    return ""


def cleanup(api, env, now, summary):
    repository = env["CLEANUP_REPOSITORY"]
    if not REPOSITORY.fullmatch(repository) or set(repository.split("/")) & {".", ".."}:
        raise ValueError("Expected owner/repository")
    root = "/repos/" + repository
    if env["DRY_RUN"] not in ("true", "false"):
        raise ValueError("dry-run must be true or false")
    dry = env["DRY_RUN"] == "true"
    keep, tags, branches = (int(env[key]) for key in (
        "KEEP_TAGS_PER_REPO", "MAX_TAG_AGE_DAYS", "MAX_BRANCH_AGE_DAYS"))
    if min(keep, tags, branches) < 0:
        raise ValueError("Retention values must be non-negative")

    refs = list(inventory(api, repository, root, keep, now - timedelta(days=tags),
                          now - timedelta(days=branches)))
    snapshot = protections(api, root)
    releases = snapshot[0]
    counts = Counter()
    changes = []
    try:
        for kind, name, sha, reason in refs:
            label = "Tags" if kind == "tags" else "Branches"
            reason = guard(kind, name, sha, snapshot) or reason
            path = kind + "/" + quote(name, safe="/")
            if not reason:
                if kind == "heads":
                    branch = api.get(root + "/branches/" + quote(name, safe=""))
                    if branch["protected"] is not False or branch["commit"]["sha"] != sha:
                        reason = "protected or changed"
                else:
                    target = api.get(root + "/git/ref/" + path)["object"]
                    if target["type"] != "commit" or target["sha"] != sha:
                        reason = "annotated or changed"
            if not reason and not dry:
                current = protections(api, root, kind)
                releases.update(current[0])
                reason = guard(kind, name, sha, current)
                if not reason:
                    api.request("DELETE", root + "/git/refs/" + path, attempts=1)
            if reason:
                counts[label, "kept"] += 1
            else:
                counts[label, "planned" if dry else "deleted"] += 1
                changes.append(path)
    except Exception:
        print("**Cleanup interrupted; counts are partial.**", file=summary)
        raise
    finally:
        print(f"## Dynamic cleanup: {repository} ({'dry run' if dry else 'live'})", file=summary)
        print(f"\nProtected release tags: {len(releases)}\n", file=summary)
        print("| Refs | Kept | Would delete | Deleted |\n|---|---:|---:|---:|", file=summary)
        for label in ("Branches", "Tags"):
            print(f"| {label} | {counts[label, 'kept']} | {counts[label, 'planned']} | "
                  f"{counts[label, 'deleted']} |", file=summary)
        for title, items in (("Protected releases", sorted(releases)),
                             ("Would delete" if dry else "Deleted", changes)):
            if items:
                print(f"\n### {title}\n", file=summary)
                for item in items:
                    print(f"- <code>{escape(item)}</code>", file=summary)


if __name__ == "__main__":
    client = GitHub(os.environ["CLEANUP_TOKEN"], os.environ["GITHUB_API_URL"])
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
        cleanup(client, os.environ, datetime.now(timezone.utc), output)
