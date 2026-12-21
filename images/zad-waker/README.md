# zad-waker

The tiny pod that stands in for a **sleeping** ZAD deployment (sleep-mode). While a
deployment is asleep its application runs at `replicas: 0`, so a separate, always-on pod
must catch incoming requests, show an "application is starting" page, and ask ZAD to
wake the deployment. This is that pod.

It shares the application component's Service and Ingress: its Deployment carries the
same `app: <unique_name>` label and `component: application` (the Service selector),
plus `zad-role: waker` so the two Deployments are distinguishable. While the app has
zero pods the waker is the only endpoint; once the app is back, the waker's readiness
probe flips to `503` and Kubernetes removes it from the EndpointSlice — the app takes
over with no gap. When the app goes back to sleep the probe flips back to `200`: the
same pod may well serve the next sleep cycle, because an unchanged waker Deployment is
not replaced between sleeps.

## Base image

`gcr.io/distroless/static-debian12:nonroot`. Static `CGO_ENABLED=0` binary, runs as
UID 1001, no writable paths — compatible with OpenShift's `restricted-v2` SCC and a
read-only root filesystem. `GOMAXPROCS`/`GOMEMLIMIT` are set so the Go runtime sizes to
the container (100m CPU / 64Mi), not the node.

## Environment variables

Supplied by the waker ConfigMap (`<unique_name>-waker-config`) and Secret
(`<unique_name>-waker-token`).

| Variable | Description |
| --- | --- |
| `ZAD_API_URL` | In-cluster base URL of the OPI API (e.g. `http://operations-manager.rig-system.svc.cluster.local:8000`) |
| `ZAD_PROJECT` | Project name |
| `ZAD_DEPLOYMENT` | Deployment name |
| `ZAD_APP_TITLE` | Title shown on the page (defaults to the deployment name) |
| `ZAD_APP_DESCRIPTION` | Optional description shown on the page |
| `ZAD_WAKE_MODE` | `auto` \| `confirm` \| `manual` |
| `ZAD_POLL_INTERVAL_SEC` | Seconds between status polls to ZAD (default 3) |
| `ZAD_WAKE_TOKEN` | Per-deployment wake token, sent as `X-Wake-Token` (from the Secret) |
| `ZAD_PORT` | Port to listen on (default 8080). Must equal the port the application's Service targets: the waker has no Service of its own, it joins the application's by carrying the same `app` label. |

## Routes

| Route | Behaviour |
| --- | --- |
| `GET /__zad/healthz` | Always `200` (liveness/startup) |
| `GET /__zad/ready` | `200` while the app is not back, `503` once it is (so the waker leaves the EndpointSlice). Returns to `200` when the app sleeps again |
| `GET /__zad/status` | JSON `{state, title, description, mode, elapsed}` |
| `POST /__zad/wake` | Start the wake (idempotent, single-flight). `403` in `manual` mode. `405` for other methods |
| `GET /__zad/assets/<hash>/...` | The embedded NLDD files, cached forever. Served in every mode, counts as no visit and wakes nothing |
| `GET /robots.txt` | `User-agent: * / Disallow: /` |
| everything else | The `200` "starting" page; in `auto` a browser GET also triggers the wake |

## Wake modes

- **auto** — the first browser GET triggers the wake; the page shows a spinner and reloads when ready.
- **confirm** — the page shows a button; nothing happens until the visitor clicks it. Crawlers and link previews cannot wake the app.
- **manual** — the page only informs the visitor that an admin must start the app; `POST /__zad/wake` is `403`. The waker still polls and steps out of traffic when an admin wakes the app via the UI/API.

Single-flight: a hundred simultaneous visitors cause exactly one wake call to ZAD per
sleep cycle, so one commit. On failure the wake is retried up to three times with backoff,
then the page shows an error. See features/sleep-mode.md for how the page reacts to
expired wakes.

The single-flight is released as soon as that wake is over: when the app has been back and
sleeps again, when ZAD reports `sleep_state: sleeping` after the wake call (the sweeper
gave up on a `waking` whose app never got ready), and 60 seconds after a failed wake, on
the first visit or click after that pause (a visit too, because in confirm mode the error
panel carries no button). An OPI that does not send `sleep_state` yet keeps the behaviour
from before.

A wake that ZAD accepted but never rendered is counted as failed: ZAD reporting the
deployment `awake` while the app is not back, for longer than `awakeWithoutAppGrace`
(2 minutes), means this pod should no longer exist, so the next visit or click asks again
and that call makes ZAD re-render the deployment.

## The pages

Both pages are built with the NLDD design system (`<nldd-*>`). The bundle, the stylesheets
and the fonts are embedded with `go:embed` and served under `/__zad/assets/<hash>/`, so the
image needs neither a CDN nor OPI to render them: it stands in front of someone else's
application, and for the same reason it carries no ZAD navigation bar.

The Node stage of the Dockerfile fills `web/assets` from `web/package.json`, which pins
`@nldd/design-system` on the same version as `images/keycloak-zad/theme`. A test guards
that the two pins stay equal
(`operations-manager/python/tests/test_zad_waker_nldd_pin.py`). Only the placeholder in
`web/assets` is committed, so `go build` and `go test` work without Node; the tests that
read a real asset skip when it is not there.

Add an asset and the path changes by itself: the segment is a content hash over everything
embedded, which is what makes `Cache-Control: immutable` safe.

## Registry

Published to `ghcr.io/minbzk/base-images/zad-waker` with a CalVer tag plus `latest`. OPI's
ghcr→RCR rewrite handles the pull on ODCN.

What runs is pinned on a digest in
`operations-manager/python/opi/services/catalog/sleep_mode/images.yaml`, the default of
`SLEEP_MODE_WAKER_IMAGE`. Raising it is a separate deploy decision: publish, put the new
digest there, release OPI.

## Building and publishing

```bash
# Go tests and vet need no Node and no Docker
cd images/zad-waker && go vet ./... && go test ./...

# Local build + smoke test
docker build -t zad-waker:test images/zad-waker/
docker run --rm -e ZAD_WAKE_MODE=confirm -e ZAD_APP_TITLE="My app" -p 8080:8080 zad-waker:test

# Build and push (CalVer + latest)
task publish-waker

# The digest to pin in sleep_mode/images.yaml
docker buildx imagetools inspect ghcr.io/minbzk/base-images/zad-waker:latest
```
