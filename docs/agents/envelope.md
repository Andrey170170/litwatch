# Envelope

The conditions litwatch is built for, so a review can tell real use from what is merely possible. A finding that
needs a condition outside it is deferred, grouped by the edge it needs; changing it is the owner's decision. Settled
with the owner while shaping A3 (2026-12-04), from A2's D4 ([`../plans/a2-work-gate.md`](../plans/a2-work-gate.md)).

- **Users:** one, the owner, from their own browsers and devices; research agents through the MCP server with a
  token of their own; the PI reads only the Notion export.
- **Deployment:** one host, the owner's server, under Docker Compose: one `litwatch serve` process, its Postgres,
  and the deep service; the archive runs beside them until A6 folds it in. CLI commands run beside `serve` and
  submit their work to it. Exactly one `serve` serves work.
- **Load:** one nightly, about 400 to 2,500 new or updated papers (pipeline.md, "Volumes and cost"), a few owner jobs
  a day, a handful of concurrent page loads. The collection grows by that much each weekday; the archive holds almost
  all of arXiv (about 3.2M catalog records).
- **Failures it survives:** `serve` crashing or restarting at any point (an item's lease lapses and it is tried
  again), a lost database connection, a provider's or arXiv's outage or rate limit, and the rollback switch to the
  previous image, which stops `serve` first. An extra run, a wait or an error is acceptable in any of them; lost or
  corrupted data is not.
- **Security posture:** reached only from the owner's private network or an SSH tunnel, behind bearer tokens (the
  API's, the read-only one deep uses, the MCP server's). Single trust domain: no per-user authorisation.
- **Beyond, for now:**
  - **More than one writer:** a second `serve`, CLI commands racing each other or the nightly's start, and a commit
    whose acknowledgement is lost. Not before A7; closing it starts from the backlog's "Work with more than one
    writer". New work must not add to that list: admission, priorities, holds and needs are decided in Postgres, never
    in one process's memory.
  - **Public exposure** and more than one user.
