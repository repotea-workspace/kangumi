# Tsugeru

Tsugeru listens on port 8080. Supply `TSUGERU_APP_ID` and either `TSUGERU_APP_PRIVATE_KEY` (PEM) or `TSUGERU_APP_PRIVATE_KEY_FILE` (mounted PEM path). Set `TSUGERU_ALLOWED_EXECUTION_REPOS` to a comma-separated list of trusted `owner/repo` names.

- **Source repositories:** Install the GitHub App with **Commit statuses: read and write**. Tsugeru requests only `statuses: write` for status checks and updates.
- **Execution repositories:** By default, install the same App with **Actions: read** and **Contents: read** for workflow runs, jobs, and files. A nonblank `TSUGERU_EXECUTION_TOKEN` overrides the App for these reads only and needs both read permissions. If unset or blank, Tsugeru uses the App, never anonymous reads.

Tsugeru restricts each installation token to one repository and caches read and status tokens separately, even when both roles use the same repository.

Only enroll execution repositories where push access and the default branch are trusted: the service reads allowed owners from `.github/dynamic-status.yml` on the default branch and the source mapping from `.github/source.yml` at the execution SHA. It reports automatic push workflows, not the receipt workflow. It does not read private source code or artifacts.

Subscribe to `requested`, `in_progress` and `completed`, skipping receipt starts. Serialize events by execution run ID. Tsugeru reads the current run on every report, including attempt one. An active run posts `pending` (`Running on …`) without looking up jobs, which may not exist yet. Completed runs validate job identities before reporting success or failure, even when a delayed start triggered the report.

In the execution repository's trusted `workflow_run` receiver, grant `id-token: write` and use the following report step. `relay-audience` must match `TSUGERU_OIDC_AUDIENCE` (both default to `tsugeru-status`). Leave `relay-url` unset to retain existing dispatch and manual reconciliation behavior.

```yaml
- uses: repotea-workspace/kangumi/github-actions/dyn-status@main
  with:
    relay-url: https://relay.example.org
```

`GET /healthz` and `GET /readyz` return 200. `POST /v1/report` accepts a GitHub OIDC bearer token and JSON strings `execution_repository`, `execution_sha`, `run_id`, `run_attempt` identifying the triggering run. A successful report or no-op returns 204. Invalid tokens return 401, policy mismatches 403, and upstream failures 502.
