# Modules, data and configuration

One Python service, one Postgres database, one web app served by that service, beside the archive and the optional
`deep` service. The dependency rule is the first v1's: `core` ← `store` ← pipeline packages ← `jobs` ← `api` and
`cli`; `llm` and `events` know nothing about the pipeline; integrations use only `events`, `store` and `core`; nothing
imports `api`.

## Modules

| Package | First v1 | Now |
| --- | --- | --- |
| `core` | domain types, pure rules | adds `Class`, `Membership` (class, probability, source), `Analysis`, `Fit`, `Weight`, `Facets`, `Brief`, `FullTextPass`, `Digest`, `Pick`; pure rules `grade(fit, weight)`, `rarity(...)`, `grading_topics(paper_classes, tree, followed)` |
| `intake` | arXiv → papers | unchanged; registers papers with the archive through `archive` |
| `archive` | (an integration) | **new package**: the archive client (register, request at a priority, read text, read PDF, search) |
| `llm` | gateway, chat | adds the decision request shape ([models.md](models.md)) |
| `screening` | triage, keyword audit | **becomes `classification`**: the decision request built from the taxonomy, thresholds, uncertain band, keyword check; pure `classify(papers, tree)` and a separate `record` |
| `analysis` | — | **new**: Gist, Weight, facets |
| `watch` | Watch grading | **becomes `grading`**: Fit per followed topic at its assurance level, reconciliation, escalation |
| `fulltext` | — | **new**: the queue, Briefs, Weight re-check, handing Deep card requests to the `deep` integration |
| `review` | reviews, takes, issues | **becomes `digests`**: daily and weekly digests per depth, their Gists, picks |
| `publications` | DBLP, BibTeX | unchanged |
| `feedback` | labels, reactions, misses, evaluation | reasons per stage, class labels, owner-first misses, recall per stage |
| `events`, `integrations`, `jobs`, `api`, `cli` | | as before; `archive` leaves `integrations` |

As in the first v1, every pipeline step is a pure function that writes nothing plus a separate `record`, so
evaluation calls the same functions and writes only to evaluation tables.

## Data

**New tables:**

- `classes` (id, parent, name, description, threshold, position, version) and `class_versions` (class, revision, hash,
  content, saved at): the taxonomy. Topics and classes are edited in Settings, or by a YAML import (from Settings
  or `litwatch taxonomy import`).
- `topics` is reshaped: (class, depth focus|area|field, subject, rubric, interests, keywords, monogram, colour,
  position, status, version). A topic points at one class; the class's description is what the classifier reads, the
  topic's subject and rubric are what the graders read. Unfollowing a class deletes its topic row; its versions stay in
  `topic_versions`, and following it again continues from the last one. A class taken out of the tree is retired, its
  row kept; putting the same slug back brings it back, with its memberships.
- `classifications` (paper, paper revision, taxonomy revision, primary class, the decision response with every class's
  probability, model, at, and the rules its memberships were derived under; the taxonomy revision is the hash of every
  class's version in tree order, which is what the request is built from; the rules, the hash of the Focus topics,
  their keywords and the thresholds, which a class re-run derives memberships again under, no call, when they moved) and `memberships` (paper, class, paper revision, class version, source classifier |
  uncertain | keyword | owner | miss, member yes | no, probability): direct memberships only, a "no" being the
  owner's class label removing the paper from a class; inherited ones come from the tree, and
  the classifier's raw outcome stays in `classifications` whatever the owner says. Memberships are the
  current projection, replaced by each classification; their history is `classifications`, whose probabilities replay
  any threshold.
- `analyses` (paper, paper revision, gist, weight, weight reason, facets, model, at).
- `weights` (paper, paper revision, weight, source abstract | full_text, pass, reason, at): the current Weight is the
  one from the full-text pass queued last for the current revision, the same pass as the current Brief and Gist, else
  from the abstract.
- `verdicts` (paper, topic, topic version, paper revision, fit, reason, opinions per grader, split, escalated,
  one lab, at),
  one row per grading as before; the topic version is the topic's version hash, and opinions are keyed by role
  (`judge`, `check`, `area_check` with its probability, `field_grade`), each naming the model that answered. One lab
  marks a Focus grade one side refused throughout (pipeline.md, section 4). The grade is derived, not stored here.
- `effective_grades` (paper, topic, fit, grade, rarity on the topic's page), a row for every followed topic with a
  verdict or the owner's word, and `rarities` (paper, mixed-list level, best topic, null when no topic graded the
  paper and its Weight's floor alone sets the level, and the current Weight the level was set with): kept current so every surface reads one answer and lists sort
  by it.
- `step_failures` (paper, step classification | analysis | grading, topic for a grading, paper revision, failed
  runs, refused throughout (for a Focus grading, which side), stopped by that refusal, last error, acknowledged at): a
  step's failed runs on the paper's current text; three unusable answers in a row, or every model of the role refusing,
  leave it for the owner (pipeline.md, section 9), except a Focus side refused while the other is still to answer
  (pipeline.md, section 4); stopped by that refusal says which of the two stopped it, as a Focus side can refuse
  throughout while the other fails three runs. The failed runs also say how far down the role's fallbacks the next run
  starts (models.md, roles). Acknowledged at is
  set by the owner's Acknowledge and cleared when the step fails again after recovering.
- `grading_passes` (paper, paper revision, at): the revision's first grading pass is done; after it only failed
  gradings and reported misses are graded (pipeline.md, section 4).
- `gists` (paper, paper revision, arXiv version or unknown, pass, text, source abstract | full_text, model, at): the
  current Gist is the one from the full-text pass queued last for the current revision, else from the abstract. `analyses.gist` is the abstract one.
- `briefs` (paper, paper revision, arXiv version or unknown, pass, text, overstatement line, text source latex | pdf,
  text hash, model, at): the current Brief is the one from the pass queued last for the current revision, the same pass
  as the current Gist.
- `fulltext_passes` (paper, paper revision, kind brief | weight | deep, reason, state awaiting_text | ready | running |
  done | failed, priority, queued at, tried at, text arrived at, arXiv version read, text source latex | pdf, text
  hash, paper's update read for, lease until, failed runs, unusable runs (how far down `brief`'s list the next try
  starts: a run that found no text counts a failed run, not one of these), retry text, use the PDF (the owner's, for LaTeX that reads
  badly), last error, refused throughout, acknowledged at, as for `step_failures`, job): one Brief or Weight re-check open per paper revision, and one
  Deep pass open per paper (reason request | focus | pick; its revision is the one it read); a worker takes the least recently
  tried first. A text pass a topic re-run queued names that job, which alone works it until it ends. `weights` and `gists` name the pass a full-text row came from.
- `jobs` (kind process | rerun, scope (a Process job's: its paper; a re-run's: its topic, the topic's version it
  grades under and revision, its scopes, date range and papers; topic, version, scopes and date range are the re-run's
  identity, by which one asked for again is found), state offered | stopped | tonight | queued | running | failed |
  done | discarded, papers, done (how many of them its chunks worked), counts, error (a stopped one's: where its
  ceiling stopped it), ceiling and estimate in USD (a re-run's), wake at (not claimed before), ladder (a re-run's: per
  paper, how far down its graders' lists the next try on the same text starts, written with each chunk and kept
  across Try again), created at, queued at, changed at, backend pid and start (the session running it, as a run's)):
  the owner's queue outside the nightly run
  ([`docs/plans/jobs.md`](../../plans/jobs.md)); one Process job not done per paper. `runs.job_id` names the job a run
  of kind `job` worked; each time the worker runs a job, from claim to stop, is one run.
- What a digest still has to cover is not stored: a paper is due for a topic while it is eligible there, was announced
  within three weeks of the digest's day, and is in no published digest of the topic that clears it (a daily one for
  Focus and Area, a weekly one for Field), found from the database when a digest is written
  ([digests.md](digests.md)). `papers.announced` is the date of the arXiv listing that first showed the paper. A day
  read from the first version's submission time in the version history is never replaced by one guessed from other
  metadata (a `<created>` date, when the version list failed to load); the version history may correct a guessed day
  either way. `papers.announced_known` says which it is: such a record also clears the stored history. An updated paper (digests.md, updated papers) is not stored as due either: it is found from
  `papers.announced` (first announced more than three weeks before its version's day), its newest version's day read
  from `papers.version_history`, and the `digest_papers` rows of the topic's published digests by role and period.
- `digests` (topic, period day | week, day (a week's Monday), state written | nothing_new | failed, gist, text, counts,
  best rarity, error, model (for a failed one, the writer model its attempt started from: the next attempt starts one
  further down, models.md, roles), acknowledged at (a failed one's), run, written at; published means written or nothing_new) and `digest_papers` (digest, paper,
  role pick | listed | mentioned | updated, position, why, and frozen at writing: paper revision, title, gist, fit,
  grade, rarity (a mixed list's), the topic whose grade it showed, and for an updated row the arXiv version it came back
  with).
- `text_ratings` (target gist | brief | digest, id, accurate | off, at), replacing `take_ratings`; a Gist rating
  names the `gists` row it rated.
- `eval_labels` (evaluation run, paper, topic, cohort, positive): the labels a replay is measured against, frozen when
  it starts, so its numbers read the same however the label files or the misses change ([feedback.md](feedback.md),
  evaluation).
- `deep_figures` (paper, name, mime, data): a Deep read's figures, the paper's own, each under the name the read
  cites, replaced with every read written and gone with the paper's card ([deep-read.md](../deep-read.md)).

**Removed:** `triage`, `candidates`, `takes`, `take_ratings`, `issues`, `issue_entries`, `reviews`,
`review_picks`, `set_asides` (a digest reads the set-aside mark live from the effective grade), `deep_waiting` (a Deep pass
awaits its text); the first v1's
`memberships` (paper in a field) is replaced by the new one. `regression` and `eval_samples` went later (A0), never
written: the labelled sets are files in `evals/labels/`.

**Kept as they are:** `papers`, `intake_checkpoints`, `intake_snapshots`, `runs`, `inference_calls` (plus the batch a call went in, with [A4 capture and retention](../architecture/a4-telemetry.md)), `labels` (plus
class labels; the value is a Fit or unsure, and the grade column is gone: the grade follows from the Fit; `set_by` says
whether the owner or a miss report wrote the value last, while `origin` keeps how the paper was first chosen), `reactions` (reason values changed: wrong_topic, overrated, not_interesting, already_knew, underrated, great_find), `appraisals`, `calibration_sessions`,
`topic_visits`, `misses` (plus the per-stage record), `calibration_items` (plus the pipeline's frozen Fit and grade at
the draw), `publications`, `library`, `outbox`, `integration_cursors`,
`zotero_items`, `webdav_files`, `deep_cards` (plus what it was written from: paper revision, arXiv version, text
source, pass, and when the owner acknowledged its process notes, cleared when the card is written again; the job columns and the trace are gone; its `card` holds a Deep read, tagged `format: "read"`, or a Deep card from before, with no tag), `deep_attempts` (plus pass, job, ended at, error, whose failure it was,
paper or service, when the service last failed it (the Deep queue's pause and the `deep` component read it), and the job's usage: tokens, turns, list cost, null when unknown, its trace, kept, null when its job never ran, was lost or never ended, and its reviews, a Deep read's review rounds with private detail removed, null when no review ran), `eval_runs` (every run record a
resumed replay ran under, whose costs are its cost, in place of the first alone), `eval_results` (columns for classification instead of triage and the grade:
whether the classifier alone and the uncertain band made the paper a member, the highest probability in the topic's
subtree, and the graded Fit; the keyword hit, both opinions, split and the two errors as before),
`schema_migrations`.

The restart ([milestones.md](milestones.md), N6) starts from an empty database (decision 48): the migrations run on
a fresh schema, and the most recent week is read from the archive (two weeks until the owner's call of 2026-10-16;
the week before comes with the backfill). Nothing is carried from 0.14 or the first
v1; the first v1's database was dumped before its deployment stopped (2026-10-14).

The owner's earlier labels are kept as the evaluation set, as files in `evals/labels/` (decision 55), mapped onto the
new terms. Each mapped row keeps its first-v1 value in a `legacy` column, so nothing is lost if a mapping turns out
wrong:

| Before | Becomes |
| --- | --- |
| first-v1 label relevant (with or without a grade) on a Watch topic | Fit central on the Focus topic for the same class; the old grade only in `legacy` |
| label adjacent / not relevant / unsure | Fit adjacent / none / unsure |
| provisional label | provisional, in its own cohort ([feedback.md](feedback.md), evaluation) |
| a label origin (gold, reader, sample, miss) | kept as it is |
| a 0.14 selection tier | a silver membership of the matching class: tier 1–2 member, tier 4 not, tier 3 left out |

The first v1 had no reactions, misses or take ratings to map.

## Configuration

`litwatch.toml` stays the source of truth and read-only in the web app (first v1, decision 11). Changed sections:

```toml
debug = false              # true, or LITWATCH_DEBUG=1: enable extra captures service-wide (models.md)

[models.classify]          # decision model, chosen in N1
provider = "openrouter"
model = "typesafe/jev-1.13"
decisions = true           # OpenRouter's Decisions endpoint

[models.analyse]
provider = "anthropic"      # anthropic, openrouter or openai (OpenAI's own API)
model = "claude-haiku-5-5"

[models.judge]
provider = "anthropic"
model = "claude-opus-5-5"

[models.check]
provider = "openrouter"
model = "meta/muse-spark-1.3-contributor"

[models.area_check]
provider = "openrouter"
model = "typesafe/jev-1.13"
decisions = true

[models.field_grade]
provider = "anthropic"
model = "claude-haiku-5-5"

[models.brief]
provider = "anthropic"
model = "claude-sonnet-5-5"
effort = "high"
fallbacks = [              # asked in order on refusals and unusable answers (models.md, roles). A
                           # role written here replaces its default, list included, so the other
                           # roles above, as written, have none; leave a role out to keep its
                           # default list (the failure-handling replay's; field_grade's is empty)
  { provider = "openrouter", model = "openai/gpt-6.1-sol", effort = "high" },
]

[models.writer]
provider = "anthropic"
model = "claude-opus-5-5"

[classification]           # chosen in N1
default_threshold = 0.8    # a class without its own threshold
focus_threshold = 0.5      # a class at or under a Focus topic
uncertain_floor = 0.1

[integrations.archive]     # registers papers and wanted PDFs; its URL and token come from
                           # LITWATCH_ARCHIVE_URL and LITWATCH_ARCHIVE_TOKEN(_FILE)
harvest = false            # true: intake's catalog pass registers all of arXiv's metadata

[grading]
area_check_min_confidence = 0.7

[digests]
wait_minutes = 120

[budget]
anthropic_monthly = 100
openrouter_monthly = 25

[schedule]
nightly = "0 2 * * *"
deadline = "07:30"         # the nightly's batches end here (models.md, batches)
timezone = "America/Denver" # the owner's; none is the server's own zone

[mcp]                      # the MCP server (mcp.md), served while LITWATCH_MCP_TOKEN is set
allowed_hosts = ["litwatch.andrei-homelab.com", "127.0.0.1:*", "localhost:*"]  # the Host headers
                           # it answers, others 421; the default is localhost's alone
```

The models are proposals until N1 and N2 measure them. The taxonomy and topics live in the database, edited in
Settings, with YAML import and export; [taxonomy.md](taxonomy.md) is the seed.

The archive is required: texts, PDFs and search come from it. Its storage policy (the PDFs it keeps, "wanted" or
"all") is the archive's own setting, `paper-archive pdfs`, not litwatch's.

Secrets and the service's process settings come from the environment, each secret also as `NAME_FILE` naming a file
that holds it: `LITWATCH_DATABASE_URL` (or `LITWATCH_DB_HOST` and its siblings), `LITWATCH_API_TOKEN`,
`LITWATCH_READ_TOKEN`, `LITWATCH_MCP_TOKEN` (the MCP server's, which alone opens `/mcp`; unset, it is not served),
the provider keys, the archive's token; the archive's URL is `LITWATCH_ARCHIVE_URL`.
`LITWATCH_LOG_FORMAT=json` writes one JSON object per line (`ts`, `level`, `msg`, `component`); the image sets it.
`LITWATCH_METRICS_PORT` (or `litwatch serve --metrics-port`) serves, without a token, `/metrics` in Prometheus' text
format (the `homelab_job_*` family for the nightly and publications jobs, read from the run records, and litwatch's
own gauges) and `/status` as a `homelab.status/v1` document (the nightly, the pipeline, digests, each integration,
each model provider, the archive, deep, the budget, the MCP server), for a monitoring system on an internal network.
The [A4](../architecture/a4-telemetry.md#health-and-history) components `work`, `nightly-work` and `database`
report operational degradation before the night ends. Keep raw captures off this port.

- `litwatch_work_incidents` counts open items by reason. Warn on the third consecutive operational
  failure, 30 minutes of unsuccessful archive checks, five minutes waiting while eligible or 15 minutes
  running without evidence of progress or a justified wait. Scheduled waits, holds and normal polls
  stay quiet. A heartbeat alone cannot clear an incident. The nightly parent and steps have their
  own `nightly-work` status, separate from other work.
- `litwatch_database_waiters` and `litwatch_database_stage_oldest_seconds` separate bounded admission,
  share and checkout. `litwatch_database_oldest_wait_seconds` tracks continuous wait across stages.
  A five-second wait degrades the component. A separate slow unit warning starts after checkout.
  If `litwatch_monitor_database_available` is zero, only local metrics and the database component
  are available. `litwatch_telemetry_queued` and `litwatch_telemetry_dropped_total` cover this process.
- `work stats` groups by operation and outcome. The disjoint latency buckets have exclusive upper
  bounds in milliseconds of 1, 5, 10, 50, 100, 250, 500, 1000, 5000, 15000, 60000, 300000 and
  900000. The overflow key is −1. Work series count finished claims by end hour. Duration covers
  the claim lifetime, including the interval until an interruption was detected. Queue time includes
  planned waits. Use `queued_count` for claims with known queue time and `eligible_ms` for delay
  after the last observed constraint cleared. Queue series sample the number due in each lane.
  API series use method and route template. Event detail keeps errors, requests taking at least one
  second, database units taking at least five seconds and lock waits of at least 100 ms.

The status document says when litwatch cannot do its job; a paper's own failure is the app's (pipeline.md, section 9).
A nightly's run stays alive while its parent work item is open, including between turns and across restarts.
Use the recorded outcome to determine failure. An interrupted attempt can recover. Unless stated otherwise,
the checks below that depend on a night read the latest finished nightly.

- `pipeline` is degraded when, at one step, more distinct papers stopped during that run than max(5, 2 % of the
  papers it classified). The steps are classification, analysis, grading (a paper counts once however many topics) and
  the full-text passes (Brief and Weight re-check); a paper stopped when it became terminal there (three failed runs,
  or refused by every model) between the run's start and its end, the digest wait included. Deep passes are not
  counted: their service failures have `deep`. A single stopped paper never turns `pipeline`.
- `provider-<name>`, one per model provider a configured role uses (its fallbacks included), is degraded while its key
  is not in the environment (`ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, or their `_FILE`); from an
  `account` error (models.md, the gateway) until the provider's next reply; and when, in that run, the provider had
  failed calls (provider errors, timeouts) and not one reply. A reply is any answer the provider sent, a refusal or an invalid answer
  included; an answer reused from the journal is not one. Evaluation runs write their own tables only, so an account
  error or a reply only an evaluation saw does not reach it.
- `deep` is degraded while the service's health check reports a sign-in other than ok or does not answer, and from
  any service failure litwatch sees (a job the service tagged `service`, an error submitting or following a job) until
  the next card is made, whenever either happened.
- `digests` is degraded by a failed digest, whatever the reason.
- `mcp`, while the MCP server is served, is degraded when calls in the last hour failed with a server error and none has
  been answered since the last of them; a paper not found, one the archive cannot get, or one still being fetched is an
  answer. A partial answer (a search whose provider did not answer, which it names) neither fails nor clears it, and
  arguments the server refuses (a date outside 1991–2100 or a range ending before it starts, an offset past 10,000, text
  holding U+0000; for reading, a section or offset outside the paper's outline or text, a section or page number past
  100,000, an offset past 100,000,000, a length past 40,000, a caption not named as "Figure 3" or "Table 2") are not
  calls; a page past the PDF's last, or a caption no page names, is an answer (`not_found`). Its calls are counted in
  the process (`litwatch_mcp_calls_total{tool,outcome}`, outcome `ok`, `not_found`, `fetching`, `partial` or `error`;
  `litwatch_mcp_call_seconds{tool}`) and each is logged as one line: the tool, how it ended and how long it took, never
  its arguments.
