# Aegis skill selector

## Problem

The agent picks the wrong skill or none. The tree selector removed with `skills_tree.py` never
worked: its own scorecard measured 26% recall, and in production it agreed with the agent's
choice in 30 of 102 comparable turns. Four causes were measured on one instance (177 skills,
124 real request → `skill_view` pairs, 104 of them in Portuguese):

- The system prompt index clips each description at `skills.index_desc_limit`, 60 characters by
  default. 42 of 177 descriptions were cut.
- The tree grouped skills by directory, so its middle level was "general" buckets whose
  descriptions said nothing.
- Requests are in Portuguese and skills in English; short requests ("go ahead", "option A")
  carry no intent.
- The catalog was the default profile's, also inside bot sessions with their own skills.

## Evidence

Retrieval on the 124 pairs, skill found among the first 3 / 10 / 20 (the label is the skill the
agent opened, a habit, not ground truth):

| Query | Index | Top 3 | Top 10 | Top 20 |
|---|---|---|---|---|
| Request as written (500 chars) | BM25, whole skill | 0.202 | 0.371 | 0.532 |
| Literal English translation | BM25, whole skill | 0.331 | 0.452 | 0.540 |
| Intent rewritten as English keywords | BM25, whole skill | **0.379** | **0.597** | **0.669** |
| Request as written | static multilingual embedding, whole skill | 0.218 | 0.371 | 0.427 |
| Request as written | BM25 + embedding (RRF) | 0.242 | 0.460 | 0.548 |
| Request as written | Hermes `tool_search` BM25 (rarest-token gate) | 0.008 | 0.008 | 0.008 |

- The intent rewrite used `claude-haiku-5-5` with thinking disabled and the request wrapped in
  `<text>` as data: 124 calls, 0 failures, p50 1.14 s, p90 1.59 s, mean 373 input and 92 output
  tokens (USD 0.000083 per call at list price). With thinking on, one call spent 774 output
  tokens and answered the request instead of rewriting it.
- The embedding model (potion-multilingual-128M) peaked at 2.4 GB RSS (0.9 GB with a memory map);
  the gateway container has a 2 GiB limit. With the intent rewrite it no longer adds recall.
- A Haiku rerank of the top 20 scored top-1 0.194, top-3 0.290 and answered "none" in 65 of 124;
  the gold skill was among the 20 in 83 of 124. Whether those "none" answers are right needs real
  labels.
- Giving the model the agent's previous reply (last 600 characters) with the request, on 150
  pairs: top 3 from 0.353 to 0.407, top 10 from 0.513 to 0.533; on the 10 requests under 8 words,
  top 3 from 2 to 6. Latency p50 1.16 s, p90 1.96 s, 0 failures.
- Context sent with the request, on the 150 labelled requests (the private instance repo
  `docs/aegis/skill-labels.jsonl`, 65 need a skill, 18 of them under 8 words), Haiku 5.5 at
  temperature 0, BM25 top 3, 10 runs each because the same input gives different keywords across
  runs (0 to 2 of 150 identical between two runs):

  | Context | hit@3 mean | sd | min–max | under 8 words |
  |---|---|---|---|---|
  | head of the previous request + last reply | 43.6/65 | 1.4 | 41–46 | 11.3/18 |
  | whole previous request + last reply | 44.0/65 | 2.4 | 39–48 | 11.1/18 |
  | last two exchanges, whole | 48.7/65 | 2.1 | 45–51 | 13.3/18 |

  The two-exchange context hits 7 more requests at least half the time and loses none.
  Head + tail of the reply (300 + 300) did worse than the whole reply in a single run (42 vs 47).
- Every variant suggests something for all 85 requests labelled `none`. A BM25 score cut or a
  `NONE` answer from the keyword call (the model sees no skills) costs more hits than it saves:
  at most 10% false suggestions the hit rate falls to 5–15%. Static embeddings
  (potion-multilingual-128M, multilingual MiniLM) on the same keywords reach 32/65 and 21/65,
  below BM25, with the same 100% false suggestions.
- Upstream: hermes-agent #84195 measured 67.5% → 85.8% routing with full descriptions (387
  skills); #158291 made the width configurable and kept 60 as default. #71481 shows that hiding
  descriptions breaks discovery and that the agent does not fall back to `skills_list`.

## Decisions

1. Raise `skills.index_desc_limit` to 240 in every profile of the instance. For 177 skills the
   index grows from 9,823 to 14,061 description characters; 10 descriptions are still cut.
2. No embedding model.
3. The query is the request's intent, rewritten as keywords in the skills' language (setting,
   default English) by one cheap model call per turn that also sees the last two exchanges.
   Literal translation and translation + intent are not used. If the call fails or takes over
   4 s, BM25 runs on the request as written.
4. Retrieval is BM25 over name, description and SKILL.md body.
5. The selector lives in aegis as the `skills` feature. No new plugin.

## Design

### Index

- Catalog: `tools.skills_tool.find_all_skills()` in the running profile (public plugin API; it
  includes plugin skills and drops disabled ones). Body: `locate_skill()` + read `SKILL.md`.
- Two names for one skill (`x` and `plugin:x`) are one entry; the plugin-qualified name wins.
- Tokens: lowercase, accents stripped, alphanumeric runs of 2+ characters. The BM25 is the
  plugin's own (k1 1.5, b 0.75), the one measured above. Hermes' `tool_search` BM25 is not reused:
  it is not public API and its rarest-token gate returned nothing for 118 of 124 requests.
- The index is not a copy of the skills: per skill it keeps the sha256 of name + description +
  body and the word counts BM25 needs, in the plugin data dir. Reading every body takes 11.9 s
  for 160 skills in the pod and listing the catalog 38 ms once warm, so a turn lists the catalog
  and re-reads only the skills whose hash or modification time changed.

### Per turn (`pre_llm_call`)

1. Skip empty messages and runtime notices (the existing `_RUNTIME_NOTICE` list).
2. Intent call through `ctx.llm.complete` on an auxiliary task the plugin registers,
   `aegis_skill_intent`. The model is the `skills_model` plugin setting (asked at install, stored
   in `plugins.entries.aegis.settings.skills_model`), passed as the task's default with the
   provider left to the main one, named the way that provider names it; a route pinned in
   `auxiliary.aegis_skill_intent` overrides it. The plugin sends no provider of its own. With no
   model named the plugin does not call any model. Input: the request inside
   `<text>`, and the last two exchanges before it inside `<history>`, oldest first, as `<user>`
   and `<agent>` messages; all of it is data. It is the same text the main call receives, after
   the host's own treatment, so whatever masking the main path gets, this one gets. An exchange is a user request and the agent reply
   that closed it: tool messages, tool-call-only replies and the narration between tool calls are
   left out, and so are runtime notices together with the reply that answered them. Request and
   history together are capped at 12,000 characters: the request keeps its last 12,000, the
   history loses its oldest text first, whole messages at a time; the oldest message kept may lose
   the start of its body, never a tag. System prompt: rewrite the task the agent must do now and
   the help it needs as one line of keywords in the skills' language, use `<history>` only to
   resolve what a short request refers to, never answer; `max_tokens` 120, temperature 0.
3. The skills' language is the `AEGIS_SKILLS_LANGUAGE` setting, default `English`.
4. BM25 with that line; the top 3 above zero score.
5. Budget: 4 s for the intent call. On timeout, model error, an empty line or no model named,
   BM25 runs on the request as written (cut at 500 characters), and the audit event records the
   fallback. The turn never fails because of the selector.
6. Mode `on`: return `{"context": ...}` listing the 3 names, phrased as "may apply; load with
   skill_view if it does". Mode `shadow`: write the audit event only.
7. Audit event `skills`: session, turn, intent line or `fallback`, the 3 names and scores,
   latency, mode. Never the request text.

The feature starts in `shadow`.

### Evaluation

- Data: 150 requests sampled from the instance's sessions (at least 40 short or ambiguous, at
  least 20 in English). Labels: the skill the request needed, or none. The agent drafts each label
  with a one-line reason; the user reviews them; disputed rows are dropped. Labels stay in the
  private instance repository; the public repository gets the evaluation script only.
- Compared on those labels: intent + BM25 top 3, and intent + BM25 top 20 + rerank by the same
  cheap model. The rerank enters only if it beats top 3 by 5 points or more.
- Decision (2026-12-09): intent + BM25 top 3, nothing else. On the 150 labels, 10 runs each,
  mean hit@3 48.7/65 (75%) and a suggestion in 85/85 requests that need none. The alternatives
  measured in the same conditions: BM25 on the request as written 3/65; the cheap model choosing
  among all 177 skills 8.1/65 (top 1) with 33.7/85 false suggestions; `typesafe/jev-1.14`
  choosing among all 177 39.9/65 (top 3); Jev reordering the BM25 top 10 50.6/65, 1.9 points
  short of the rerank rule. No cut tested brings false suggestions near the 10% target without
  losing more hits than it gains. The target below stays unmet on false suggestions.
- Target to leave `shadow`: the needed skill among the 3 shown in at least 80% of requests that
  need one, and some skill shown in at most 10% of requests that need none.

### Also changes

`docs/superpowers/specs/2026-12-07-superpowers-port-design.md` says plugin skills are not listed
in the prompt's skill index. They are (`agent/prompt_builder.py`, `_plugin_skill_prompt_rows`).
Fix that sentence.

## Out of scope

Embeddings; a `skill_search` tool (upstream draft PR #132423); bot recommendation; per-language
skill descriptions.

## Work items

1. Instance: `skills.index_desc_limit: 240` in each profile's config, through the instance
   repository.
2. aegis: index, cache and BM25, with tests (testador).
3. aegis: `skills` feature in `pre_llm_call`, auxiliary task, modes, audit, with tests (testador).
4. Evaluation: script in aegis, labels in the instance repository, user review of labels.
5. Spec fix in the port design.

Items 2, 3 and 5 are one branch on top of `feat/aegis-drop-skills-bots`. Item 4 waits for item 3.
