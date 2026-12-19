# Subscription quotas through CLIProxyAPI

The optional quota adapter displays upstream subscription usage in the native
Hermes model picker. OpenAI/Codex reports its actual time windows, Claude reports
session and weekly windows (including model-specific windows), and Gemini CLI
reports model quota buckets and reset times. Google accounts authenticated through
Antigravity use its quota summary for both weekly and five-hour group windows. It does not infer plan limits or
substitute the proxy's local request/token counters for subscription quotas.
API-key accounts without a compatible subscription endpoint remain unavailable.

Use the official CLIProxyAPI image; no fork or OAuth credential duplication is
required. The adapter uses the v8.0.13 management `auth-files` and `api-call`
interfaces. OAuth refresh remains owned by the proxy. The `quota/fetch` interface
requires a registered quota plugin or declarative probe and is not assumed to
support these accounts automatically.

## Deploy beside an existing proxy

Add `deploy/optional/proxy-quota` as a Kustomize component to the proxy overlay,
using the distribution's immutable Hermes image for `hermes-personal:initial`.
The component expects a deployment/container named `cli-proxy-api`, a `config`
volume containing `config.yaml`, and the pod label
`app.kubernetes.io/name: cli-proxy-api`. It preserves inference, routing and the
existing OAuth volume. Mount a Secret named `cli-proxy-quota` containing a random
management `key` of at least 32 characters. Use your existing secret manager or
SealedSecrets; never commit its plaintext.

An init container generates the proxy configuration in memory, enabling management
with `allow-remote: false`. Do not set `MANAGEMENT_PASSWORD`: in v8.0.13 that variable
also enables remote management. Only the adjacent quota container receives the key.
The Hermes pod never receives it or OAuth tokens. No additional image family is
needed; the adapter reuses the pinned distribution Python image.

Allow ingress to TCP 8318 **only from the intended Hermes pods** using a
NetworkPolicy, and allow matching Hermes egress. Do not expose the quota Service
through an ingress or Tailscale: its read-only endpoint intentionally relies on
this cluster access boundary. It contains opaque account IDs, not account emails.
The only functional route is `GET /v1/usage`; it accepts no upstream URL, account,
mutation or credential arguments. `/healthz` reports process health separately
from upstream availability.

Add this optional block to Hermes config.yaml or its managed policy. Provider
slugs are instance-defined; map only the desired custom routes:

```yaml
proxy_usage:
  url: http://cli-proxy-quota.proxy.svc.cluster.local:8318
  providers:
    my-openai: codex
    my-google: gemini
    my-anthropic: claude
```

Each account has its own usage windows. Opening the picker starts a background
read and remains nonblocking; reopen after its first refresh. The adapter queries
the upstream endpoints every two minutes, including while Hermes is idle. No
model requests are made. Readings older than five minutes become unknown; failed
or empty responses never become a misleading zero. Reset times and window labels
come from provider data. Telemetry never changes model routing or benches accounts. Hermes calls
`on_fallback_activated` on every provider fallback, and any plugin that answers `{"compact": true}`
gets one context compaction. The quota plugin answers only for a `rate_limit` or `billing` fallback
from a proxy route whose quota is exhausted (error text or a cached account at 100%).
Gemini's reported buckets may omit other enforced limits; a displayed remaining
quota does not guarantee that a generation request will be accepted.

The Desktop picker shows an account badge beside each provider heading. Hover the
badge to see **every reported live window**, its remaining percentage, a bar and
its reset time. The usual five-hour and seven-day limits are independent rows.
Optional model-specific limits (including Fable) appear only when returned by the
provider; absent limits are never synthesized. Unknown accounts remain explicit.

Desktop and the Kubernetes backend are separate artifacts. Updating the backend
cannot add UI components to an older installed Desktop application. Build the
patched client from this distribution rather than assuming the official desktop
binary contains its patches:

```sh
python -m hermes_kubernetes.source.desktop --install --test --pack
# macOS: replace the application and reopen it, preserving its user data.
python -m hermes_kubernetes.source.desktop --install-app /Applications/Nyra.app
```

Unsigned builds for macOS (arm64), Linux (x64) and Windows (x64) are attached to
every distribution release (`hermes-desktop-<target>-<version>`). The `desktop`
workflow (`.github/workflows/desktop.yml`) also builds them for any branch: run it
manually and download the artifact from the run page or with
`gh run download <run-id> --repo <owner>/Nyra-Agent`. Nothing is signed.
macOS ships as a zip of `Nyra.app`, Linux as an `.AppImage` (`chmod +x` it
after downloading) and Windows as a portable `.exe` that runs without installing.
A zip downloaded in a browser needs
`xattr -dr com.apple.quarantine Nyra.app` on macOS (`gh run download` sets no
quarantine flag); Windows SmartScreen will warn about the unsigned executable.

Other platforms can run the native `pnpm run builder` targets in the prepared
`hermes-agent/apps/desktop` checkout (pnpm at the version `pm/lock.json` pins). Updating Desktop directly from upstream may
replace distribution UI patches; rebuild the client after adopting changes to
`patches/0007-desktop-quota-windows.patch`. The distribution CI exercises both the
account component and the actual model menu; no inference calls are required.

Native Hermes launchers use isolated Python and deliberately ignore `PYTHONPATH`.
The container links the distribution package into its explicit source root so
the running API can import this adapter in every dependency generation. Image
acceptance checks that import through the actual native launcher, rather than
relying on a `kubectl exec python` process with a different import path.

Antigravity credentials are grouped under the configured `gemini` route, while
using `retrieveUserQuotaSummary` and the credential's own project internally.
The adapter does not derive weekly usage from `fetchAvailableModels`, which only
reports model quotas. This follows the [official management client's quota request](https://github.com/router-for-me/Cli-Proxy-API-Management-Center/blob/main/src/utils/quota/constants.ts).

## Verification

`python -m unittest tests.quota.test_usage` tests provider normalization, real HTTP
route restrictions, stale/error handling, secret isolation and picker integration
with mocked provider responses. Native bridge coverage is listed in
`patches/series.json`. Use a deployment's automated acceptance script to inspect
the broker and the native picker without calling models. Native clients and
provider APIs can change independently; keep unavailable states visible rather
than synthesizing usage when an endpoint rejects the query.
