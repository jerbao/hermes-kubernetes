# Quota-aware cache routing: notes for a later design

Status: notes, not an approved design. Recorded on 2026-12-10 so the GPT-Load cutover could ship
first. A spec and the owner's approval come before any code.

## Problem

When a subscription account runs out of quota, Hermes falls back to another provider. Today three
mechanisms act on that moment without knowing about each other:

- patch 0039 (`on_fallback_activated`) lets the quota plugin ask for one compaction before the first
  fallback request;
- `restore_primary_runtime` (`agent/agent_runtime_helpers.py:945`) returns to the primary at the
  start of every turn, even while its quota is still exhausted, so each turn pays one failed request
  and loses the fallback's cache;
- the prompt-cache warmer (`agent/prompt_cache_lifecycle/`) keeps a prefix alive with up to
  `WARM_BUDGET = 3` idle keep-alives per user message (`warmer.py:42`), priced against the rewrite
  they prevent (`economics.py:40-69`), but it knows nothing about quota or reset times.

Compacting on the switch and keeping the primary's cache alive exclude each other: compaction
changes the prompt, so the primary's cached prefix stops matching. One decision has to take every
input together.

## Ideas adopted from upstream PR NousResearch/hermes-agent#131715

1. A quota cooldown shared by every agent that uses the same backend: after a proven quota error,
   no agent retries that backend until its reset time. Ordinary 429s do not count. The upstream PR
   keeps this per process and loses it on restart; we need it durable and fed by the gateway's
   reset times.
2. The system prompt stays byte-identical across a provider switch, so the fallback's cache works
   from its first request and the primary's cache still matches when Hermes returns.

Return to the primary only after its reset time, not at every turn.

## Scenarios to analyse (switch vs keep-alive vs compaction)

| Situation | Candidate action |
|---|---|
| Reset comes before the primary's cache TTL ends | Wait; no keep-alive, no switch. |
| Reset comes soon but after the TTL | Work on the fallback without compacting; keep the primary's cache alive with keep-alives paid from a reserved slice of its quota; on return the primary only writes the new tail. |
| Reset is far away, or keep-alives cost more than one rewrite | Fall back with compaction (patch 0039) and return cold. |

Inputs: reset time per account, remaining quota, cache TTL in use (5m/1h), cached prefix size,
prices (read, write, input) and the warmer's economics.

## Requirements for the keep-alive option

- A global view of who is using each account's quota (main chats, subagents, auxiliary models,
  cron, other profiles).
- A reservation that guarantees a new conversation or an auxiliary model cannot spend the slice
  kept for keep-alives. This needs the gateway (GPT-Load plugin `nyra`) to stop routing ordinary
  traffic to the account before it is exhausted.

## Open questions to measure

- Does a cache read count against the Claude and Codex subscription quotas, and how much?
- Is the cache shared between two accounts of the same organization? Official docs only state
  isolation between organizations (Anthropic, OpenAI) and projects (Gemini); nothing covers OAuth
  subscriptions. Measure `cache_read_input_tokens` / `cached_tokens` on the same request sent
  through two real accounts in a row. If accounts do not share cache, the gateway's own account
  rotation inside a family also needs to tell Hermes, so it can compact or warm.
- Does GPT-Load have a native per-credential usage ceiling that could hold the reservation?
- Fix found in review (patch 0039): `restore_primary_runtime` does not clear
  `_compact_on_next_preflight`; a turn that ends between the switch and the next preflight compacts
  at the start of the next turn even if the primary was restored.

## Related upstream work

- NousResearch/hermes-agent#131715 (open): quota-aware cross-provider fallback cooldowns.
- NousResearch/hermes-agent#148505 (open): Codex quota preflight on native accounts; not our path,
  since our accounts live in GPT-Load.
- After the plugin is proven in production, patch 0039 may go upstream as a PR; it should cite both
  PRs above, because all three touch `agent/chat_completion_helpers.py`.
