# Ferry

Move OCI images across regions without sending cached layers again. Ferry preserves image manifest digests and unchanged multi-platform index digests. Neither side stages image layers on disk.

## How it works

1. `ferry sync` fetches selected source manifests and sends them, the destination path and tags to `POST /v1/plan`.
2. `ferry serve` authenticates the request and checks unique layer and config digests with up to eight parallel target registry HEAD requests. It returns a one-time plan ID and signed URLs for missing blobs only.
3. Up to four client workers stream directly from the source registry to the upload endpoint. Objects through 64 MiB use one PUT. Larger objects use 16 MiB parts with up to three attempts per part. Each worker buffers one part for retries.
4. `POST /v1/commit` sends the plan ID and ordered part ETags. The relay completes multipart uploads, streams blobs from storage to the target while checking SHA-256, deletes temporary objects, then publishes child manifests by digest and the root under every requested tag. Tag updates are not atomic.

## Install

Download `ferry-<os>-<arch>` (`.exe` on Windows) from a `ferry-v*` [release](https://github.com/repotea-workspace/kangumi/releases) and verify against `SHA256SUMS`. Or build from `services/ferry` with Go 1.26 or newer:

```sh
go build -o /tmp/ferry ./cmd/ferry
/tmp/ferry version
```

## Serve near the target

Use the binary or `ghcr.io/repotea-workspace/kangumi/ferry:v0.2.0` (defaults to `serve`). Inject secrets via the environment. Put the HTTP listener behind TLS and restrict access to trusted clients. `GET /healthz` is public; both POST routes require `Authorization: Bearer <token>`.

| Environment | Meaning |
| --- | --- |
| `FERRY_AUTH_TOKEN` | Required shared secret; use a long random value. |
| `FERRY_TARGET_REGISTRY` | Required host, e.g. `registry.example.com`, without scheme or path. |
| `FERRY_TARGET_USERNAME`, `FERRY_TARGET_PASSWORD` | Optional target credentials with pull and push access. |
| `FERRY_ALLOWED_REPO_PREFIX` | Optional literal path prefix. Include a trailing slash, e.g. `my-org/`, to restrict a namespace. |
| `FERRY_LISTEN` | Listener, default `:8080`. |
| `FERRY_S3_BUCKET` | Required private bucket. Grant object read, write, delete and multipart abort on `ferry/`. |
| `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Required signing region and storage credentials. `AWS_SESSION_TOKEN` is optional. |
| `FERRY_S3_INTERNAL_ENDPOINT` | Optional service URL for reads, deletes and multipart control. Defaults to regional S3. |
| `FERRY_S3_UPLOAD_ENDPOINT` | Optional client-facing service URL for signing PUTs; defaults to the internal endpoint. Both must address the same bucket. |
| `FERRY_S3_PATH_STYLE` | Set `true` for path-style bucket addressing; default is virtual-host style. |

```sh
export FERRY_TARGET_REGISTRY=registry.example.com FERRY_ALLOWED_REPO_PREFIX=my-org/
export AWS_REGION=us-east-1 FERRY_S3_BUCKET=example-relay
export FERRY_S3_INTERNAL_ENDPOINT=https://storage.example.com
export FERRY_S3_UPLOAD_ENDPOINT=https://upload.example.com
ferry serve
```

Plans and signed URLs expire after 15 minutes. Use one relay instance or sticky routing: plans live in memory. An upload failure triggers an abort request; expired plans are also cleaned up. Configure bucket lifecycle rules to expire objects and abort incomplete uploads under `ferry/` after crashes. Each blob may use up to 10,000 parts. Plan requests are limited to 16 MiB. Treat signed URLs as secrets.

## Sync

Set `FERRY_AUTH_TOKEN` on the client. Private sources also use `FERRY_SOURCE_USERNAME` and `FERRY_SOURCE_PASSWORD`. Prefer these over `--relay-token`, `--source-username` and `--source-password` to keep secrets out of process arguments.

```sh
ferry sync --source source.example.com/my-org/my-app:stable \
  --target-repo my-org/my-app --target-tags stable,latest \
  --relay-url https://relay.example.com
```

The relay URL can also come from `FERRY_RELAY_URL`. Counts describe unique layers; transferred MB include config blobs. Repeat the command to reuse the target cache.

By default, Ferry skips BuildKit attestations. If one platform remains, tags point directly to its manifest. If several remain, removing entries changes the index digest. Use `--skip-attestations=false` to copy the original index including attestations, or `--platform linux/amd64` to copy only that platform. A missing platform in an index is an error.

## GitHub Action

The composite action downloads the prebuilt Ferry binary for the runner and verifies its SHA-256 checksum against the release's `SHA256SUMS` before running it. No Go installation or checkout of the calling repository is needed.

When the action ref starts with `ferry-v`, the action downloads that release. Other refs use the most recently published stable Ferry release. Set `version` to a release tag (for example, `ferry-v0.2.0`) or `latest` to override this default. Latest release discovery requires `jq`.

```yaml
steps:
  - uses: repotea-workspace/kangumi/github-actions/ferry@main
    with:
      source: source.example.com/my-org/my-app:stable
      platform: linux/amd64 # optional; omit to sync all platforms
      skip-attestations: 'true' # default
      source-username: ${{ secrets.SOURCE_USERNAME }}
      source-password: ${{ secrets.SOURCE_PASSWORD }}
      target-repo: my-org/my-app
      target-tags: stable,latest
      relay-url: https://relay.example.com
      relay-token: ${{ secrets.RELAY_TOKEN }}
```

## Development

Run `go test -race ./...` and `go vet ./...`. Tests use local HTTP registries and mock storage. Keep generated binaries outside the checkout.

Run `go test -count=1 -run '^TestPublicTree$' .` to check the checkout against the host allowlist and SHA-256 fingerprints of restricted identifiers. The same check runs without secrets on forks, pushes and releases. Keep examples under `example.com`, `example.org` or `example.net`. Fingerprints are not encryption: never use this mechanism for credentials.

License: [MIT](LICENSE).
