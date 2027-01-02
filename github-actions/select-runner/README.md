# select-runner

Select an organization's self-hosted GitHub Actions runner when online, and fall back to a GitHub-hosted runner otherwise.

## Usage

```yaml
jobs:
  select-runner:
    runs-on: ubuntu-slim
    outputs:
      macos_runner: ${{ steps.pick.outputs.runs-on }}
    steps:
      - id: pick
        uses: repotea-workspace/kangumi/github-actions/select-runner@main
        with:
          org: ${{ github.repository_owner }}
          token: ${{ secrets.RUNNER_PROBE_TOKEN }}
          prefer: '["self-hosted","macOS","ARM64","fern"]'
          fallback: macos-latest
          mode: online

  build-macos:
    needs: select-runner
    runs-on: ${{ fromJson(needs.select-runner.outputs.macos_runner) }}
    steps:
      - run: uname -a
```

## Notes

- `token` only requires a Fine-grained PAT with **Organization → Self-hosted runners: Read** permission.
- If `token` is empty or the GitHub API probe fails, the action logs a notice and falls back cleanly without failing the workflow.
- `mode: online` selects self-hosted whenever at least one matching runner is online (even if currently busy). Use `mode: idle` to spill over to `fallback` when all matching runners are busy.
