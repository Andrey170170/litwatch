"""The queries behind the reading side: the status line, the paper lists (the whole collection
and a topic's page), the topic cards and a paper's page. Read-only; every grade here is the
effective one.

A list is two queries over one filter, then the page's rows: how many papers each level (rarity,
and grade on a topic page) holds, for the shelves and the rarity bar, and the page of ids in the
list's order. A topic's papers are its subtree's (pipeline.md, section 4, what a parent topic
shows): those a standing membership puts in a class under it (the uncertain band and the
keyword check are for grading only), and those graded or given the owner's word on it or on a
followed topic under it."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from litwatch.core import FAILED_RUNS, Depth, Rarity, ReactionValue, Taxonomy, Weight
from litwatch.core.grading import NO_WEIGHT, WEIGHT_FLOORS
from litwatch.gates.database import ReadUnit
from litwatch.store import failures, fulltext, runs
from litwatch.store.analyses import CURRENT_GIST, CURRENT_GIST_SOURCE, CURRENT_WEIGHT
from litwatch.store.verdicts import ASKS_WORD

# A stored JSON null in `authors` reads as no authors.
AUTHORS = "CASE WHEN jsonb_typeof(p.authors) = 'array' THEN p.authors ELSE '[]' END"
# Each rarity's place, low to high, for sorting and picking the highest.
LEVELS = "ARRAY[" + ", ".join(f"'{r.value}'" for r in Rarity) + "]::text[]"


def _rank(column: str) -> str:
    return f"array_position({LEVELS}, {column})"


# The level an ungraded paper's Weight gives it, from `rarities r` (none outside the collection).
FLOOR = (
    f"CASE WHEN r.paper_id IS NOT NULL THEN CASE coalesce(r.weight, '{NO_WEIGHT.value}') "
    + " ".join(f"WHEN '{w.value}' THEN '{level.value}'" for w, level in WEIGHT_FLOORS.items())
    + " END END"
)
# A membership `m` that puts its paper in its class on a page: one that stands (the owner's
# label on a class outranks every other source for it; core.classification.standing) and is not
# for grading only.
SHOWN_MEMBER = """
    m.member AND m.source IN ('classifier', 'owner', 'miss')
    AND (m.source = 'owner' OR NOT EXISTS (
        SELECT 1 FROM memberships o WHERE o.paper_id = m.paper_id AND o.class = m.class
        AND o.source = 'owner'))
"""
# The papers on each scope topic's page (`pairs`)...
SCOPE = f"""
map AS (SELECT * FROM unnest(%(map_classes)s::text[], %(map_topics)s::text[])
        AS map (class, topic)),
up AS (SELECT * FROM unnest(%(up_below)s::text[], %(up_topics)s::text[]) AS up (below, topic)),
pairs AS (
    SELECT map.topic, m.paper_id FROM memberships m JOIN map ON map.class = m.class
    WHERE {SHOWN_MEMBER}
    UNION ALL
    SELECT up.topic, g.paper_id FROM effective_grades g JOIN up ON up.below = g.topic)
"""
# ...and how each shows there (`standing`): the topic's own grade, else its best followed
# descendant's (`via`), else ungraded at its Weight's floor (core.grading.page_standing, in SQL).
STANDING = f""",
best AS (
    SELECT DISTINCT ON (up.topic, g.paper_id) up.topic, g.paper_id, g.topic AS via, g.grade,
           g.rarity
    FROM effective_grades g JOIN up ON up.below = g.topic AND up.below <> up.topic
    ORDER BY up.topic, g.paper_id, {_rank("g.rarity")} DESC,
             array_position(%(order)s::text[], g.topic)),
standing AS (
    SELECT s.topic, s.paper_id, coalesce(own.grade, best.grade) AS grade,
           coalesce(own.rarity, best.rarity, {FLOOR}) AS rarity,
           CASE WHEN own.paper_id IS NULL THEN best.via END AS via
    FROM (SELECT DISTINCT topic, paper_id FROM pairs) s
    LEFT JOIN effective_grades own ON own.paper_id = s.paper_id AND own.topic = s.topic
    LEFT JOIN best ON best.topic = s.topic AND best.paper_id = s.paper_id
    LEFT JOIN rarities r ON r.paper_id = s.paper_id)
"""

type Sort = Literal["rarest", "newest", "added", "title", "best"]
# A grade, or `ungraded`: no grade on the topics in view.
type GradeLevel = Literal["must_read", "relevant", "adjacent", "none", "ungraded"]
UNGRADED = "ungraded"
GRADE_LEVELS: tuple[str, ...] = ("must_read", "relevant", "adjacent", "none", UNGRADED)
# A rarity, or `unrated`: no rarity, in the list asked for (on Papers, a paper not classified
# yet).
type RarityLevel = Literal["legendary", "epic", "rare", "uncommon", "common", "unrated"]
UNRATED = "unrated"


@dataclass
class Query:
    """What a list shows. Papers: the whole collection, or the pages of `topics` (each with its
    subtree) or of every topic at `depth`. Rarity and grade are the levels, which the counts
    leave out. `ids` keeps the list to those papers. `reaction` and `processed` are the MCP
    server's alone (mcp.md, Search): the web app has no such filters."""

    q: str | None = None
    topics: list[str] = field(default_factory=list)
    depth: Depth | None = None
    rarity: list[RarityLevel] = field(default_factory=list)
    grade: list[GradeLevel] = field(default_factory=list)
    saved: bool | None = None
    code: bool | None = None  # the abstract announces released code
    weight: list[Weight] = field(default_factory=list)
    since: date | None = None  # published on or after, a UTC day
    until: date | None = None  # published on or before
    reaction: ReactionValue | None = None  # the owner gave it this thumb, on any topic or none
    processed: bool = False  # only papers litwatch processed: classified, in the collection
    sort: Sort = "rarest"
    ids: list[str] | None = None

    @property
    def collection_only(self) -> bool:
        """Whether a filter only the collection can answer is set: a paper outside it has no
        topic, level, Weight, analysis or thumb, was not processed, and is not saved, so search
        leaves out the papers its providers find outside it."""
        ours = (self.topics, self.depth, self.rarity, self.grade, self.weight, self.reaction)
        return any(ours) or self.code is not None or self.saved is True or self.processed


@dataclass
class Listed:
    """One page of a list: the rows in order, how many papers the whole filter matches, and how
    many each level holds under every filter but the levels (`unrated`: no rarity yet)."""

    rows: list[dict[str, Any]]
    total: int
    rarities: dict[str, int]
    grades: dict[str, int]


async def _all(unit: ReadUnit, query: Any, params: Any = ()) -> list[dict]:
    return await (await unit.execute(query, params)).fetchall()


async def _one(unit: ReadUnit, query: Any, params: Any = ()) -> dict | None:
    return await (await unit.execute(query, params)).fetchone()


# -- the status line -------------------------------------------------------------------------------


async def stopped(unit: ReadUnit, *, unacknowledged: bool) -> dict[str, int]:
    """What waits on the owner after a failure: papers awaiting classification, with analysis,
    a grading or a full-text pass stopped, and digests that failed; with `unacknowledged`, only
    what the owner has not acknowledged (the status line's count)."""
    from litwatch.store import digests  # it reads this module's SCOPE

    seen = {"unacknowledged": unacknowledged}
    return {
        "awaiting_classification": await failures.count_stuck(
            unit, "classification", FAILED_RUNS, **seen
        ),
        "analysis_failed": await failures.count_stuck(unit, "analysis", FAILED_RUNS, **seen),
        "ungraded": await failures.count_stuck(unit, "grading", FAILED_RUNS, **seen),
        "fulltext_failed": await fulltext.count_stuck(unit, FAILED_RUNS, **seen),
        "digests_failed": await digests.count_failed(unit, **seen),
    }


async def status(unit: ReadUnit) -> dict[str, Any]:
    """The latest nightly run: none yet, running, failed (or open with its process gone), or done;
    done with papers awaiting classification, with analysis, a grading or a full-text pass
    stopped, or with a digest that failed, needs the owner's attention, until the owner
    acknowledges them (a failed run is never acknowledged). What is stopped is counted whether
    or not a night ran (a digest written by hand can fail before the first), and only what the
    owner has not acknowledged. `papers` are those the run classified; while it runs, `waiting`
    are those still to classify; `judging_failed`, the papers its judging failed on, each once,
    while a failure of theirs is still to be tried again (D8: shown even when too few to
    withhold the digests; a stopped one is counted above, until acknowledged)."""
    counts = await stopped(unit, unacknowledged=True)
    run = await runs.latest(unit, "nightly")
    if run is None:
        return {"state": "none", **counts}
    papers = await _one(
        unit,
        # The owner's classifications by hand (model `owner`) during the run are not its work.
        "SELECT count(*) AS n FROM classifications WHERE classified_at >= %(from)s "
        "AND (%(to)s::timestamptz IS NULL OR classified_at <= %(to)s) AND model <> 'owner'",
        {"from": run["started_at"], "to": run["finished_at"]},
    )
    result: dict[str, Any] = {
        "run_id": run["id"],
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "papers": papers["n"],
        "judging_failed": await runs.judging_failed(unit, run["id"], FAILED_RUNS),
        **counts,
    }
    if run["finished_at"] is None and run["alive"]:
        waiting = await _one(
            unit,
            """
            SELECT count(*) AS n FROM papers p
            LEFT JOIN step_failures f ON f.paper_id = p.id AND f.step = 'classification'
                 AND f.paper_revision = p.revision
            WHERE NOT p.dropped AND coalesce(f.failed_runs, 0) < %s
              AND NOT EXISTS (SELECT 1 FROM classifications c
                              WHERE c.paper_id = p.id AND c.paper_revision = p.revision)
            """,
            (FAILED_RUNS,),
        )
        return result | {"state": "running", "waiting": waiting["n"]}
    if run["error"] or run["finished_at"] is None:
        error = run["error"] or "the run's process ended without closing it"
        return result | {"state": "failed", "error": error}
    attention = any(counts.values())
    return result | {"state": "attention" if attention else "quiet"}


# -- lists -----------------------------------------------------------------------------------------


def _scope(tree: Taxonomy | None, topics: list[str]) -> dict[str, Any]:
    """The parameters of `SCOPE` and `STANDING` for the pages of `topics`, shown topics of
    `tree`."""
    found: dict[str, Any] = {k: [] for k in ("map_classes", "map_topics", "up_below", "up_topics")}
    for slug in topics:
        for c in tree.subtree(slug):
            found["map_classes"].append(c)
            found["map_topics"].append(slug)
        for t in tree.under(slug):
            found["up_below"].append(t.slug)
            found["up_topics"].append(slug)
    return found | {"order": [t.slug for t in tree.shown()] if tree else []}


def _filters(query: Query) -> tuple[list[str], dict[str, Any]]:
    """Conditions on `papers p`, `rarities r` and `library l` for every filter but the levels."""
    # A dropped paper (dismissed or withdrawn) is out of every list, unless asked for by id; a
    # withdrawn one the owner saved stays on the saved list, marked.
    params: dict[str, Any] = {}
    if query.ids is not None:
        where = ["p.id = ANY(%(ids)s)"]
        params["ids"] = query.ids
    else:
        where = ["p.dismissed_at IS NULL" if query.saved else "NOT p.dropped"]
    if query.q:
        where.append("p.search @@ websearch_to_tsquery('english', %(q)s)")
        params["q"] = query.q
    if query.saved is not None:
        where.append("coalesce(l.saved, false) = %(saved)s")
        params["saved"] = query.saved
    if query.code is not None:
        # One analysis per revision: analysis runs only on a revision that has none.
        where.append(
            "EXISTS (SELECT 1 FROM analyses a WHERE a.paper_id = p.id "
            "AND a.paper_revision = p.revision AND a.releases_code) = %(code)s"
        )
        params["code"] = query.code
    if query.reaction:
        where.append(
            "EXISTS (SELECT 1 FROM reactions x WHERE x.paper_id = p.id AND x.value = %(reaction)s)"
        )
        params["reaction"] = query.reaction.value
    if query.processed:
        where.append("EXISTS (SELECT 1 FROM classifications c WHERE c.paper_id = p.id)")
    if query.weight:
        where.append("r.weight = ANY(%(weight)s)")
        params["weight"] = [w.value for w in query.weight]
    if query.since:
        where.append("p.published >= %(since)s::timestamp AT TIME ZONE 'UTC'")
        params["since"] = query.since
    if query.until:
        where.append("p.published < %(until)s::timestamp AT TIME ZONE 'UTC'")
        params["until"] = query.until + timedelta(days=1)
    return where, params


def _levels(
    query: Query, rarity: str, graded: str, ungraded: str
) -> tuple[list[str], dict[str, Any]]:
    """Conditions for the level filters: `rarity` is the level's column (null: unrated),
    `graded` and `ungraded` say a paper has one of `%(grades)s` or no grade at all."""
    where, params = [], {}
    named = [r for r in query.rarity if r != UNRATED]
    either = ([f"{rarity} = ANY(%(rarity)s)"] if named else []) + (
        [f"{rarity} IS NULL"] if UNRATED in query.rarity else []
    )
    if either:
        where.append("(" + " OR ".join(either) + ")")
        params["rarity"] = named
    named = [g for g in query.grade if g != UNGRADED]
    either = ([graded] if named else []) + ([ungraded] if UNGRADED in query.grade else [])
    if either:
        where.append("(" + " OR ".join(either) + ")")
        params["grades"] = named
    return where, params


def _order(query: Query, rarity: str) -> str:
    if query.sort == "best" and query.q:
        return "ts_rank(p.search, websearch_to_tsquery('english', %(q)s)) DESC, p.id"
    return {
        "newest": "p.published DESC NULLS LAST, p.id",
        "added": "p.fetched_at DESC, p.id",
        "title": "p.title, p.id",
    }.get(query.sort, f"{_rank(rarity)} DESC NULLS LAST, p.published DESC NULLS LAST, p.id")


async def _list(
    unit: ReadUnit,
    query: Query,
    *,
    ctes: str,
    source: str,
    where: list[str],
    levels: list[str],
    params: dict[str, Any],
    rarity: str,
    grade: str,
    extra: str = "",
    limit: int | None,
    offset: int,
) -> tuple[list[dict[str, Any]], int, dict[str, int], dict[str, int]]:
    """The page (ids, and the `extra` columns) in the list's order, the total, and the counts
    per rarity and per grade, for one filter. `source` holds `papers p`, `rarities r` and
    `library l`; `rarity` and `grade` are the levels' columns."""
    on = " AND ".join(where)
    hits = " AND ".join(levels) or "true"
    with_ = f"WITH {ctes}" if ctes else ""
    counted = await _all(
        unit,
        f"""
        {with_}
        SELECT {rarity} AS rarity, {grade} AS grade, count(*) AS n,
               count(*) FILTER (WHERE {hits}) AS hits
        FROM {source} WHERE {on} GROUP BY 1, 2
        """,
        params,
    )
    page = await _all(
        unit,
        f"""
        {with_}
        SELECT p.id{extra} FROM {source} WHERE {on} AND {hits}
        ORDER BY {_order(query, rarity)} LIMIT %(limit)s OFFSET %(offset)s
        """,
        params | {"limit": limit, "offset": offset},
    )
    rarities = dict.fromkeys([r.value for r in reversed(Rarity)], 0) | {UNRATED: 0}
    grades = dict.fromkeys(GRADE_LEVELS, 0)
    for row in counted:
        rarities[row["rarity"] or UNRATED] += row["n"]
        grades[row["grade"] or UNGRADED] += row["n"]
    return page, sum(row["hits"] for row in counted), rarities, grades


async def papers(
    unit: ReadUnit,
    tree: Taxonomy | None,
    query: Query,
    *,
    limit: int | None = 50,
    offset: int = 0,
    ids_only: bool = False,
) -> Listed:
    """A page of the collection (Papers, search, lookups), each row at its mixed-list rarity.
    With topics or a depth, only their pages' papers. A grade filter asks for a grade (a
    badge's) on a topic in view: those topics and the followed topics under them, or any.
    `ids_only` leaves each row its id alone, for callers that need only the matches (BibTeX)."""
    shown = tree.shown() if tree else []
    where, params = _filters(query)
    in_view = [t.slug for t in shown]
    ctes, scoped = "", ""
    if query.topics or query.depth:
        chosen = [
            t.slug
            for t in shown
            if (not query.topics or t.slug in query.topics)
            and (query.depth is None or t.depth == query.depth)
        ]
        ctes = SCOPE
        params |= _scope(tree, chosen)
        scoped = "JOIN (SELECT DISTINCT paper_id FROM pairs) sc ON sc.paper_id = p.id "
        in_view = list(dict.fromkeys(params["up_below"]))
    params["in_view"] = in_view
    graded = (
        "EXISTS (SELECT 1 FROM effective_grades e WHERE e.paper_id = p.id "
        "AND e.topic = ANY(%(in_view)s) AND e.grade = ANY(%(grades)s))"
    )
    ungraded = (
        "NOT EXISTS (SELECT 1 FROM effective_grades e WHERE e.paper_id = p.id "
        "AND e.topic = ANY(%(in_view)s))"
    )
    levels, more = _levels(query, "r.level", graded, ungraded)
    page, total, rarities, _ = await _list(
        unit,
        query,
        ctes=ctes,
        source=f"papers p {scoped}LEFT JOIN rarities r ON r.paper_id = p.id "
        "LEFT JOIN library l ON l.paper_id = p.id",
        where=where,
        levels=levels,
        params=params | more,
        rarity="r.level",
        grade="NULL::text",
        limit=limit,
        offset=offset,
    )
    ids = [r["id"] for r in page]
    rows = [{"id": i} for i in ids] if ids_only else await _rows(unit, ids, in_view)
    return Listed(rows=rows, total=total, rarities=rarities, grades={})


async def topic_papers(
    unit: ReadUnit,
    tree: Taxonomy,
    slug: str,
    query: Query,
    *,
    limit: int | None = 50,
    offset: int = 0,
) -> Listed:
    """A page of one topic's papers, each with how it shows there: `grade`, `rarity` (the topic
    page's) and `via`. The levels filter and count by those."""
    where, params = _filters(query)
    params |= _scope(tree, [slug])
    levels, more = _levels(query, "st.rarity", "st.grade = ANY(%(grades)s)", "st.grade IS NULL")
    page, total, rarities, grades = await _list(
        unit,
        query,
        ctes=SCOPE + STANDING,
        source="standing st JOIN papers p ON p.id = st.paper_id "
        "LEFT JOIN rarities r ON r.paper_id = p.id LEFT JOIN library l ON l.paper_id = p.id",
        where=where,
        levels=levels,
        params=params | more,
        rarity="st.rarity",
        grade="st.grade",
        extra=", st.grade, st.rarity, st.via",
        limit=limit,
        offset=offset,
    )
    in_view = list(dict.fromkeys(params["up_below"]))
    rows = await _rows(unit, [r["id"] for r in page], in_view)
    for row, standing in zip(rows, page, strict=True):
        row |= {k: standing[k] for k in ("grade", "rarity", "via")}
    return Listed(rows=rows, total=total, rarities=rarities, grades=grades)


async def _rows(unit: ReadUnit, ids: list[str], in_view: list[str]) -> list[dict]:
    """The rows of a page, in its order: each paper with its current Gist, Weight and facets,
    its mixed-list rarity, its effective grades and the classes it stands in on a page
    (`grades`, `members`: what its badges come from), whether it is saved, and its open state
    on an `in_view` topic or its own: `word` (a verdict asking for the owner's word,
    `ASKS_WORD`, they have not labelled), else `failure` (a step stopped after `FAILED_RUNS`
    failed runs: classification, analysis, a grading or a full-text pass; or a full-text pass
    awaiting text over a week)."""
    if not ids:
        return []
    found = await _all(
        unit,
        f"""
        SELECT p.id, p.title, {AUTHORS} AS authors, p.published, r.level AS rarity, r.weight,
               coalesce(l.saved, false) AS saved, {CURRENT_GIST} AS gist,
               a.contribution, a.releases_code, a.releases_weights,
               (SELECT coalesce(jsonb_agg(jsonb_build_object(
                    'topic', e.topic, 'fit', e.fit, 'grade', e.grade, 'rarity', e.rarity)), '[]')
                FROM effective_grades e WHERE e.paper_id = p.id) AS grades,
               ARRAY(SELECT m.class FROM memberships m WHERE m.paper_id = p.id
                     AND {SHOWN_MEMBER}) AS members,
               p.withdrawn_at,
               CASE WHEN p.dropped THEN NULL  -- dismissal or withdrawal ended its work
                    WHEN EXISTS (
                        SELECT 1 FROM (
                            SELECT DISTINCT ON (v.topic) v.topic, v.fit, v.split, v.escalated,
                                   v.one_lab
                            FROM verdicts v WHERE v.paper_id = p.id AND v.topic = ANY(%(in_view)s)
                            ORDER BY v.topic, v.paper_revision DESC, v.recorded_at DESC, v.id DESC
                        ) cv
                        WHERE {ASKS_WORD} AND NOT EXISTS (
                            SELECT 1 FROM labels lb WHERE lb.paper_id = p.id
                            AND lb.topic = cv.topic))
                    THEN 'word'
                    WHEN EXISTS (
                        SELECT 1 FROM step_failures f WHERE f.paper_id = p.id
                        AND f.failed_runs >= %(runs)s
                        AND (f.step <> 'grading' OR f.topic = ANY(%(in_view)s))
                        AND {failures.ACTIONABLE})
                      OR {fulltext.STUCK_EXISTS}
                    THEN 'failure' END AS state
        FROM papers p
        LEFT JOIN rarities r ON r.paper_id = p.id
        LEFT JOIN library l ON l.paper_id = p.id
        LEFT JOIN LATERAL (
            SELECT contribution, releases_code, releases_weights FROM analyses
            WHERE paper_id = p.id AND paper_revision = p.revision ORDER BY id DESC LIMIT 1
        ) a ON true
        WHERE p.id = ANY(%(ids)s)
        """,
        {"ids": ids, "in_view": in_view} | fulltext.stuck_params(FAILED_RUNS),
    )
    by_id = {r["id"]: r for r in found}
    return [by_id[i] for i in ids]


# -- topics ----------------------------------------------------------------------------------------


async def topic_cards(unit: ReadUnit, tree: Taxonomy) -> dict[str, dict[str, Any]]:
    """Per shown topic: how many papers its page holds, how many of them are saved, how many at
    each of the page's rarity levels, and its newest must read."""
    slugs = [t.slug for t in tree.shown()]
    params = _scope(tree, slugs)
    levels = [r.value for r in reversed(Rarity)]
    by_level = ", ".join(f"count(*) FILTER (WHERE st.rarity = '{r}') AS {r}" for r in levels)
    counted = await _all(
        unit,
        f"""
        WITH {SCOPE}{STANDING}
        SELECT st.topic, count(*) AS papers, count(*) FILTER (WHERE l.saved) AS saved, {by_level},
               (array_agg(p.id ORDER BY p.published DESC NULLS LAST, p.id)
                    FILTER (WHERE st.grade = 'must_read'))[1] AS newest
        FROM standing st JOIN papers p ON p.id = st.paper_id AND NOT p.dropped
        LEFT JOIN library l ON l.paper_id = p.id
        GROUP BY st.topic
        """,
        params,
    )
    newest = [r["newest"] for r in counted if r["newest"]]
    titles = {
        r["id"]: r["title"]
        for r in await _all(unit, "SELECT id, title FROM papers WHERE id = ANY(%s)", (newest,))
    }
    cards: dict[str, dict[str, Any]] = {
        s: {"papers": 0, "saved": 0, "rarities": dict.fromkeys(levels, 0), "newest": None}
        for s in slugs
    }
    for row in counted:
        cards[row["topic"]] = {
            "papers": row["papers"],
            "saved": row["saved"],
            "rarities": {r: row[r] for r in levels},
            "newest": {"id": row["newest"], "title": titles[row["newest"]]}
            if row["newest"]
            else None,
        }
    return cards


# -- a paper ---------------------------------------------------------------------------------------


async def paper(unit: ReadUnit, paper_id: str) -> dict[str, Any] | None:
    """What a paper's page is built from, for every topic, followed or not: the paper with its
    library state, rarity, current Weight, Gist and facets; its effective grades, current
    verdicts, labels, reactions and misses; its newest classification and its memberships; the
    steps failing on its current text; its Brief, its current full-text pass and those waiting on
    the owner; and its history."""
    found = await _one(
        unit,
        f"""
        SELECT p.id, p.title, p.abstract, {AUTHORS} AS authors, p.published, p.updated,
               p.version, p.revision, p.version_history, p.withdrawn_at, p.comments, p.dropped,
               coalesce(l.saved, false) AS saved, l.hand, r.level AS rarity,
               {CURRENT_GIST} AS gist, {CURRENT_GIST_SOURCE} AS gist_source,
               EXISTS (SELECT 1 FROM classifications c WHERE c.paper_id = p.id) AS in_collection,
               -- What the next run classifies (`classifications.due`).
               (NOT p.dropped
                AND NOT EXISTS (SELECT 1 FROM classifications c
                                WHERE c.paper_id = p.id AND c.paper_revision = p.revision)
                AND coalesce((SELECT failed_runs FROM step_failures f
                              WHERE f.paper_id = p.id AND f.step = 'classification'
                                AND f.paper_revision = p.revision), 0) < %s) AS next_run,
               w.weight, w.reason AS weight_reason, w.source AS weight_source,
               a.contribution, a.releases_code, a.releases_weights
        FROM papers p
        LEFT JOIN library l ON l.paper_id = p.id
        LEFT JOIN rarities r ON r.paper_id = p.id
        LEFT JOIN LATERAL ({CURRENT_WEIGHT}) w ON true
        LEFT JOIN LATERAL (
            SELECT contribution, releases_code, releases_weights FROM analyses
            WHERE paper_id = p.id AND paper_revision = p.revision ORDER BY id DESC LIMIT 1
        ) a ON true
        WHERE p.id = %s
        """,
        (FAILED_RUNS, paper_id),
    )
    if found is None:
        return None
    p = {"p": paper_id}
    queries = {
        "grades": "SELECT topic, fit, grade, rarity FROM effective_grades WHERE paper_id = %(p)s",
        # the current verdict per topic
        "verdicts": "SELECT DISTINCT ON (topic) topic, fit, reason, opinions, split, escalated, "
        "one_lab, "
        "paper_revision, recorded_at FROM verdicts WHERE paper_id = %(p)s "
        "ORDER BY topic, paper_revision DESC, recorded_at DESC, id DESC",
        "labels": "SELECT topic, value, origin, set_by, labelled_at FROM labels "
        "WHERE paper_id = %(p)s",
        "reactions": "SELECT topic, value, reason, reacted_at FROM reactions "
        "WHERE paper_id = %(p)s",
        "misses": "SELECT topic, reported_at FROM misses WHERE paper_id = %(p)s",
        "memberships": "SELECT class, source, member, probability FROM memberships "
        "WHERE paper_id = %(p)s ORDER BY class, source",
        "failures": "SELECT f.step, nullif(f.topic, '') AS topic, f.failed_runs, f.last_error, "
        "f.stopped_by_refusal "
        "FROM step_failures f JOIN papers p ON p.id = f.paper_id "
        f"WHERE f.paper_id = %(p)s AND {failures.ACTIONABLE}",
        "history": """
            SELECT 'graded' AS what, recorded_at AS at, topic, fit AS value, NULL AS reason,
                   paper_revision AS revision, split, escalated
            FROM verdicts WHERE paper_id = %(p)s
            UNION ALL
            SELECT 'labelled', labelled_at, topic, value, NULL, NULL, NULL, NULL
            FROM labels WHERE paper_id = %(p)s
            UNION ALL
            SELECT 'reacted', reacted_at, topic, value, reason, NULL, NULL, NULL
            FROM reactions WHERE paper_id = %(p)s
            UNION ALL
            SELECT 'missed', reported_at, topic, NULL, NULL, NULL, NULL, NULL
            FROM misses WHERE paper_id = %(p)s
            UNION ALL
            SELECT 'classified', classified_at, primary_class, NULL, NULL, paper_revision,
                   NULL, NULL
            FROM classifications WHERE paper_id = %(p)s
            ORDER BY at, what""",
    }
    for key, query in queries.items():
        found[key] = await _all(unit, query, p)
    found["brief"] = await fulltext.brief_for(unit, paper_id)
    found["text_pass"] = await fulltext.text_pass_for(unit, paper_id)
    found["stuck_passes"] = await _all(
        unit,
        "SELECT f.id, f.kind, f.state, f.last_error, f.refused FROM fulltext_passes f "
        f"JOIN papers p ON p.id = f.paper_id WHERE f.paper_id = %(p)s AND {fulltext.STUCK}",
        p | fulltext.stuck_params(FAILED_RUNS),
    )
    found["classification"] = await _one(
        unit,
        "SELECT c.primary_class, k.name AS primary_name, c.model, c.classified_at, "
        "c.paper_revision FROM classifications c JOIN classes k ON k.slug = c.primary_class "
        "WHERE c.paper_id = %(p)s ORDER BY c.paper_revision DESC, c.id DESC LIMIT 1",
        p,
    )
    return found


async def class_names(unit: ReadUnit, slugs: list[str]) -> dict[str, str]:
    """The names of classes, retired ones included."""
    rows = await _all(unit, "SELECT slug, name FROM classes WHERE slug = ANY(%s)", (slugs,))
    return {r["slug"]: r["name"] for r in rows}


async def in_library(unit: ReadUnit, paper_id: str) -> dict[str, Any] | None:
    """What an integration acting on the library reads of a paper: whether it is saved, and its
    effective grade per Focus topic (`focus`: slug, name, grade) in the owner's order."""
    found = await _one(
        unit,
        "SELECT coalesce(l.saved, false) AS saved FROM papers p "
        "LEFT JOIN library l ON l.paper_id = p.id WHERE p.id = %s",
        (paper_id,),
    )
    if found is None:
        return None
    found["focus"] = await _all(
        unit,
        "SELECT t.class AS slug, c.name, g.grade FROM effective_grades g "
        "JOIN topics t ON t.class = g.topic AND t.depth = 'focus' AND t.status <> 'draft' "
        "JOIN classes c ON c.slug = t.class WHERE g.paper_id = %s ORDER BY t.position",
        (paper_id,),
    )
    return found
