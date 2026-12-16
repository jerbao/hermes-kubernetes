# Quota-aware cache routing: design

Status: approved by the owner on 2026-12-15: approach A, drain at 90%, `min_switch_reset_seconds` 600 s.

Implementation:
- nyra-gateway `feat/auto-drain-quota` (b268e86, plugin 0.5.0 in 6895c8f): `gptload/plugin/autodrain.go`.
- hermes-kubernetes `fix/quota-routing-0039` (a5fcd95): patch 0039 clears the flag in `restore_primary_runtime`.
- hermes-pessoal `feat/fallback-min-switch-reset` (49637515): the seven Claude-primary profiles.

Replaces the open questions of `2026-12-10-quota-aware-cache-routing-notes.md`.
Cards: t_12f0479b (this decision), t_57c2f5a8 (patch 0039 flag).

## What was measured (2026-12-14, production GPT-Load, subscription accounts, no paid API)

Bench: `/home/nyra/mesh-worktrees/bancada/t_12f0479b/` (`probe.py`, `*.log`). Quota read from
GPT-Load's account-scope `five_hour` utilization, resolution 1 percentage point (pp).

| Question | Result | Evidence |
|---|---|---|
| Is the cache shared between two Claude accounts? | **No.** A prefix written on account 7 was written again (8831 tokens, read 0) on account 3 when 7 was drained; the next call on 3 read it. | `xacct2.log` |
| Is it shared between two AccessKeys on the same account? | Yes: Open WebUI's key read the prefix Hermes's key wrote (3 of 3 trials). | `xacct.log` |
| Does a Claude cache read spend 5h quota? | **Not measurably.** 10 Opus calls reading 1,431,700 cached tokens: 0.16 → 0.16. Three uncached writes of 418,265 tokens: +2 pp. At the 2026-12-10 rate (1.50 pp per ~102k uncached tokens) the same reads uncached would be ~21 pp, so a read weighs under ~5% of uncached input. | `quota2.log` |
| Does a Codex cached read spend quota? | Yes, less. 10 `gpt-5.6-luna` calls with 95,872 of 96,040 tokens cached: +2 pp; 4 uncached calls of ~96k: +3 pp. A cached call costs ~0.27 of an uncached one (0.1–0.6 at this resolution). | `codex.log` |
| Does GPT-Load have a per-credential usage ceiling? | No. Limits exist per AccessKey (RPM, concurrency, estimated cost) and per group; subscription quota is read, not enforced ("Quota values do not determine rotation order", gpt-load.com/en/docs/groups/subscription). | `pesquisa` report |

Caveats: other Hermes traffic hit account 7 during the Claude run; it can only raise the deltas,
so the read result is an upper bound and the +2 pp for writes may include it. One run per question.
Docs agree in direction: Claude's help center says cached content "counts less against your limits"
(support.claude.com/en/articles/9797557); Anthropic documents cache isolation by organization and
workspace only (docs.anthropic.com prompt caching), nothing for OAuth subscriptions.

## What the code already does

- Return to the primary only after its reset: `restore_primary_runtime`
  (`agent/agent_runtime_helpers.py:942`) stays on the fallback while `_rate_limited_until` is in the
  future, which `_arm_rate_limit_cooldown` (`agent/fallback_cooldown.py:79`) sets from the
  provider's reset (`Retry-After` and body reset fields, `agent/error_classifier.py:1698-1699`).
  GPT-Load sends `Retry-After` when every candidate is cooling down
  (`internal/gateway/handler.go:1897-1907`). The 2026-12-10 note that it retries every turn is
  stale for this path; not yet seen end to end in production.
- Wait instead of switching when the reset is near: `fallback.min_switch_reset_seconds`
  (`agent/fallback_cooldown.py:42`), off by default and unset in our config.
- Compaction before a quota switch: patch 0039 plus the quota plugin.
- Keep bound chats on an account while new chats go elsewhere: the nyra plugin's draining state
  (0.4.0, `gptload/plugin/draining.go`), manual today.

## Consequences of the measurements

1. A switch between Claude accounts inside GPT-Load loses the cache as surely as a switch of
   provider, and Hermes does not see it. This is the most frequent switch.
2. Keeping a Claude cache warm costs almost no quota (reads are free), but only while the account
   still answers. An account at 100% rejects the keep-alive too, so "keep-alive paid from a reserve"
   means: stop giving the account new conversations before it runs out, and let its bound
   conversations use the rest. That is exactly draining.
3. When Hermes leaves the subscription for another provider, the reset is usually hours away and
   the cache TTL is 1 h (the plugin forces 1 h on subscription), so the primary's cache is cold on
   return anyway. Compacting on that switch costs nothing on return.

## Approaches

**A (recommended): the gateway places conversations, Hermes only switches provider.**
- nyra plugin: drain an account automatically when an account window crosses a threshold
  (proposed 90%), and stop draining at its reset. Bound conversations keep their cache on that
  account for the last 10%; new chats, subagents, cron and auxiliary models go to the others.
  The existing "never drain the last serving account" rule stays. This is the reservation and
  the global view the notes asked for, in the one place that sees every client.
- Hermes: keep patch 0039 (compact when leaving the subscription for another provider); set
  `fallback.min_switch_reset_seconds` (proposed 600 s) so a reset that close is waited out, not
  switched; rely on the existing reset gate to return.
- t_57c2f5a8: keep the flag and clear it when `restore_primary_runtime` succeeds.
- Cost: one small feature in the plugin (threshold check in the existing sweep), one config key,
  the t_57c2f5a8 fix. No new Hermes subsystem.

**B: Hermes decides everything (the 2026-12-10 notes).** A global quota view, a reservation and
keep-alives driven by Hermes, plus a durable shared cooldown. It cannot keep a cache across Claude
accounts (not shared) and cannot see GPT-Load's account rotation, so it would still need the
plugin; most of its value (reserve for keep-alives) the plugin gives for free. Large and duplicated.

**C: nothing beyond 0039 and t_57c2f5a8.** Cheapest; every exhausted Claude account keeps costing
one full rewrite per active conversation when GPT-Load moves it.

## Dropped ideas, with the reason

- Durable quota cooldown shared by agents (#131715 idea 1): GPT-Load already holds every
  credential's cooldown and answers 429 with `Retry-After` without calling upstream; each agent's
  extra cost is one local round trip.
- Byte-identical system prompt across the switch (idea 2): the return happens after the reset,
  past the 1 h TTL, so the primary's cache is gone either way; the fallback provider has its own cache.
- Hermes-driven keep-alives paid from a reserve: replaced by draining (consequence 2).

## Open choices for the owner

1. Approach (A recommended).
2. Drain threshold (90% proposed): lower keeps more room for long conversations, higher uses more
   of each account before moving new chats.
3. `fallback.min_switch_reset_seconds` (600 s proposed): longer waits mean a stuck turn; shorter
   means more switches.

## Testing (approach A)

- Plugin: Go unit tests for the threshold drain and the undrain at reset, beside the existing
  draining tests; homologation with a real account crossing the threshold.
- Hermes: t_57c2f5a8's test; one check that a GPT-Load 429 with `Retry-After` arms
  `_rate_limited_until` and the next turn stays on the fallback.

## Not covered

- Sonnet/Haiku quota weights and Codex across several accounts (one Codex account exists).
- The fallback chain lists `cli-proxy-anthropic/claude-opus-5-5`, the primary itself, as its second
  entry (hermes-pessoal `customizations/default/config.json`); out of scope here.
