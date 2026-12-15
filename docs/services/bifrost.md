# Bifrost Gateway for Cove

**Status: serving gateway.** Bifrost owns the model ladder behind
`llmproxy.cove` on the `bifrost` compose profile. The LiteLLM exit completed
in two phases (client cutover, then teardown on 2026-11-19); no LiteLLM
service, CLI group, vhost, or config remains in this repository. Design and
evaluation: [the LiteLLM exit musing](../musings/litellm-exit.md).

- **What it is**: [Bifrost](https://github.com/maximhq/bifrost) (Bifrost
  transports v2.3.2), an OpenAI-compatible LLM gateway with config-file
  governance, virtual keys, and ordered fallback routing. It carries the model
  ladder the retired LiteLLM deployment served, re-expressed as Bifrost routing
  rules with fallback chains.
- **Where it lives**: https://bifrost.cove/ and https://bifrost.cove.local/
  through nginx (loopback port bind `127.0.0.1:4002`). The dashboard is
  protected by the shared Cove Admin identity (ADR-017).
- **Client traffic**: all of it. Agents reach the gateway through the
  product-neutral `llmproxy.cove` endpoint (see "Client endpoint" below);
  `bifrost.cove` is the admin/debug surface.

## Quick Start

```bash
cove bifrost up        # provisions credentials, seeds runtime files, starts
cove bifrost status    # health + credential wiring (names only)
cove bifrost logs -f   # tail logs
cove bifrost down      # stop (data preserved)
```

`cove up` never starts Bifrost as a side effect — it is deliberately absent
from `_start_optional_services()`, because provisioning its virtual key and
config store is that command's own job. Starting it implicitly would race
that provisioning.

## Client endpoint: llmproxy.cove (product-neutral)

`llmproxy.cove` (+ `llmproxy.cove.local`) is THE canonical client-facing
OpenAI-compatible endpoint. The client contract is OpenAI-compatible HTTP,
so the hostname must outlive any single product: clients point at
`llmproxy.cove`, and a product swap changes the engine behind it without
touching a single client.

- **The product-swap line**: the alias vhost proxies to one IaC variable in
  `compose/nginx/default.conf.j2` — `set $llmproxy_upstream ...;`. That line
  names the ACTIVE proxy upstream: `http://bifrost:8080`. A future engine swap
  changes that line and its key in `llmproxy-auth.conf.j2`; nothing else does.
- **Edge authentication (clients hold ONE token)**: `llmproxy.cove` is the
  authentication edge, not a thin alias. Clients present a **client-scoped,
  cove-owned token** — never a backend credential — and nginx rejects anything
  else with `401` before an upstream sees the request. It then injects the
  ACTIVE backend credential toward the upstream (the Bifrost virtual key).
  Backend credentials never reach clients, so a proxy swap cannot strand a
  client credential.

  | credential | who holds it | where it lives | where it is read |
  | --- | --- | --- | --- |
  | client token | machine clients (opencode, omp, pi) | 1Password item `Cove LLM Proxy Client Key` (URL-keyed `https://llmproxy.cove.local/`, field `client_key`; shared across machines) plus the Vault `op-cache` entry | `cove up` resolves it (env `COVE_LLM_PROXY_CLIENT_KEY` -> compose `.env` -> Vault cache -> provision the item) and renders it into `nginx/llmproxy-auth.conf` at mode 0600 |
  | Bifrost virtual key | the edge and Bifrost only | gateway-generated, projected into compose `.env` as `BIFROST_CLIENT_VIRTUAL_KEY` | `cove up` renders it into the same 0600 file; the client never sees it |

  The rendered credential file (`compose/nginx/llmproxy-auth.conf`, rendered
  at mode `0600` and gitignored) carries two `map`s: one exact-match map of
  `"Bearer <client token>"`, and one that pairs every switchable upstream with
  its backend key. The public `default.conf` (world-readable in the
  container) only references `$llmproxy_authorized` and
  `$llmproxy_upstream_key`, so it holds no secret. An upstream missing from
  the map gets an empty key and fails closed at the upstream rather than
  borrowing another product's credential. `cove up` refuses to render when
  the client token is missing (never an unauthenticated or wildcard edge).
- **Streaming-critical settings**: `proxy_buffering off` and 3600s read/send
  timeouts, because the ladder serves 3600-second streams.
- **Product hostname is an admin/debug surface only**: `bifrost.cove` is the
  gateway console. It is not a client surface.
- **Wiring**: cert SANs, the bringup TLS-validation loop, the `/etc/hosts`
  entry, the landing card, and the `cove bifrost status` health probe plus
  upstream report. The dnsmasq resolver is wildcard-based
  (`address=/cove/` and `address=/cove.local/`), so both neutral names
  resolve with no per-name entry.

### Edge auth (completed migration)

Clients hold only the edge token from
`op://Private/Cove LLM Proxy Client Key/client_key` and point at
`https://llmproxy.cove/v1`; nginx injects the Bifrost virtual key server-side.
The former LiteLLM master-key credential is gone (it lived in the deleted
`LiteLLM Proxy` item).

Rollback is no longer a product swap: the LiteLLM surface is deleted and its
database was secure-deleted at teardown. Recovering that deployment would mean
restoring the pre-teardown release wheel **and** a backup of the deleted
pgdata, and re-pointing clients — a project, not a flip.

## Configuration ownership

IaC-first, with the same split the retired LiteLLM deployment used:

- **`compose/bifrost/config.json`** (git-tracked): the governance source. It
  carries `source_of_truth: "config.json"`, the auth settings, the three
  custom OpenAI-base provider instances **plus the built-in `ollama` provider
  for the System One decision tier**, the single virtual key, the twelve tier
  routing rules (ten canonical aliases — including the decision tier — plus
  the two deprecated `text:standard` aliases), and the served-name key
  `aliases` that `/v1/models` advertises. Seeded to `~/Documents/cove-data/bifrost/config.json`
  (first boot only; operator edits preserved, wedge-guarded).
- **`config.db`** (SQLite runtime store): **must pre-exist before the first
  container boot** — a file-only boot cannot carry governance, and the store
  also carries the generated virtual key and the pricing cache. Bringup and
  `cove bifrost up` both seed it as an empty, valid SQLite file (`0600`,
  never recreated when present). Bifrost mounts it writable at
  `app/data/config.db` and manages its contents; `config.json` pins the
  store path ABSOLUTE (`/app/data/config.db`) because the documented
  default (`config.db`) resolves against the image WORKDIR (`/app`), not the
  APP_DIR (`/app/data`) — observed 2026-10-27: with the default, the store
  (and the generated virtual key inside it) reset on every container
  recreation. With `source_of_truth: "config.json"`, file sections stay
  authoritative; the generated token is preserved by hash-matched re-seeds.
- **The client virtual key** is **Bifrost-generated** (v2.3.x turns every
  seeded or API-passed value into its own `sk-bf-...` token; the seed value
  is ignored — observed 2026-10-27). The declaration in `config.json`
  carries policy only (no `value` field). `cove bifrost up` fetches the
  generated token from the gateway's admin API after boot and projects it
  into the deployed compose `.env` as `BIFROST_CLIENT_VIRTUAL_KEY` (in-process,
  never printed; rotation via the dashboard refreshes it on the next `up`).
  Clients authenticate OpenAI-style: `Authorization: Bearer <BIFROST_CLIENT_VIRTUAL_KEY>`
  (or `x-bf-vk:`); requests with no credential get 401 (`enforce_auth_on_inference`).
- **`dnsmasq.conf`** (git-tracked): the egress allowlist (see Security
  posture). Seeded first boot only.
- **`local.env`**: the provider key file (`0600`) and the only file of record
  for `SYNTHETIC_API_KEY`. `cove bifrost up` writes an explicitly provided key
  and never overwrites an existing entry; with neither present it fails loudly
  with instructions. An ambient `SYNTHETIC_API_KEY` is not an input unless
  `COVE_ALLOW_AMBIENT_CREDENTIALS=1` is set deliberately; a divergence is
  reported with fingerprints, never values. `OLLAMA_API_KEY` is NOT written
  here: it arrives through the compose pass-through from the deployed `.env`
  where the workstation lane's SOPS projection lands it.
- **The ollama-cloud key** is NOT Cove's to hold (workstation-lane ownership
  ruling, 2026-10-26): the workstation's SOPS role projects
  `OLLAMA_API_KEY` into the deployed compose `.env`, and the compose service
  passes it through.

## The model ladder

Twelve tier aliases re-express as CEL routing rules (`model == '<tier>'`)
with ordered fallback chains. Eleven are chat tiers whose chain order is the
spend-first order: Synthetic subscription (1), ollama-cloud metered (2), the
infinite backstop (3). Wire ids are unchanged from the retired LiteLLM
configuration.
The twelfth, `vision:system1-classifier`, is a **decision tier** and is not
part of that ladder (see "The System One decision tier" below).

The standard tier serves **DeepSeek V4.1 Flash, which accepts image input**,
so per ADR-008 ("aliases lead with the modality") its canonical alias is
`vision:standard`. The former `text:standard` name stays resolvable as a
**deprecated alias pointing at the identical chain** while clients migrate
(see "Alias migration" below).

| Tier id | Chain (in order) |
| --- | --- |
| `text:light` | syn-subscription `hf:zai-org/GLM-4.7-Flash` → ollama-cloud `beam` → backstop `infinite:small:vision` |
| `vision:standard` | syn-subscription `hf:deepseek-ai/DeepSeek-V4.1-Flash` (image input) → ollama-cloud `deepseek-v4.1-flash` → backstop |
| `text:ultra-heavy` | syn-subscription `hf:zai-org/GLM-5.3` → ollama-cloud `glm-5.4` → backstop |
| `vision:heavy` | syn-subscription `hf:zai-org/GLM-5.3-Flash` → ollama-cloud `glm-5.3-flash` → backstop |
| `vision:super-ultra-heavy` | syn-subscription `hf:moonshotai/Kimi-K3.1-Pro` → ollama-cloud `kimi-k3.1-pro` → backstop |
| `nonstreaming:text:light` | syn-subscription `hf:zai-org/GLM-4.7-Flash` → ollama-cloud `beam` (2 hops, no backstop) |
| `nonstreaming:vision:standard` | syn-subscription `hf:deepseek-ai/DeepSeek-V4.1-Flash` (image input) → ollama-cloud `deepseek-v4.1-flash` (2 hops, no backstop) |
| `syn:large:text` | syn-subscription directly (1 hop) |
| `infinite:small:vision` | syn-infinite-backstop directly (1 hop) |
| `text:standard` | **deprecated alias** — same chain as `vision:standard` |
| `nonstreaming:text:standard` | **deprecated alias** — same chain as `nonstreaming:vision:standard` |
| `vision:system1-classifier` | **decision tier, not a chat tier** — built-in `ollama` provider `clef` on Ollama Cloud (1 hop, no fallback; served on `POST /v1/decisions`) |

Tier floors and the cost objective are defined in the 202604-workstation repo at `docs/design/Active/(DESIGN-002)-Model-Catalogue-Tier-Floor/(DESIGN-002)-Model-Catalogue-Tier-Floor.md`.

### The System One decision tier

`vision:system1-classifier` is a **decision** tier: it answers typed questions
on Bifrost's `POST /v1/decisions` (and the native `/typesafe/v1/systemone`
route), never a chat completion. It is named for the capability and leads with
the modality, per ADR-008 — Clef is a 27B multimodal decision model that reads
text, JSON, and images.

Why it needs the **built-in `ollama` provider** rather than a fourth custom
instance: Bifrost's `SupportedBaseProviders` (the custom-provider base list)
excludes `ollama`, and an `openai`-base custom provider would POST OpenAI's
`/v1/decisions` request shape at Ollama's `/v1/systemone` endpoint and
mis-parse the TypeSafe-shaped reply. The built-in provider speaks Ollama's
protocol: it converts the normalized decision request to the System One body
and calls `<base_url>/v1/systemone`. It **requires** a per-key
`ollama_key_config.url` — Bifrost's key validation refuses an ollama key without
it (`core/utils.go`: `ollama_key_config is required`), and live-verified
2026-10-29 the gateway skips such a key at startup and every request 400s with
`no_key_supports_model` (`network_config.base_url` is only a runtime fallback,
so both are set).

The tier is additive and reaches only the `ollama` provider — that is, it never
fans out to a chat deployment. It has **no fallback**: no second System One
provider is configured, and falling back to a chat tier would silently hand a
decision request to a model that cannot answer it, so the tier fails loudly
instead. `ollama.com` was already on the DNS allowlist (it is `ollama-cloud`'s
configured upstream), so no egress change was needed.

Capability is verified live, not assumed (2026-10-29, through this gateway):
a `predicate` question returned `0.9941`, and a `choice` question on a 16×16
solid-red PNG returned `colour = red` (`0.9903`) with
`routing_info = {"provider": "ollama", "model": "clef", "requested_model":
"vision:system1-classifier"}`.

### How a caller discovers the tiers

`GET /v1/models` advertises the served tier names. Bifrost builds the listing
from provider model catalogues; the tier names ride in as **static key
`aliases`** (a schema-defined map on a provider key), which the gateway
backfills into the listing even though they are not provider models. Every tier
is declared exactly once, on the key of its routing rule's primary provider,
carrying the rule's primary wire model as the value, so the discoverable list
cannot drift from what serves.

Two things had to change for the listing to be non-empty. First, `list_models`
was `false` on all three custom providers, and Bifrost's list-all fan-out
**skips** any provider whose `allowed_requests` forbids it — so with it off the
listing was `{"data":[]}`. It is now enabled on all three. Second, nothing
declared the tier names; the `aliases` map does now. Each key's `models`
allowlist is also narrowed from `["*"]` to the exact wire models the routing
rules send that key, so the listing carries only the models this gateway serves
(no upstream-catalogue noise) and the key is least-privilege.

Entries are provider-scoped: `syn-subscription/vision:standard`,
`syn-infinite-backstop/infinite:small:vision`, and the wire ids
(`syn-subscription/hf:deepseek-ai/DeepSeek-V4.1-Flash`). A client that sends the
provider-scoped tier name routes through the same routing rule as the bare
name, because Bifrost strips the provider prefix before evaluating the rule. A
live `GET /v1/models` against the pinned gateway returns 22 such entries and no
foreign models. The built-in `ollama` provider's decision tier surfaces the
same way (its key's `aliases` backfills `ollama/vision:system1-classifier`,
beside the allowlist entry `ollama/clef`).

Bifrost's schema still defines **no capability or modality field** for a model
or a routing rule, so `/v1/models` carries no vision flag and none is invented
for it. The capability is told by the alias name (`vision:standard`) and by the
routing rule's `description` (a real, schema-defined field the dashboard's
Routing Rules list renders), which the machine-readable API
`GET /api/governance/routing-rules` returns.

The capability is verified, not assumed: a 1×1 red PNG sent inline to the
standard tier (as `text:standard`, the name it carried at probe time) through
the running gateway returned HTTP 200 with the model answering `Red`, routed at
order 1 to `syn-subscription` `hf:deepseek-ai/DeepSeek-V4.1-Flash`
(`requested_model: "text:standard"`). The same wire evidence is recorded in the
workstation repo (2026-10-22, plus Synthetic's catalogue declaring
`input_modalities: ["text", "image"]`).

### Alias migration

`vision:standard` / `nonstreaming:vision:standard` are the canonical names;
`text:standard` / `nonstreaming:text:standard` are deprecated aliases to the
same chains, kept so the 34 bb project defaults and the client configs pinned
to the old ids keep working on merge night. Removing the deprecated rules is a
**later step**, and it requires all of the following first:

1. Every client surface moved off `text:standard` / `nonstreaming:text:standard`
   (the workstation-lane opencode provider config, the `omp` models template,
   `scripts/synthetic_catalog.py`, `tests/python/test_cove_alias_modality.py`).
2. The 34 remembered bb project defaults re-pointed to `vision:standard`.
3. The cove Bifrost cutover complete (done: `vision:standard` is the live name
   through `llmproxy.cove`).

Until then the deprecated rules must stay; a hard rename would 404 every
remembered default.

The infinite backstop is a **separate custom provider instance** pointing at
the same Synthetic endpoint, gated to `chat_completion_stream` only via
`allowed_requests`. That makes the streaming-only restriction structural: a
non-streaming request cannot reach the instance at all (verified in the live
smoke test — nothing reaches upstream). The non-streaming tiers simply omit
the backstop from their chains. This closes a gap the retired gateway had,
where a streaming-only backstop had to be trusted to configuration discipline.

## Stalled-stream escalation (TTFT cutoff)

A throttled Synthetic request does not fail: it accepts the stream and then
produces no first token, so nothing in the retry or fallback path fires until the
provider's 120-second request timeout expires. The tier rule carries a
**time-to-first-token cutoff** on its target (`ttft_timeout_ms`), which closes an
attempt that has produced no first token in time and moves to the next fallback.
The client never sees the slow attempt, because Bifrost streams nothing until an
attempt yields a first token.

### What the pinned version supports (v2.3.2)

- **Granularity is the routing target.** The store column is
  `routing_targets.ttft_timeout_ms`, and the file loader reads it from each
  `targets[]` entry. A rule-level `ttft_timeout_ms` is **silently ignored** by
  v2.3.2 (verified against the pinned image 2026-11-03: rule-level waited out an
  8-second stall; target-level escalated at 1.5 seconds). Current upstream docs
  and the dashboard present the field per rule; each rule here has exactly one
  target, so the two placements describe the same hop.
- **Streaming only.** Non-streaming requests ignore it and keep the provider
  request timeout.
- **The last attempt is never cut off.** The cutoff applies to each attempt that
  still has a fallback behind it.
- **No same-provider retry.** A TTFT miss goes straight to the next fallback and
  does not spend `max_retries`. A provider *request* timeout is also not retried
  (verified on the pinned image: `max_retries: 1` produced one attempt, then the
  fallback), so a stalled hop costs its timeout once, not twice.

### Measured distribution and the chosen threshold

Source: the retired gateway's spend logs (`LiteLLM_SpendLogs`, measured before
the exit), because Bifrost's own `logs_store` is disabled by the adoption gate. Window: the seven
days to 2026-11-03. `completionStartTime - startTime` is time to first token;
`request_duration_ms` is the whole request.

| Tier | n | p50 | p95 | p99 | p99.9 | max TTFT | max total |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `vision:standard` | 11,645 | 2.7s | 8.2s | 15.0s | 21.5s | 33.6s | 471.5s |
| `text:standard` (alias) | 5,192 | 2.7s | 6.2s | 9.7s | 25.4s | 37.8s | 214.7s |
| `text:light` | 7 | 7.5s | 17.4s | 19.1s | — | 19.5s | 19.5s |
| pooled light/standard | 16,859 | 2.7s | ~8s | 13.4s | 23.2s | 37.8s | — |
| heavy tiers (pooled) | 5,471 | — | — | ~25s | 103.4s | 127.9s | 553.4s |

**Threshold: 25,000 ms on `text:light`, `vision:standard`, and the deprecated
`text:standard` alias.** It sits just above the pooled p99.9 (23.2s), so it
escalates only the extreme tail: **7 of 16,859 requests (0.04%) exceeded 25s** in
the window. Twenty-nine exceeded 22s and three exceeded 30s.

The heavy tiers keep their 120s ceiling: **62 of 5,471 heavy requests (1.1%)
exceeded 25s**, and `vision:heavy` has a p99 of 25.0s. A cutoff there would
escalate healthy long generations, which is the failure mode a global timeout
reduction would produce. The non-streaming and single-hop tiers are untouched:
non-streaming ignores the field, and a rule without fallbacks is never cut.

Worst case per hop is now bounded at 25s for the two metered hops, with the
last (streaming-only) backstop still running under its own provider ceiling.

### The infinite backstop's own ceiling and queue

`syn-infinite-backstop` is the last-resort hop, the one that serves prompts too
large for any other tier, so it does not share the three chat providers' 120s
request ceiling. It carries `default_request_timeout_in_seconds: 240` and an
explicit `concurrency_and_buffer_size` of one worker with a ten-deep queue,
which keeps a burst of very large streams from occupying the provider at once.
Those were the live values on this host from 2026-11-30 but no source file
declared them, so the repo and the host disagreed; the repo now carries both,
and `test_infinite_backstop_ceiling_and_queue_are_declared` pins them.

### Where the change lands, and what reaches an existing host

The authoritative artefact is `compose/bifrost/config.json` (git-tracked, and the
source of the wheel's bundled copy). The deployed
`~/Documents/cove-data/bifrost/config.json` is seeded from it **first boot only**
(`force: false`), so a converge neither reverts the value nor delivers it: a fresh
install gets it, and an existing host keeps its current file until the operator
copies the new config and restarts the gateway (a gateway restart is a live
session interruption, so it is scheduled, never implicit).

### Reproduction

`TestBifrostLiveSmoke::test_ttft_cutoff_escalates_a_stalled_stream` runs the
pinned image against a mock that accepts the stream and stalls 6 seconds on the
primary. A test-only probe rule carries a 1.5-second target-level cutoff and the
same ordered fallback; the test asserts the fallback serves at roughly 1.5
seconds, that `x-bifrost-routing-info-is-fallback` and `x-bifrost-fallback-index:
1` are set, and that the primary was attempted exactly once. Opt in with:

```bash
COVE_ALLOW_LIVE_TESTS=1 uv run --directory cli pytest -m live \
  cli/tests/test_bifrost.py::TestBifrostLiveSmoke::test_ttft_cutoff_escalates_a_stalled_stream
```

The 25,000 ms shipped value itself is pinned by
`TestBifrostConfigValidation::test_latency_sensitive_tiers_carry_a_ttft_cutoff`,
which also holds the heavy, non-streaming, and single-hop tiers clear of the
field.

## Regime governor (windowed escalation)

The per-request cutoff above bounds one stalled stream. It does not notice a
*regime*: a stretch of minutes in which most requests on a tier are slow. The
measured regimes had median first-token times of 8.4 to 19.2 seconds against a
baseline of 1.3 to 4.3 seconds, and they were load-shaped (all 200s, no 429s,
three of four windows below the median request rate).

Bifrost v2.3.2 has no windowed latency primitive: routing rules are static CEL
matches and `ttft_timeout_ms` is per request. The windowed rule therefore runs
as a small controller outside the gateway, `cove bifrost governor`, one pass per
invocation (dry-run by default, `--apply` to act). A systemd timer, launchd job,
or cron entry runs it every minute.

- **Signal**: Bifrost's `bifrost_stream_first_token_latency_seconds` histogram,
  scraped from `/metrics` with the dashboard Basic credentials. The histogram is
  cumulative, so each pass keeps a bucket snapshot and a 15-minute ring of
  deltas; the median is read from the sum of those deltas.
- **Evidence paths**: the ordinary path needs 20 samples in the window. The
  low-rate path needs 8 samples spanning at least 10 of the window's 15
  minutes, because a rate low enough never to reach 20 is exactly where the
  provider is worst: the 95-minute regime on 2026-11-01 ran at a 19-second
  median with about 37 requests an hour, so its window held nine samples and
  the 20-sample floor never cleared. Eight is the floor below which a median
  stops being worth acting on, since at seven samples a single request moves it
  a full bucket; the span requirement keeps eight requests packed into two
  minutes from standing in for a regime.
- **Threshold**: the pooled median across `rr-vision-standard` and
  `rr-text-standard` at or above **6,000 ms** escalates. The highest ordinary
  prompt-band median is 4,300 ms (250k+ tokens outside a regime) and the lowest
  regime median is 8,400 ms, so 6 seconds sits between the two populations. A
  median of 20 over 8 seconds requires 11 slow requests out of 20, which does
  not occur outside a regime (4.4% of requests exceed 8 seconds; inside a
  regime 58% to 100% do).
- **Action**: both standard rules swap their target to
  `ollama-cloud/deepseek-v4.1-flash` and their fallbacks to the streaming-only
  backstop. Restore at a pooled median of **4,000 ms** or below, or at the
  dwell limit.
- **Caps**: at most 3 episodes per hour, 8 per week, 15 minutes per episode,
  and a 10-minute cooldown after an episode. Worst case is 2 hours per week
  (about 12% of the week) fully escalated. Replayed over the measured week
  (2026-10-27 to 2026-11-03) the rule with the 20-sample floor alone produced 5
  episodes covering 359 standard-tier requests (2.1% of tier traffic); with the
  low-rate path it produces 8, which is the weekly cap, covering 320 requests
  (1.9%). The low-rate path spends the budget earlier and on shorter episodes,
  so the cap is reached during the worst regime rather than after it. That is
  the intended trade: the budget goes to the stretch where the provider is
  worst. The caps are what bound the waste, since the legacy Ollama weekly
  ceiling is unquantified.
- **Net underneath**: the merged 25,000 ms per-request `ttft_timeout_ms` stays
  on the escalated target too, so a single stalled stream still cuts even during
  an episode.
- **Fail-safe**: the governor mutates the gateway's rule store transiently and
  writes its original targets to a 0600 state file. A gateway restart re-syncs
  `config.json` and reverts to Synthetic. A metrics counter reset (restart)
  rebaselines instead of firing. No samples, no action.

**Why latency and not load.** Do not add a stream-count trigger. Over the same
week, first-token time correlated at **-0.118** with the number of our streams
in flight and at **+0.444** with prompt tokens, and once prompt size is held
fixed concurrency has no effect: the 100k to 200k band ran at a 2.45 second
median with no other stream in flight and 2.45 seconds with four or more. The
worst regimes ran with one or two streams in flight, the two quietest windows
of the week. Peak concurrency was 11 streams in the window and 15 all-time
against 42,542 requests with no 429s, so the provider has never pushed back on
stream count. A rotation at three streams would have fired on 24% to 46% of
traffic, caught 14% to 35% of slow requests, and sent a quarter of the week's
requests to the fallback at a 2.40 second median, which is faster than the
tier's own 2.67 second median. The rule keys on the signal that actually moves,
which is why it fires both on the busy slow window and the empty one.

**Metric choice: first token, throughput, completion.** The trigger is time to
first token, and it should stay that way. The three candidates, measured over
16,858 standard-tier requests from 2026-10-27 to 2026-11-03:

| metric | median | 95th percentile | correlation with output length |
| --- | --- | --- | --- |
| time to first token | 2.67s | 7.60s | +0.027 |
| completion | 7.41s | 34.62s | **+0.815** |
| seconds per 1k output tokens | 8.49 | 15.89 | +0.058 |

**Completion time is unusable as a trigger.** It correlates at 0.815 with how
many tokens the answer contained, so it mostly measures answer length. A window
on 2026-10-28 had a 16.6 second median completion, a 2.6 second first token,
9.9 s/1k throughput, and 1,299 median output tokens: a long answer at normal
speed, indistinguishable from a degraded provider by completion time alone.

**Throughput is the right second signal if one is ever needed.** Seconds per
1,000 output tokens, or equivalently the median of
`bifrost_stream_inter_token_latency_seconds` times 1,000, correlates with output
length at +0.058 and so measures streaming health on its own. It is not
implemented for two reasons. The eight-episodes-per-week cap already binds
during the 2026-11-01 regime, so a second condition would displace coverage
rather than add it. And it would extend a component that has never been
scheduled, which is building for a future that a plan-tier decision may cancel.

**First token stays because it saw both regimes.** On 2026-10-31 the delay was
admission queueing: first token at 10.62 seconds, throughput at 7.55 s/1k,
which is better than the week median. A throughput rule would have slept
through it. On 2026-11-01 both signals collapsed together, 19 seconds and
198 s/1k, twenty-three times the median throughput. Outside that collapse,
first-token window medians spread 8.8 times while throughput medians spread 2.3
times, so the variance in this workload lives in admission.

**No series until traffic flows.** Bifrost documents
`bifrost_stream_first_token_latency_seconds`,
`bifrost_stream_inter_token_latency_seconds`, and
`bifrost_upstream_latency_seconds`, but the gateway has never carried a client
request through the tiers, so none of them has a series on this deployment. The
governor has therefore never been observed deciding against live data, only
against fixtures. Scheduling it is a live experiment rather than a switch-on:
run it dry first, and watch the first `--apply`.

The governor only sees Bifrost traffic, so it is inert until the client path is
re-pointed to `llmproxy.cove` and Bifrost serves the tiers. It is not started by
any converge.

## What's Hardened

- **Digest-pinned image**: `maximhq/bifrost:v2.3.2` pinned to its multi-arch
  manifest digest (overridable via `BIFROST_IMAGE` only with the full
  tag+digest pair; the compose default carries both).
- **Inference auth enforced by default**: `client.enforce_auth_on_inference`
  is `true`; a request with no (valid) virtual key gets 401 on every tier
  (live-verified 2026-10-27). Dashboard auth is disabled ON INFERENCE
  (`disable_auth_on_inference: true`) so the OpenAI-compatible contract
  holds: `Authorization: Bearer <token>` carries the virtual key; the
  dashboard/API surface itself stays username/password protected.
  Dashboard auth is enabled, and the generated virtual key is allowed on
  all three instances.
- **Request-body logging OFF** (adoption gate): `client.enable_logging:
  false`, `disable_content_logging: true`,
  `allow_per_request_content_storage_override: false`, and `logs_store`
  disabled entirely. Declared in IaC, pinned by tests.
- **Metadata spans to a local collector** (operator ruling dec_j29sxrb50arx):
  the `otel` plugin exports one trace per request to the `otel-collector`
  sidecar over OTLP/HTTP, so a substitution stays queryable after the fact.
  Spans carry model, provider, routing rule, `fallback_index`, token counts
  and `session.id` — and **no prompt text**: measured with a marker prompt
  (45 attributes, zero marker occurrences, zero span events, longest string
  a UUID). `disable_content_logging: true` on the plugin is what keeps it
  that way, and a test pins it, because the collector writes to a file on
  disk and a content leak there is the defect class the adoption gate exists
  to prevent.
  Volume is bounded twice: `plugin_span_filter` plus
  `export_overhead_spans: false` drops the export from 39 spans / 15.5 KB to
  2 spans / 3.8 KB per request (the rest is plugin hook spans), and the
  collector's file exporter rotates at 256 MB x (3 backups + 1) = 1 GB, with
  a 7-day cap. Append-only would be ~5.5 GB/year in the data root, so
  rotation is a gate pinned by tests, not a follow-up.
  The sidecar publishes no port and joins only the default network: the
  gateway reaches it by compose service name, which Docker's embedded
  resolver answers locally, so the fail-closed egress sink is untouched and
  `dnsmasq.conf` needs no new allowlist entry.
  The gateway's `depends_on: service_started` on the collector is deliberate:
  started is not healthy, so a collector that dies on a bad config leaves the
  gateway running and exporting into nothing. That is the expected failure
  shape — inference keeps working, and the gateway logs
  `[otel] failed to send request to <url>` once per export interval. Read that
  line as "the collector is down", not "the gateway is broken"; `cove bifrost
  status` and `docker logs cove-otel-collector` are where to look. It is not a
  health condition because a collector outage must never gate inference.
  The container declares **no healthcheck at all**. The pinned image is
  distroless — the only executable is `/otelcol-contrib`, with no shell and no
  `wget` — so the original `CMD-SHELL wget http://127.0.0.1:4318/` probe could
  never run and the container read `(unhealthy)` from its first interval
  (measured 2026-12-15: 164 consecutive failures). `validate` is not a
  substitute: it exits 0 on a collector that is not serving. Instead
  `cove bifrost status` prints `last span <age> ago` from the file exporter's
  output, so a stale timestamp beside live gateway traffic is the export
  breaking, and a fresh one is the only in-band proof the pipeline works. An
  idle gateway legitimately exports nothing, so the line never fails the
  command.
  Two drift notes. The image is digest-pinned in three carriers — the compose
  literal, the `cove_image_env_pins` map, and the first-boot `.env` line — and
  a test asserts the digest in all three, because a bare tag floats and a live
  Renovate run could move it. And the `plugin_span_filter` exclusion list names
  upstream plugins (`prompts`, `governance`, …) as Bifrost v2.3.2 registers
  them; a rename upstream would silently stop the exclusion and volume would
  grow back, so the names are re-read whenever `BIFROST_IMAGE` moves.
- **Egress allowlist (DNS choke)**: the gateway's `dns:` is pinned to
  `cove-bifrost-dns` (172.43.0.10), a minimal dnsmasq sink on the dedicated
  `bifrost-egress` network (172.43.0.0/24, outside Docker's default pools).
  The sink runs on a read-only rootfs with no pidfile written at all
  (`--pid-file=`, dnsmasq's no-pidfile form), publishes no ports, and
  NXDOMAINs every name except exactly three documented vendor contacts:
  `api.synthetic.new` and `ollama.com` (the inference providers), plus
  `getbifrost.ai` — Bifrost loads its pricing catalog from there at
  STARTUP and exits (crash-looped the container behind the sink, 2026-10-26
  converge). The allowlist's purpose is preventing QUIET egress growth, not
  forbidding every vendor contact: a startup fetch of a public pricing
  catalog is not telemetry and carries no prompt data. Vendoring a pricing
  snapshot was rejected — it goes stale, and wrong cost numbers are worse
  than a known contact. `compose/bifrost/dnsmasq.conf` carries the rationale
  in-file and the tests pin the exact three-name list.
  Caps: `cap_drop: ALL` plus
  `NET_BIND_SERVICE` (bind :53), `SETUID`, and `SETGID` (dnsmasq's
  startup privilege drop to the unprivileged `dnsmasq` user). The kernel
  clears those caps at the drop, so the long-running daemon holds none.
  **Caveat**: DNS enforcement does not stop direct-IP egress; the digest
  pin and the vendor-update hold are the anchors there.
- **Loopback-only**: the raw port binds 127.0.0.1; nginx is the ingress.

## Supply-chain finding (2026-10-26)

Upstream publishes **no image signatures, SBOM attestations, or SLSA
provenance** for the Bifrost images: `release-pipeline.yml` has no cosign and
no provenance step. Its hardening is real but different — fully SHA-pinned
GitHub Actions, step-security egress blocking, phone-gated release approval —
none of which is verifiable from a pulled digest. The verified anchors are:

1. the pinned multi-arch manifest digest (updated only via a deliberate pin
   bump), and
2. the vendor-update hold period (48-72h) between upstream release and pin
   adoption.

Nothing signature-based could be wired into bringup verification; the finding
is recorded here instead.

## Virtual key resolution (the spike's file-seeded VK finding, resolved)

The spike found a file-seeded virtual key failing to authenticate while an
API-created one worked. **Mechanism (established 2026-10-27 on v2.3.2,
live gateway):** Bifrost generates every virtual-key TOKEN itself
(`sk-bf-...`). A value provided at seed time — a literal or an `env.*`
reference in `config.json` — is ignored, and an admin-API-created key with a
provided value is regenerated too. The seeded ROW (id, policy, provider
configs) is honored; only the token is generated. A request bearing the
seed-provided value gets 401 `access not found`.

**Resolution:** the config's VK declaration carries policy only (no `value`
field); the store is durable (absolute path on the mounted bind), so the
generated token is created once and preserved by hash-matched re-seeds;
`cove bifrost up` fetches the token from the admin API after boot and
projects it into the compose `.env` as `BIFROST_CLIENT_VIRTUAL_KEY`. The
1Password item's short-lived `virtual_key` field from the first additive
build is superseded: the rotating, authoritative token lives in the gateway
(rotatable via the dashboard/API) and its fetched copy in the `.env`.

## Commands

`cove bifrost up` — provision credentials (1Password `Bifrost Gateway` item:
config-store encryption key and dashboard admin password; the admin username
comes from the shared Cove Admin item, ADR-017), seed the runtime files,
ensure the Synthetic provider key is present in `local.env`, and start the
profile (`up -d --build`, the sink image is built locally); after boot it
fetches the gateway-GENERATED client
virtual key from the admin API and projects it into the compose `.env`.

`cove bifrost status` — compose ps, credential-wiring booleans (SET/missing,
names never values), and the nginx health probe (an auth answer such as a
governance-gated 401 counts REACHABLE; only a dead probe or an unhealthy HTTP
answer is UNREACHABLE).

`cove bifrost down` / `cove bifrost logs [-n N] [-f]` as for other optional
services.

## Architecture

```
clients ──https──> nginx :443
         llmproxy.cove ── auth edge: client token only (401 otherwise)
                        ├─ injects $llmproxy_upstream_key (backend key, server-side)
                        └─> $llmproxy_upstream (the ACTIVE proxy; one IaC line)
                        ├─ bifrost :8080 (published 127.0.0.1:4002)
         bifrost.cove (admin console) ─> bifrost :8080
                                           │  config.json (ro) + config.db (rw)
                                           │  env_file local.env + compose .env
                                           ▼
                                DNS: cove-bifrost-dns (allowlist sink) ──> only api.synthetic.new, ollama.com, getbifrost.ai
                                           │
                                           ▼
                          syn-subscription / ollama-cloud / syn-infinite-backstop
```

## Test coverage

`cli/tests/test_bifrost.py` holds the config, compose, nginx, bringup, and
CLI suites (tier 1, default gate) plus the `live`-marked container smoke
(opt-in `COVE_ALLOW_LIVE_TESTS=1`): a self-managed `docker run` of the pinned
image against a local model-keyed mock upstream, verifying the 401 posture,
the file-seeded VK, ordered fallback (stream and non-stream), the single-hop
tiers, and the structural streaming-only gate. Rows live in
`docs/test-coverage-matrix.yaml`.

## Cutover record (complete)

The operator approved all four cutover decisions on 2026-10-26 and both
phases ran. This section records what happened; the runbook itself is
history and lives in [the exit musing](../musings/litellm-exit.md).

**Resolved decisions, as executed**

- **pgdata disposal**: the `litellm-db` postgres volume was secure-deleted at
  teardown (it held prompt-bearing request logs).
- **Key-rotation timing**: at cutover. The Synthetic key moved to the gateway's
  `local.env`; the ollama-cloud half stayed workstation-lane property.
- **1Password `LiteLLM Proxy` item**: retained through the drain week. The
  item itself is a workstation-lane/operator cleanup (the vault move leaves it
  unreachable from this host); the host's Vault cache entry is deleted.
- **Drain window**: one week between the client re-point and the teardown.
- **Client re-point target**: `llmproxy.cove` (see "Client endpoint" above).

### Phase 1 — cutover (done)

The product-swap line moved to `http://bifrost:8080`; the bifrost profile was
started; the neutral endpoint was smoke-tested with a real streaming request
through the ladder with the client token; the Synthetic key was rotated into
the gateway's `local.env`; the workstation lane replaced client credentials
with the edge token and scheduled the ollama-cloud rotation; the old vhost
drained for a week.

### Phase 2 — teardown (done, 2026-11-19)

1. LiteLLM stopped; both containers removed; the 374 MB prompt-bearing
   `pgdata` secure-deleted; the `cove-litellm:1.84.0` image pruned.
2. The host's `op-cache/private/litellm-proxy` Vault entry was deleted. The
   1Password `LiteLLM Proxy` item is left to the operator or the workstation
   lane: the vault move makes it unreachable from this host.
3. The code surface followed in one change: compose services and the
   `litellm` build context, the `litellm.cove` vhost and its auth-map entry,
   the `cove litellm` CLI group, the tests, the SBOM entries, and the
   operator docs.

**Still open by design:** the compose `OLLAMA_API_KEY` pass-through under the
Bifrost service's `environment:` block stays until the workstation lane
provisions `bifrost/local.env` and verifies it by fingerprint. Removing the
deployed `.env` line first would leave the gateway with a blank key (Compose
gives `environment` precedence over `env_file`, and an unset variable
interpolates to the empty string). That removal is a coordinated, separate
change; until then `local.env` and the pass-through must both resolve.

## Troubleshooting

### Gateway won't start

`docker logs cove-bifrost` — most commonly a missing credential: every
`env.*` reference in `config.json` must resolve (`BIFROST_ENCRYPTION_KEY`,
`BIFROST_ADMIN_USERNAME`, `BIFROST_ADMIN_PASSWORD`,
`SYNTHETIC_API_KEY` in `local.env`, `OLLAMA_API_KEY` from the workstation
projection). `cove bifrost status` names what is missing.

### Allowlisted provider is unreachable

The provider host must appear in `compose/bifrost/dnsmasq.conf`'s
`server=/host/resolver` lines AND in the config's provider `base_url`s under
the same hostname. Everything else NXDOMAINs by design — that is the
fail-closed posture, not a fault. The third contact, `getbifrost.ai`, is the
startup pricing-catalog fetch; removing it crash-loops the gateway (it
exits instead of starting degraded).

### Gateway crash-loops at startup

`docker logs cove-bifrost` — the classic shape is the pricing manager:
`failed to initialize pricing manager ... lookup getbifrost.ai ... no such
host`. The sink's allowlist copy under the data root may be stale after a
pin bump; re-seed `~/Documents/cove-data/bifrost/dnsmasq.conf` from
`compose/bifrost/dnsmasq.conf` and `docker restart cove-bifrost-dns`.

### Sink container restarts

`docker logs cove-bifrost-dns` and validate
`~/Documents/cove-data/bifrost/dnsmasq.conf` with
`docker compose --profile bifrost run --rm bifrost-dns dnsmasq --test -C
/etc/dnsmasq.d/bifrost.conf` (read-only mount: fix the data-root copy, not
the container).