# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Fixed
- End-of-day operations (daily follows, churn, new agents, interest save) ran twice for each
  simulated day. They now run once, with the agents of that day.
- The last slot of each day (slot 24) had no sampled agents, because the activity settings use the
  hours 0-23: it now takes the activity of hour 0. Results of new runs differ from older ones.
- LLM: reciprocal follow decisions in sequential mode never called the model; single requests to a
  local vLLM failed in the prompt logger; comment and share texts after a search were dropped in
  batch mode; the GPU selection was never logged.
- New agents got only a few attributes of their template (no age, personality, language, interests,
  opinions...); the population file did not keep the recommender types and interests of an added
  agent; agents that had already left could churn again, overwriting when they left. The population
  file is now replaced in one step.
- With Redis enabled, follow suggestions and neighbour opinions were read from Redis, where nothing
  writes them (already followed users were suggested, no neighbours were found), and the feed ignored
  the visibility window. They are now read from SQL; Redis still caches the recommendations.
- A client slower than the stale timeout was marked as finished for good. It now sends heartbeats
  while it computes a slot, and is waited for again when it answers.
- A single follow request and the database health check always failed; an action that raised dropped
  the ones after it.
- Of two opinions written in the same round, the one read back as latest depended on their random
  ids. With SQLite it is now the one written last.
- The recommender systems now treat `LOVE` and `LAUGH` as likes, not only `LIKE`. This changes the feeds of runs in which agents use those reactions.
- HPC frontend: threads and notifications show the reactions of the agents as likes (`LIKE`, `LOVE`, `LAUGH`) or dislikes (`ANGRY`, `SAD`). The stored data is unchanged.
- With the example prompts, image commentaries, news commentaries without batching and vLLM reads without batching no longer fail on a missing placeholder.
- Batch reads recognise `DISLIKE` (saved as `ANGRY`) and the report answers, as single reads do; both became `IGNORE`.
- LLM agents decide follows with the `decide_follow` and `decide_secondary_follow` prompts (the answer was random before). The follow action picks one suggested user and asks YES/NO about them; the probabilities of `generate_follow_decision` and `generate_secondary_follow_decision` apply only when the prompt is missing.
- The batch prompts (posts, comments, reads, decisions after a search) now contain the agent memory, and the batch posts and comments the stress state, as on the sequential path; comments written after a search use the reply memory.
- vLLM service without batching: the decision after a search no longer fails when the prompt uses `{persona}`.
- LLM agents, after a search: a decision to comment or share published the word itself (`COMMENT`, `SHARE`) on the sequential path and a fixed sentence on the batch path. The text is now generated with the comment and share prompts (more LLM calls than before).
- Sequential path: shares were saved as comments.
- Batch path: shares use `generate_share_commentary` instead of the comment prompt; the search decision uses `decide_search_action` and matches whole words; a read answered with `COMMENT` or `SHARE` no longer publishes that word; the cross-post decision and adaptation calls exist (they failed silently).
- With more than one LLM actor the sequential path recorded no emotions (the pool has no `extract_emotions`); one of its actors is now asked.
- The participant pages count likes and dislikes whatever their case, so the reactions of the agents (stored as LIKE) are shown.
- A reaction of an agent raised the reaction count of its post by two; it now raises it by one, like a comment. Comments of human accounts now count too. Counts already stored are not recomputed.
- A reaction of a human account raises the reaction count of the post, as an agent's does, so it weighs in the popularity feeds.
- Follow suggestions (SQL and Redis) and the neighbours of opinion dynamics use only the follows in place: undone ones no longer count.
- SQL `hybrid_linear_ranker` and the SQL fallbacks of the Redis hybrid ranker no longer count follows that were later undone.
- Feeds count the likes of human and federated accounts, stored as `like`, together with the agents' `LIKE`.
- The "similar users" feeds compared a field that does not exist (`age_group`): on SQL they returned nothing, on Redis every account was similar to every other. They now compare age bands computed from `age` (below 18, 18-24, 25-34, 35-44, 45-54, 55-64, 65+).
- On PostgreSQL the SQL feeds by followers, comments and interests failed (`SELECT DISTINCT` / `GROUP BY` errors) and returned nothing. Test: `YSimulator/tests/test_recsys_postgresql.py` (needs `YSIM_TEST_POSTGRES_URL`).
- The topic search and the list of recent posts were ordered by the round id, a random UUID: "recent" posts came from any day of the run. They are now ordered by day and hour.
- The latest opinion of an agent was chosen by the round id, a random UUID, so an older opinion could be read and then updated. It is now the one of the latest day and hour.
- Python older than 3.13 did not report an IPv4-mapped loopback address (`::ffff:127.0.0.1`) as loopback: the server refused to start, saying that the Ray ports were reachable from the network. Test: `YSimulator/tests/test_ray_security.py`.
- The shared Ray cluster no longer belongs to the first experiment server: stopping that experiment killed the actors of all the others ("Owner's node has crashed"). A small keeper process owns the cluster, stays while a server uses it (and 5 minutes after), and discards the named actors left by a stopped experiment. Linux and macOS from source; `YSOCIAL_RAY_KEEPER=0` restores the old behaviour.
- Stress/reward: a variation written before the agent's read of the same round (plugin agents, e.g. the moderator) was added twice; the stored aggregate is now the state at the start of the round. Test: `YSimulator/tests/test_stress_reward_external_writers.py`.
- Memory: `memory_digest_update_cadence_rounds`, `memory_reflection_cadence_rounds`, `memory_reflection_min_events`, `memory_nuance_min_score`, `memory_nuance_callback_probability` and `memory_nuance_cues_max_chars` now reach the memory engine (the `yclient-memory` package is unchanged). Test: `YSimulator/tests/test_memory_unmapped_settings.py`.
- `agents.follow_action_decay` now applies to the initial agents too: the client asks the server for the join round it assigned (before, only agents added during the run decayed).
- `agents.max_length_thread_reading` is applied to replies, which always read 10 messages.
- `simulation.num_slots_per_day` and `agents.attention_window` reach the server: the first client to register sets them (before, always 24 and 336).
- The server actor receives the `logging` section of `server_config.json` (`enable_actor_log`, `enable_request_log`).
- `HybridLinearRanker` on the SQL backend takes its followed-authors candidates with `reading_from_follower_ratio`. Test: `YSimulator/tests/test_ignored_settings.py`.
- `agents.reading_from_follower_ratio` is read by the client and applied to the recommenders that reserve part of a page for followed authors; until now every run used 0.6. The reserved share follows the current state of the graph: an unfollowed account no longer counts as followed. Runs with a value other than 0.6 need to be repeated. Test: `YSimulator/tests/test_followers_ratio.py`.

### Added
- The client log reports the wall-clock duration of every simulated day (`Day N completed in …s`).
- `logs/recsys_usage.csv`: one row per simulated day and content recommender (answers, posts recommended, percentage of the day), rewritten at every slot and never rotated, so the history of a long run is complete. Test: `YSimulator/tests/test_recsys_usage.py`.
- `recsys_usage.csv` counts the recommended posts written by followed accounts (`followed_posts`, `followed_share`), for every content recommender. An answer of `ReverseChronoFollowers` or `ReverseChronoFollowersPopularity` with no followed post is counted under the global ordering that filled it (suffix `-ReverseChrono`, `-ReverseChronoPopularity`). What agents are recommended does not change.
- Fixed-order recommenders: `fixed:<name>` (defined by the experiment's scenario in Scenario Design) is a supported content recommender; the feed shows only the posts listed in `fixed_recsys_order`, in that order. Reader: `y_web/sdk/fixed_recsys.py` of the core. Test: `YSimulator/tests/test_fixed_recsys_modes.py`.

### Changed
- SQL `hybrid_linear_ranker`: the data for its features is read once per call instead of once per candidate (from over 1,000 queries to about 13 per call, roughly 20 times faster on a synthetic database). Same scores; on PostgreSQL the sample of similar users is now drawn once per call.
- Long runs: the reaction count of a post and the last active day of an agent are written with one statement.
- Long runs: after a post or a comment the interests of the agent are recomputed when they are next read, all changed agents with one query, instead of once per topic of each action. Same topics and counts.
- Long runs: the client finds agent profiles by id through an index instead of scanning the population for every action.
- Long runs: the client keeps topic names, post texts and post topics instead of asking the server again, and asks for unreplied mentions only the agents that have some.
- Long runs: random follow suggestions read only the ids of the candidates instead of loading every user.
- Long runs: the daily recomputation of the interests reads the rows of the attention window once for all agents (SQL), instead of the whole history of each agent and one query per topic name. Same interests and counts.
- Long runs: the random SQL feed (and the fallback of the other feeds) reads the visible rounds first.
- Long runs: the SQL feeds on common interests read the visible rounds first and group the rows of `user_interest` by topic instead of multiplying posts and reactions by the whole history. Same posts in the same order.
- Long runs: the reverse-chronological SQL feeds (plain, popularity, followers, comments) read the visible rounds first, and comments are indexed by their parent (`idx_post_comment_to`, also added to existing databases). Their time no longer grows with the simulated days; the posts returned are the same.
- Long runs: the SQL topic search no longer sorts every post of a frequent topic: it walks the rounds and stops at the first matches. Same posts in the same order as before. Test: `YSimulator/tests/test_query_plans.py`.
- Long runs: index on `agent_opinion (agent_id, topic_id, tid, id)`, also added at start-up to existing databases. Reading the latest opinion no longer scans the whole history. Test: `YSimulator/tests/test_query_plans.py`.
- `ysocial_platform/` serves the HPC runtime only (`simulator_types = (HPC,)`): the Flask pair YServer/YClient has its own platform in its repository, so the provider declares no Standard runtime. The pages of the platform stay here and work on their own.

### Added
- Scenario Design: the platform declares its own driver (`ysocial_platform/scenario_design.py`, provider attribute `scenario_design_driver`) for microblogging on the HPC runtime. It builds on the plugin's driver kit (SCENARIO_API 1.2, needs ScenarioDesign from the `sd-agnostic` line); without the plugin it answers `None` and nothing changes. Test: `tests/test_scenario_design_driver.py`.
- Documentation website (English and Italian, Jekyll) in `docs/` with interactive explainers (barrier, actions, recommenders, follow decay, opinions, churn), a parameter browser and a database-schema browser generated by `scripts/make_parameters_data.py` and `scripts/make_schema_data.py`; published by `.github/workflows/pages.yml`. The MkDocs pages are excluded from the Jekyll build and `.github/workflows/docs.yml` is now manual (`workflow_dispatch`) so the two do not overwrite each other on GitHub Pages
- `ysocial_platform/` integrates microblogging with YSocial as a platform (provider, feed/hashtag/interest/emotion/friends/thread/profile pages, publishing action, templates and static files moved from YSocial; `meta/registry.json`)

### Fixed
- LLM endpoints that need an API key (OpenAI, DeepSeek, authenticated Ollama): the standard `LLMService` kept only the native Ollama protocol over plain `http` and ignored `llm_api_key`. `llm_utils/chat_model.py` now keeps the scheme and path of `address`, sends the key as a bearer token and speaks the OpenAI-compatible protocol (`langchain-openai`) to hosted providers (`llm.api_format`: `auto`, `openai`, `ollama`); the batch probes send the key too and skip Ollama's API on OpenAI-style endpoints.

### Added
- Federation topic migration (opt-in, `federation.create_topics`, default on in the runtime): topics carried by a cross-post are matched ignoring case with the platform's interests, missing ones are created (`federation_topic` records name, tick and source platform) and attached to the post; idempotent per message.
- Cross-post as an agent action (opt-in, `federation.crosspost_mode: agent_action`): the client draws once per platform where the agent is also active (`get_federation_destinations`) with `crosspost_propensity` and sets `crosspost_to` ([{member, text}]) on the POST action, with the model's version of the text (prompts `crosspost_adapt_<platform>`, EN and IT; `LLMService.adapt_crosspost`) or the rule text; the server adapter sends one `crosspost.v1` per chosen destination instead of `content.v1`. Default mode unchanged.
- Federation local churn (F4.5, opt-in): `churned_agents(day)` gives the accounts whose `left_on` round is in the days up to the given one and that the federation still sees as active, so the coordinator records them as left with reason churn.
- Federation exposures (F4.4b, opt-in `federation.exposures`): with `federation.exposures` the adapter also hands `exposure.v1` to the bus: recommended posts that are materialised cross-posts are views (approximate), reactions, comments and shares are interactions (exact); tie from the follow table; table `federation_exposure_log`, fixed per tick.
- Federation attention (opt-in): `apply_attention` stores the multiplier of the day per account (table `federation_attention`); `get_federation_attention` serves it and the client scales the actions of each agent in the slot; with the federation off or multiplier 1 nothing changes.
- Federation affective report (opt-in): `affective_report(day)` of the adapter gives the native stress/reward of the active accounts at the end of the day, read from the runtime's own tables without writing.
- Federation bus and membership (opt-in): tables `federation_membership`, `federation_ref`, `federation_export`, `federation_state` (own metadata, created only with the federation on); `export_outbox` (posts the agents marked with the `crosspost` attribute of the POST action, or every root post of the round with `federation.export_policy = "all"`), `ingest_inbox` (cross-posts become posts of the author with the topics already known, once per message), `apply_membership`; accounts that are not active are left out of `get_recommended_posts`, `get_follow_suggestions` and `search_posts_by_topic`, and `get_federation_inactive_agents` tells the clients, whose scheduler does not let them act (`YClient/federation.py`; `federation.crosspost_propensity` makes an agent mark a post for cross-post). `federation.accounts` maps global agent ids to local ids (default: the same).
- `simulation.barrier_poll_seconds` (client config, default 1.0): sleep between polls while the server answers WAIT; the default keeps standalone behaviour, federated runs can lower it.
- Federation (opt-in): `YSimulator/YServer/federation/` (adapter, gate wrapper) and a clock gate in `_check_barrier_and_advance`, retried from `get_instruction` while the coordinator holds the round back; enabled by the `federation` section of the server configuration, otherwise standalone behaviour is unchanged.

## [2.1.0] - 2026-10-20

### Added
- Topic sampling weighted by frequency in the moving window (only topics with count > 0); exactly one topic per generated post.
- Hashtags in canonical form: no leading `#`, apostrophes and accents kept, case-insensitive identity.
- Prompts i18n: prompts moved out of the code into `prompts_internal.json`, read through `prompt_store` with language support.
- Prompts i18n: protocol tokens and tolerant parsers (no `eval`); Italian internal prompt pack.
- Prompts i18n: localized follow action and reciprocal-follow verb; persona fragments moved into the packs.
- Prompts i18n: `run_client` activates the prompt language (Ray workers too) and persona values are localized.
- Memory M5: the memory engine renders its texts in the simulation prompt language.
- Memory M2: the log shows which `yclient_memory` is loaded (path, version, language); errors name the Agent Memory plugin and warn when the package ignores the language.
- `NEWS` defined in `protocol_tokens` as a legacy alias of `SHARE_LINK`.

### Changed
- Dependencies aligned with YWeb (SQLAlchemy >= 2.0, langchain >= 0.3).
- Shorter, purpose-oriented plugin description in `meta/info.json`.
- License: GPL-3.0-only (`LICENSE` added, `meta/info.json`, README).
- README restructured on the common layout; citation updated to the published YSocial reference (Big Data & Society, 2026).
- Code style: imports sorted with isort, schema migration code formatted with black 24.

### Fixed
- The microblogging post prompt no longer mentions the simulation day and slot.
- Tests independent of `gpu_utils` and of the optional Perspective and VADER packages; tests use the real Ray instead of a `MagicMock`; stale tests aligned with the hardened vLLM/batch code paths.
- flake8 failures: misplaced vLLM init tail, misplaced test body, unused globals.

[Unreleased]: https://github.com/YSocialTwin/YSimulator/compare/v2.1.0...HEAD
[2.1.0]: https://github.com/YSocialTwin/YSimulator/releases/tag/v2.1.0
