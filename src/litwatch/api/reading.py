"""The reading side's routes: the status line, Papers, the Topics tab and a topic's page, a
paper's page, and the owner's word (docs/specs/v1/DESIGN.md, Shell, Pages and Interactions)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse

from litwatch.api import integrations as integrations_api
from litwatch.api import schemas as s
from litwatch.api.deps import (
    Access,
    Db,
    Rules,
    protected,
    set_token_cookie,
    token_ok,
)
from litwatch.archive import ArchiveClient, ArchiveError
from litwatch.core import (
    Cause,
    Depth,
    Effective,
    Hand,
    Label,
    LabelOrigin,
    PageStanding,
    Publication,
    Reaction,
    ReactionReason,
    SearchFilters,
    Taxonomy,
    Topic,
    Weight,
    badge_order,
    page_standing,
    whose_word,
    withdrawn_at,
)
from litwatch.core.classification import Membership, Source, standing
from litwatch.core.digests import DAILY, DigestPeriod
from litwatch.core.privacy import diagnostic
from litwatch.core.rules import FAILED_RUNS, REACTION_WORDS
from litwatch.events import Integration
from litwatch.feedback import misses, word
from litwatch.feedback.word import Settled
from litwatch.gates.database import DatabaseGate, ReadUnit
from litwatch.intake.search import NoAnswerError
from litwatch.jobs import publications as lookups
from litwatch.publications import SourceError, dblp
from litwatch.publications.bibtex import Cited, entries
from litwatch.store import digests as digests_store
from litwatch.store import integrations as integrations_store
from litwatch.store import jobs as jobs_store
from litwatch.store import papers as papers_store
from litwatch.store import publications as publications_store
from litwatch.store import reading
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store import word as word_store

router = protected("/api")

NOT_FOUND = {404: {"description": "No such paper or topic"}}
# An owner action that fetches a paper from arXiv, when arXiv does not answer in time.
ARXIV_SILENT = {503: {"description": "arXiv did not answer in time; nothing was stored"}}
ARCHIVE_DOWN = "The archive did not answer"
# Past the archive's wait for a PDF, the time left to read one that became ready at its end.
PDF_READ_SLACK = 10.0
# The archive's record of a paper litwatch lacks, for its page: one bound over the whole read.
ARCHIVE_PAGE_BUDGET = 10.0


async def _shown(c: ReadUnit, slug: str) -> tuple[str, Topic] | None:
    """The shown topic on class `slug`, with its class's name."""
    tree = await taxonomy_store.load(c)
    topic = next((t for t in tree.shown() if t.slug == slug), None) if tree else None
    return (tree.get(slug).name, topic) if topic else None


async def _topic(c: ReadUnit, slug: str) -> tuple[str, Topic]:
    """The shown topic on class `slug`, with its class's name; 404 for any other."""
    found = await _shown(c, slug)
    if found is None:
        raise HTTPException(status_code=404, detail="no such topic")
    return found


async def _known(c: ReadUnit, paper_id: str) -> None:
    if await papers_store.get(c, paper_id) is None:
        raise HTTPException(status_code=404, detail="no such paper")


def _looks(tree: Taxonomy | None) -> dict[str, s.Badge]:
    """Every shown topic's badge, in the fixed order."""
    if tree is None:
        return {}
    return {
        t.slug: s.Badge(
            slug=t.slug,
            name=tree.get(t.slug).name,
            depth=t.depth,
            monogram=t.monogram,
            colour=t.colour,
        )
        for t in tree.shown()
    }


def _standings(
    tree: Taxonomy | None,
    members: Iterable[str],
    grades: list[dict[str, Any]],
    weight: Weight | None,
) -> dict[str, PageStanding]:
    """The shown topics on whose page the paper is, as `store.reading.SCOPE` finds them, each as
    its page shows it (`page_standing`), in the fixed order: the topics at or above a class it
    stands in, and those graded it or with a followed descendant that did."""
    if tree is None:
        return {}
    shown = [t.slug for t in tree.shown()]
    effective = {
        g["topic"]: Effective(fit=g["fit"], grade=g["grade"], rarity=g["rarity"])
        for g in grades
        if g["topic"] in shown
    }
    classes = {c.slug for c in tree.classes}
    on = {a for c in [*members, *effective] if c in classes for a in [c, *tree.ancestors(c)]}
    found = {}
    for slug in shown:
        if slug in on:
            under = [t.slug for t in tree.under(slug) if t.slug != slug and t.slug in effective]
            below = [(t, effective[t]) for t in under]
            found[slug] = page_standing(effective.get(slug), below, weight)
    return found


def _badges(looks: dict[str, s.Badge], standings: dict[str, PageStanding]) -> list[s.GradedBadge]:
    """The paper's badges: its followed topics, the one giving the highest level first (ties in
    the fixed order); `grade` is null where neither the topic nor a descendant graded it."""
    levels = [(t, looks[t].depth, st.rarity) for t, st in standings.items()]
    return [
        s.GradedBadge(**looks[t].model_dump(), grade=standings[t].grade, rarity=standings[t].rarity)
        for t in badge_order(levels)
    ]


def _facets(r: dict[str, Any]) -> s.Facets | None:
    if r["contribution"] is None:
        return None
    return s.Facets(
        contribution=r["contribution"],
        releases_code=r["releases_code"],
        releases_weights=r["releases_weights"],
    )


def _row[R: s.Row](
    tree: Taxonomy | None, looks: dict[str, s.Badge], r: dict[str, Any], model: type[R]
) -> R:
    extra = {k: r[k] for k in ("grade", "via") if k in r}
    weight = Weight(r["weight"]) if r["weight"] else None
    return model(
        **{k: r[k] for k in ("id", "title", "authors", "published", "gist", "weight", "rarity")},
        facets=_facets(r),
        badges=_badges(looks, _standings(tree, r["members"], r["grades"], weight)),
        saved=r["saved"],
        state=r["state"],
        withdrawn_at=r["withdrawn_at"],
        **extra,
    )


def _query(params: s.ListQuery) -> reading.Query:
    found = params.model_dump(include=set(s.ListQuery.model_fields))
    if isinstance(params, s.PaperQuery):
        found |= {"topics": params.topic, "depth": params.depth}
    return reading.Query(**found)


def _topics_known(tree: Taxonomy | None, slugs: list[str]) -> None:
    shown = {t.slug for t in tree.shown()} if tree else set()
    if unknown := [x for x in slugs if x not in shown]:
        raise HTTPException(status_code=404, detail=f"no such topic: {', '.join(unknown)}")


# -- papers ----------------------------------------------------------------------------------------


def _shows_outside(query: s.PaperQuery) -> bool:
    """Whether a Papers filter keeps the outside band: none of its filters is one only the
    collection has (`reading.Query.collection_only`), and it does not ask for the collection's
    band alone."""
    return query.source != "collection" and not _query(query).collection_only


def outside_filters(params: s.PapersIn) -> SearchFilters:
    """What a search asks the providers for the outside band. They rank by relevance whatever
    the collection's sort; a date sort asks them for their newest."""
    return SearchFilters(
        since=params.since,
        until=params.until,
        limit=params.limit,
        sort="newest" if params.sort == "newest" else "relevance",
    )


@router.get("/papers", responses=NOT_FOUND)
async def papers(request: Request, db: Db, params: Annotated[s.PapersIn, Query()]) -> s.Papers:
    """Papers: the whole collection, rarest first. A search also asks the search providers, on
    its first page, for papers the collection lacks: the `outside` band. A filter only the
    collection has (topic, depth, a level, saved, code, Weight) leaves the band out; `source`
    keeps one band only."""
    answer = s.Papers(rows=[], total=0, counts=s.RarityCounts())
    async with db.read("papers") as unit:
        tree = await taxonomy_store.load(unit)
        _topics_known(tree, params.topic)
        looks = _looks(tree)
        if params.source != "outside":
            listed = await reading.papers(
                unit, tree, _query(params), limit=params.limit, offset=params.offset
            )
            answer.rows = [_row(tree, looks, r, s.Row) for r in listed.rows]
            answer.total, answer.counts = listed.total, s.RarityCounts(**listed.rarities)
    if params.q and params.offset == 0 and _shows_outside(params):
        filters = outside_filters(params)
        st = request.app.state
        answer.outside, answer.left_out = await integrations_api.search_outside(
            db,
            params.q,
            filters,
            st.integrations,
            st.search_pool,
            st.search_timeout,
            st.search_stats,
        )
    return answer


# A figure's address carries `v`, when its read was written: the read written again has other
# figures under the same names, at another address, so one fetched with it is kept for good.
FIGURE_KEPT = "private, max-age=31536000, immutable"


# Declared before the PDF and the paper's page, whose paths would take a figure's address (one
# named "pdf" too) as part of the id.
@router.get(
    "/papers/{paper_id:path}/deep/figures/{name}",
    response_class=Response,
    responses={
        200: {"content": {"image/webp": {}}, "description": "The figure, as stored with the read"},
        404: {
            "description": "The paper's Deep read has no figure of that name, or `v` names a "
            "read written over since"
        },
    },
)
async def deep_figure(paper_id: str, name: str, db: Db, v: str | None = None) -> Response:
    """One of the paper's figures its Deep read shows, by the name the read's `fig` block
    cites. With `v` (when the read was written, as the paper page asks) it is that read's figure
    or none, and the answer may be kept; without it, the current read's, fetched again each
    time."""
    written = None
    if v:
        try:
            written = datetime.fromisoformat(v)
        except ValueError:
            raise HTTPException(status_code=404, detail="no such figure") from None
    async with db.read("deep figure") as unit:
        found = await integrations_store.figure(unit, paper_id, name, written)
    if found is None:
        raise HTTPException(status_code=404, detail="no such figure")
    return Response(
        found.data,
        media_type=found.mime,
        headers={
            "Cache-Control": FIGURE_KEPT if v else "private, no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


# Declared before the paper's page, whose path would take "/pdf" as part of the id.
@router.get(
    "/papers/{paper_id:path}/pdf",
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {}}, "description": "The PDF, from the archive"},
        307: {"description": "arXiv's PDF: no archive, or none it could get in time"},
    },
)
async def pdf(
    paper_id: str,
    request: Request,
    db: Db,
    version: Annotated[int | None, Query(ge=1, description="This arXiv version's PDF")] = None,
) -> Response:
    """The paper's PDF as the owner opens it: from the archive, which is asked for it urgently
    (the storage policy fetches PDFs it does not keep when opened, archive.md) and waited on
    for its `wait_seconds`. A paper litwatch has not fetched is known by the archive's record
    of it. arXiv's PDF without an archive, for a paper neither holds, or when the archive
    cannot get it in time. The database is read before the wait, which holds no connection.
    `version` asks for that version's PDF, as the deep service does for the version its text
    is of; without it, the version litwatch knows of."""
    archive = request.app.state.archive
    async with db.read("pdf") as unit:
        held = await papers_store.get(unit, paper_id)
    body = None
    if archive is not None:
        try:
            # One bound over every archive call: the record, the request, the wait, the file.
            async with asyncio.timeout(archive.wait_seconds + PDF_READ_SLACK):
                known = held if held is not None else await archive.paper(paper_id)
                if known is not None and version is not None:
                    known = known.model_copy(update={"version": version})
                body = await archive.pdf(known) if known is not None else None
        except (ArchiveError, TimeoutError):  # unreachable, slow, no known version, a broken file
            body = None
        if body is not None:
            name = paper_id.replace("/", "_")
            return Response(
                body,
                media_type="application/pdf",
                headers={"Content-Disposition": f'inline; filename="{name}.pdf"'},
            )
    pinned = f"v{version}" if version is not None else ""
    return RedirectResponse(f"https://arxiv.org/pdf/{paper_id}{pinned}", status_code=307)


@router.get(
    "/papers/{paper_id:path}",
    responses={
        **NOT_FOUND,
        503: {"description": "The archive, asked for a paper litwatch lacks, did not answer"},
    },
)
async def paper(paper_id: str, request: Request, db: Db, access: Access) -> s.Paper:
    """The paper's page; for a paper litwatch has not fetched, the archive's record of it."""
    st = request.app.state
    try:
        found = await paper_page(
            db,
            paper_id,
            st.archive,
            st.integrations,
            jobs_run=st.config.schedule.enabled,
            finds_links=integrations_api.link_finder(st) is not None,
        )
    except ArchiveDownError as exc:
        raise HTTPException(status_code=503, detail=ARCHIVE_DOWN) from exc
    if found is None:
        raise HTTPException(status_code=404, detail="no such paper")
    if access == "read":
        # Deep can see which work failed, but only the owner may inspect its errors.
        for item in (
            *found.states,
            found.card_pass,
            found.process,
            found.link_answer,
            found.owner_find,
            found.open_find,
        ):
            if item is not None:
                item.error = None
    return found


class ArchiveDownError(Exception):
    """The archive, asked for a paper litwatch lacks, did not answer within
    `ARCHIVE_PAGE_BUDGET`: this says nothing of the paper."""


async def paper_page(
    db: DatabaseGate,
    paper_id: str,
    archive: ArchiveClient | None,
    integrations: list[Integration],
    *,
    jobs_run: bool = False,
    finds_links: bool = False,
) -> s.Paper | None:
    """The paper's page, as /api and /mcp both show it; for a paper litwatch has not fetched,
    the archive's record of it (`unfetched`), asked once the unit has closed; None when neither
    has it. `jobs_run`: a jobs worker runs (`[schedule] enabled`), so Process can queue a job;
    `finds_links`: finds of release links run (`integrations.link_finder`). Raises
    `ArchiveDownError`."""
    async with db.read("paper page") as unit:
        found = await _stored_page(unit, paper_id, integrations, jobs_run, finds_links)
    if found is not None:
        return found
    return await unfetched(archive, paper_id, integrations, finds_links=finds_links)


async def _stored_page(
    c: ReadUnit,
    paper_id: str,
    integrations: list[Integration],
    jobs_run: bool,
    finds_links: bool,
) -> s.Paper | None:
    """The page of a paper litwatch holds, read in one snapshot, so the Process job and the
    paper agree and the page polls until it shows the job's results; None when it holds none."""
    job = await jobs_store.process_of(c, paper_id)
    found = await reading.paper(c, paper_id)
    if found is None:
        return None
    tree = await taxonomy_store.load(c)
    looks = _looks(tree)
    weight = Weight(found["weight"]) if found["weight"] else None
    standings = _standings(tree, _members(tree, found["memberships"]), found["grades"], weight)
    rail = _rail(tree, looks, found, standings)
    states = (
        [
            s.OpenState(
                kind=kind,
                revision=found["revision"],
                error=f["last_error"],
                refused=f["stopped_by_refusal"],
            )
            for f in found["failures"]
            for step, kind in (
                ("classification", "awaiting_classification"),
                ("analysis", "analysis_stopped"),
            )
            if f["step"] == step and f["failed_runs"] >= FAILED_RUNS
        ]
        + [
            s.OpenState(
                kind=t.state,
                revision=found["revision"],
                topic=t.topic.slug,
                error=failed["last_error"] if failed else None,
                refused=bool(failed and failed["stopped_by_refusal"]),
            )
            for t in rail
            if t.state in ("split", "escalated", "one_lab", "ungraded")
            for failed in [
                next((f for f in found["failures"] if f["topic"] == t.topic.slug), None)
                if t.state == "ungraded"
                else None
            ]
        ]
        + [
            s.OpenState(
                kind="awaiting_text"
                if f["state"] != "failed"
                else "card_failed"
                if f["kind"] == "deep"
                else "fulltext_failed",
                revision=found["revision"],
                error=f["last_error"],
                refused=f["refused"],
                pass_id=f["id"],
            )
            for f in found["stuck_passes"]
        ]
    )
    published = await publications_store.get(c, paper_id)
    card, card_pass, card_requestable = await integrations_api.card(c, paper_id, integrations)
    release = await integrations_api.release_links(
        c, paper_id, finds=finds_links, processed=not found["dropped"]
    )
    unattached = next((r for r in found["reactions"] if r["topic"] is None), None)
    waits = any(f["failed_runs"] >= FAILED_RUNS for f in found["failures"])  # on the owner
    return s.Paper(
        **{
            k: found[k]
            for k in ("id", "title", "authors", "abstract", "published", "updated", "version")
        },
        versions=[
            s.Version(version=v["version"], date=v.get("date"))
            for v in found["version_history"] or []
            if v.get("version")
        ],
        revision=found["revision"],
        arxiv_url=f"https://arxiv.org/abs/{paper_id}",
        pdf_url=f"/api/papers/{paper_id}/pdf",
        source_url=f"https://arxiv.org/e-print/{paper_id}",
        in_collection=found["in_collection"],
        next_run=found["next_run"],
        withdrawn=s.Withdrawn(at=found["withdrawn_at"], reason=found["comments"])
        if found["withdrawn_at"]
        else None,
        rarity=found["rarity"],
        badges=_badges(looks, standings),
        gist=s.Gist(text=found["gist"], source=found["gist_source"]) if found["gist"] else None,
        brief=s.Brief(**found["brief"]) if found["brief"] else None,
        text_pass=s.TextPass(**found["text_pass"]) if found["text_pass"] else None,
        weight=s.WeightState(
            weight=weight, reason=found["weight_reason"], source=found["weight_source"]
        )
        if weight
        else None,
        facets=_facets(found),
        saved=found["saved"],
        hand=found["hand"],
        topics=rail,
        reaction=s.ReactionState(**unattached) if unattached else None,
        classification=_classification(tree, found),
        states=states,
        history=await _history(c, looks, found["history"]),
        publication=published["record"] if published else None,
        publication_by_owner=bool(published and published["by_owner"]),
        card=card,
        card_pass=card_pass,
        card_requestable=card_requestable and not found["dropped"],
        **release,
        process=s.ProcessJob(
            id=job["id"],
            state=job["state"],
            error=job["error"],
            again=job["state"] == "failed" and not waits,
        )
        if job
        else None,
        process_now=jobs_run
        and tree is not None
        and not found["in_collection"]
        and found["next_run"]
        and not waits,
    )


async def unfetched(
    archive: ArchiveClient | None,
    paper_id: str,
    integrations: list[Integration],
    *,
    finds_links: bool = False,
) -> s.Paper | None:
    """An archive paper litwatch has not fetched: its metadata, Process, Deep read and Find
    links (each fetches it first) and Report as a miss. None without an archive or when the
    archive lacks it; `ArchiveDownError` when the archive cannot answer within
    `ARCHIVE_PAGE_BUDGET`."""
    try:
        async with asyncio.timeout(ARCHIVE_PAGE_BUDGET):
            found = await archive.paper(paper_id) if archive is not None else None
    except (ArchiveError, TimeoutError) as exc:
        raise ArchiveDownError from exc
    if found is None:
        return None
    at = withdrawn_at(found)
    return s.Paper(
        **found.model_dump(include={"id", "title", "authors", "abstract", "published", "updated"}),
        version=found.version,
        versions=[
            s.Version(version=v["version"], date=v.get("date"))
            for v in found.version_history
            if v.get("version")
        ],
        arxiv_url=f"https://arxiv.org/abs/{found.id}",
        pdf_url=f"/api/papers/{found.id}/pdf",
        source_url=f"https://arxiv.org/e-print/{found.id}",
        in_collection=False,
        stored=False,
        withdrawn=s.Withdrawn(at=at, reason=found.comments) if at else None,
        topics=[],
        # A withdrawn paper gets no card (the request would fetch it, then refuse it).
        card_requestable=at is None and integrations_api.answers_card_requests(integrations),
        links_findable=at is None and finds_links,
    )


# The sources that put a paper in a class on a page; the others are for grading only.
SHOWN = (Source.CLASSIFIER, Source.OWNER, Source.MISS)


def _members(tree: Taxonomy | None, rows: list[dict[str, Any]]) -> set[str]:
    """The current tree's classes a standing membership puts the paper in."""
    found = [Membership(slug=m["class"], source=m["source"], member=m["member"]) for m in rows]
    classes = {c.slug for c in tree.classes} if tree else set()
    return {m.slug for m in standing(found) if m.source in SHOWN and m.slug in classes}


def _asks_word(v: dict[str, Any]) -> bool:
    """`verdicts.ASKS_WORD` on a current verdict's row."""
    return v["split"] or (v["one_lab"] and v["fit"] in ("central", "related"))


def _rail(
    tree: Taxonomy | None,
    looks: dict[str, s.Badge],
    found: dict[str, Any],
    standings: dict[str, PageStanding],
) -> list[s.PaperTopic]:
    """The topics of the paper's badges (`_standings`), and the shown topics it has a label,
    thumb, miss or failed grading on, in the fixed order."""
    if tree is None:
        return []
    fits = {g["topic"]: g["fit"] for g in found["grades"]}
    verdicts = {v["topic"]: v for v in found["verdicts"]}
    labels = {x["topic"]: x for x in found["labels"]}
    reactions = {r["topic"]: r for r in found["reactions"] if r["topic"]}
    missed = {m["topic"] for m in found["misses"]}
    failed = {f["topic"]: f for f in found["failures"] if f["step"] == "grading"}
    involved = set(standings) | set(failed) | set(labels) | set(reactions) | missed
    rail = []
    for slug, look in looks.items():
        if slug not in involved:
            continue
        topic = tree.topic(slug)
        shows = standings.get(slug)
        v, label, thumb = verdicts.get(slug), labels.get(slug), reactions.get(slug)
        said = whose_word(
            Label(paper_id=found["id"], **label) if label else None,
            Reaction(paper_id=found["id"], **thumb) if thumb else None,
            v["fit"] if v else None,
            focus=topic.depth == Depth.FOCUS,
        )
        state = None
        if slug in failed and failed[slug]["failed_runs"] >= FAILED_RUNS:
            state = "ungraded"
        elif v and _asks_word(v) and not label:
            state = "escalated" if v["escalated"] else "split" if v["split"] else "one_lab"
        elif slug in failed:
            state = "grading_again"
        rail.append(
            s.PaperTopic(
                topic=look,
                fit=fits.get(slug),
                grade=shows.grade if shows else None,
                rarity=shows.rarity if shows else None,
                via=shows.via if shows else None,
                verdict=s.CurrentVerdict(**v) if v else None,
                word=said[0] if said else None,
                word_from=said[1] if said else None,
                label=s.LabelState(**label) if label else None,
                reaction=s.ReactionState(**thumb) if thumb else None,
                missed=slug in missed,
                state=state,
            )
        )
    return rail


def _classification(tree: Taxonomy | None, found: dict[str, Any]) -> s.Classification | None:
    c = found["classification"]
    if c is None or tree is None:
        return None
    members = _members(tree, found["memberships"])
    by_class: dict[str, list[s.ClassSource]] = {}
    for m in found["memberships"]:
        if m["class"] in {k.slug for k in tree.classes}:
            by_class.setdefault(m["class"], []).append(
                s.ClassSource(source=m["source"], member=m["member"], probability=m["probability"])
            )
    order = [k.slug for k in tree.classes]
    return s.Classification(
        primary=c["primary_class"],
        primary_name=c["primary_name"],
        model=c["model"],
        at=c["classified_at"],
        paper_revision=c["paper_revision"],
        classes=[
            s.PaperClass(
                slug=slug,
                name=tree.get(slug).name,
                path=[tree.get(a).name for a in reversed([slug, *tree.ancestors(slug)])],
                member=slug in members,
                sources=by_class[slug],
            )
            for slug in sorted(by_class, key=order.index)
        ],
    )


async def _history(
    c: ReadUnit, looks: dict[str, s.Badge], rows: list[dict[str, Any]]
) -> list[s.HistoryItem]:
    names = await reading.class_names(c, list({r["topic"] for r in rows if r["topic"]}))
    return [
        s.HistoryItem(
            **r,
            name=names.get(r["topic"]),
            followed=r["what"] != "classified" and r["topic"] in looks,
        )
        for r in rows
    ]


@router.put(
    "/papers/{paper_id:path}/publication",
    responses={
        404: {"description": "No such paper, or DBLP has no such record"},
        502: {"description": "DBLP did not answer"},
    },
)
async def set_publication(
    paper_id: str, body: s.PublicationIn, request: Request, db: Db
) -> Publication | None:
    """The owner names the published version by DBLP key or DOI, or says there is none.
    A lookup never overwrites it. A DOI DBLP does not know is kept with the arXiv entry."""
    async with db.read("publication: paper") as unit:
        await _known(unit, paper_id)
    source = request.app.state.publications
    record = None
    try:
        if body.dblp_key:
            record = await source.record(body.dblp_key)
            if record is None:
                raise HTTPException(status_code=404, detail="DBLP has no such record")
        elif body.doi:
            record = await source.by_doi(body.doi) or Publication(doi=dblp.clean_doi(body.doi))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SourceError as exc:
        raise HTTPException(status_code=502, detail=diagnostic(str(exc))) from exc
    await lookups.store_record(db, paper_id, record, by_owner=True)
    return record


def _cited(row: Any) -> Cited:
    published = row["published"]
    return Cited(
        id=row["id"],
        title=row["title"],
        authors=list(row["authors"] or []),
        year=published.year if published else None,
        primary_category=row.get("primary_category"),
    )


async def _bibtex(c: ReadUnit, ids: list[str], outside: list[Cited] | None = None) -> str:
    """Entries from the stored published records, arXiv ones for the rest, then `outside`
    hits as they are, all keyed in one namespace so no two entries share a key. Never
    waits on a lookup (decision 25)."""
    held = [_cited(r) for r in await papers_store.cited(c, ids)]
    return entries([*held, *(outside or [])], await publications_store.found(c, ids))


async def _matching(c: ReadUnit, query: s.PaperQuery) -> list[str]:
    """Every collection paper a Papers filter matches, in its order; none when it asks for
    the papers outside the collection."""
    if query.source == "outside":
        return []
    tree = await taxonomy_store.load(c)
    _topics_known(tree, query.topic)
    listed = await reading.papers(c, tree, _query(query), limit=None, ids_only=True)
    return [r["id"] for r in listed.rows]


@router.post("/bibtex", response_class=PlainTextResponse, responses=NOT_FOUND)
async def bibtex_selection(body: s.BibtexIn, request: Request, db: Db) -> str:
    """BibTeX for chosen papers. One paper is looked up first, so a copied entry cites the
    published version as soon as DBLP has it; several use what is stored. `cited` are
    papers a search provider found outside the collection: they get arXiv entries from
    what the hit carries, with no fetch, no lookup and nothing written."""
    if len(body.ids) == 1 and not body.cited and body.filter is None:
        async with db.read("bibtex: paper") as unit:
            held = await papers_store.get(unit, body.ids[0])
        if held:
            await lookups.for_copy(db, request.app.state.publications, body.ids[0])
    async with db.read("bibtex") as unit:
        ids = list(body.ids)
        if body.filter is not None:
            ids += [i for i in await _matching(unit, body.filter) if i not in ids]
        # The band's hits as the list showed them: none under a filter that leaves the band out.
        cited = body.cited if body.filter is None or _shows_outside(body.filter) else []
        outside = [
            Cited(id=h.id, title=h.title, authors=list(h.authors), year=h.year)
            for h in cited
            if h.id not in ids
        ]
        return await _bibtex(unit, ids, outside)


# -- topics ----------------------------------------------------------------------------------------


# A digest strip's length: the daily digests of a Focus or Area topic, the weekly of a Field's.
STRIP = {DigestPeriod.DAY: 15, DigestPeriod.WEEK: 8}


async def _strips(c: ReadUnit, topics: list[Topic]) -> dict[str, list[Any]]:
    """Each topic's digest strip, oldest first."""
    found: dict[str, list[Any]] = {t.slug: [] for t in topics}
    for period, limit in STRIP.items():
        slugs = [t.slug for t in topics if (t.depth in DAILY) == (period == DigestPeriod.DAY)]
        for r in await digests_store.strips(c, slugs, period, limit):
            found[r["topic"]].append(s.StripDigest(**r))
    return found


def _head(tree: Taxonomy, topic: Topic, strip: list[Any]) -> dict[str, Any]:
    return _looks(tree)[topic.slug].model_dump() | {
        "status": topic.status,
        "subject": topic.subject,
        "strip": strip,
    }


@router.get("/topics")
async def topics(db: Db) -> list[s.TopicGroup]:
    """The Topics tab: the shown topics grouped Focus, Area, Field, each in the owner's order."""
    async with db.read("topics") as unit:
        tree = await taxonomy_store.load(unit)
        cards = await reading.topic_cards(unit, tree) if tree else {}
        shown = tree.shown() if tree else []
        strips = await _strips(unit, shown)
    return [
        s.TopicGroup(
            depth=depth,
            topics=[
                s.TopicCard(
                    **_head(tree, t, strips[t.slug]),
                    papers=cards[t.slug]["papers"],
                    saved=cards[t.slug]["saved"],
                    counts=s.RarityCounts(**cards[t.slug]["rarities"]),
                    newest_must_read=cards[t.slug]["newest"],
                )
                for t in shown
                if t.depth == depth
            ],
        )
        for depth in Depth
    ]


@router.get("/topics/{slug}", responses=NOT_FOUND)
async def topic(slug: str, db: Db, params: Annotated[s.TopicPapersIn, Query()]) -> s.TopicPage:
    """A topic's page: its papers (its subtree's), each as the topic shows it, rarest first."""
    async with db.read("topic page") as unit:
        _, found = await _topic(unit, slug)
        tree = await taxonomy_store.load(unit)
        listed = await reading.topic_papers(
            unit, tree, slug, _query(params), limit=params.limit, offset=params.offset
        )
        strip = (await _strips(unit, [found]))[found.slug]
    looks = _looks(tree)
    return s.TopicPage(
        topic=s.TopicHead(**_head(tree, found, strip)),
        rows=[_row(tree, looks, r, s.TopicRow) for r in listed.rows],
        total=listed.total,
        counts=s.RarityCounts(**listed.rarities),
        grades=s.GradeCounts(**listed.grades),
    )


# -- the owner's word ------------------------------------------------------------------------------


def _ack(settled: Settled, said: str | None = None) -> s.Ack:
    """What changed; `said` for a toast, with what it did to the library: only a miss report,
    which saves the paper, moves it without the toggle."""
    if said and settled.saved and not settled.was_saved:
        said += "; it joins the library"
    return s.Ack(
        message=said,
        saved=settled.saved,
        grades={topic: after for topic, (_, after) in settled.grades.items()},
    )


def _speaks(topic: Topic | None, reason: ReactionReason | None) -> bool:
    """Whether a thumb is the owner's word: a word-carrying reason on a Focus topic."""
    return topic is not None and topic.depth == Depth.FOCUS and reason in REACTION_WORDS


# Each action below is a change of the paper (`word.change`): it checks the topic and the paper
# in the change's unit, under the paper's lock, after the taxonomy's, shared, then writes, and
# the paper is settled in the same unit: a topic edited meanwhile cannot take a write, or a
# message, it no longer qualifies for.


def _owners(
    db: DatabaseGate, rules: Rules, paper_id: str, name: str
) -> AbstractAsyncContextManager[word.Change]:
    """The owner's change of the paper, in a unit named `name`."""
    return word.change(db, paper_id, cause=Cause.OWNER, rules=rules, name=name)


@router.put("/reactions/{paper_id:path}", responses=NOT_FOUND)
async def react(paper_id: str, body: s.ReactionIn, db: Db, rules: Rules) -> s.Ack:
    """A thumb for the topic of the surface it was given on, replacing the one there. Wrong
    topic and great find on a Focus topic are the owner's word, and say so."""
    try:
        reaction = Reaction(
            paper_id=paper_id, topic=body.topic, value=body.value, reason=body.reason
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with _owners(db, rules, paper_id, "react") as change:
        await _known(change.unit, paper_id)
        name, topic = await _topic(change.unit, body.topic) if body.topic else (None, None)
        await word.react(change.unit, reaction)
    settled = change.settled[paper_id]
    if not _speaks(topic, body.reason):
        return _ack(settled)
    if body.reason == ReactionReason.WRONG_TOPIC:
        return _ack(settled, f"Marked not on {name}")
    return _ack(settled, f"Marked on {name}")


@router.delete("/reactions/{paper_id:path}")
async def unreact(paper_id: str, db: Db, rules: Rules, topic: str | None = None) -> s.Ack:
    """Clear a thumb: it takes back its own word and nothing else. A thumb on a topic no longer
    shown can be cleared too; it carried no word, so nothing is said."""
    async with _owners(db, rules, paper_id, "clear reaction") as change:
        thumbs = await word_store.reactions_for(change.unit, paper_id)
        thumb = next((r for r in thumbs if r.topic == topic), None)
        shown = await _shown(change.unit, topic) if thumb and topic else None
        await word.unreact(change.unit, paper_id, topic)
    settled = change.settled[paper_id]
    if shown and _speaks(shown[1], thumb.reason):
        return _ack(settled, f"Mark on {shown[0]} taken back")
    return _ack(settled)


@router.put("/library/{paper_id:path}", responses=NOT_FOUND)
async def save(paper_id: str, body: s.SaveIn, db: Db, rules: Rules) -> s.Ack:
    """Save or unsave by hand; the newest use outranks every other reason."""
    async with _owners(db, rules, paper_id, "save") as change:
        await _known(change.unit, paper_id)
        await word.toggle(change.unit, paper_id, Hand.SAVE if body.saved else Hand.UNSAVE)
    return _ack(change.settled[paper_id])


@router.put("/labels/{topic}/{paper_id:path}", responses=NOT_FOUND)
async def label(topic: str, paper_id: str, body: s.LabelIn, db: Db, rules: Rules) -> s.Ack:
    """The Fit control on a paper's page: the owner's own word on any shown topic (origin
    `reader`). Unsure is stored and counts nowhere."""
    given = Label(paper_id=paper_id, topic=topic, value=body.value, origin=LabelOrigin.READER)
    async with _owners(db, rules, paper_id, "label") as change:
        await _topic(change.unit, topic)
        await _known(change.unit, paper_id)
        await word.label(change.unit, given)
    return _ack(change.settled[paper_id])


@router.delete("/labels/{topic}/{paper_id:path}")
async def unlabel(topic: str, paper_id: str, db: Db, rules: Rules) -> s.Ack:
    """Tapping the filled segment: the label goes, and the verdict's Fit stands again."""
    async with _owners(db, rules, paper_id, "clear label") as change:
        await word.unlabel(change.unit, paper_id, topic)
    return _ack(change.settled[paper_id])


@router.post(
    "/misses", responses={**NOT_FOUND, 409: {"description": "Not a Focus topic"}, **ARXIV_SILENT}
)
async def report_miss(body: s.MissIn, db: Db, rules: Rules) -> s.Ack:
    """File a miss for a Focus topic: the owner's word, at once, and the paper saved. A paper
    litwatch lacks is fetched first, as Process fetches it, with no transaction open, and
    stored in the report's own, so a refused report stores nothing."""
    try:
        paper_id, fetched = await misses.resolve(db, body.paper_id)
    except misses.NotFoundError as exc:
        raise HTTPException(status_code=404, detail="no such paper") from exc
    except NoAnswerError as exc:
        raise HTTPException(status_code=503, detail=misses.SILENT) from exc
    async with _owners(db, rules, paper_id, "report miss") as change:
        name, topic = await _topic(change.unit, body.topic)
        if topic.depth != Depth.FOCUS:
            raise HTTPException(status_code=409, detail="not a Focus topic")
        await misses.keep(change.unit, paper_id, fetched, rules)
        _, new = await misses.report(change.unit, paper_id, body.topic, body.fit)
    settled = change.settled[paper_id]
    if not new:
        return _ack(settled, f"Already reported as missed for {name}")
    return _ack(settled, f"Reported as missed for {name}")


# -- the session -----------------------------------------------------------------------------------

session = APIRouter(prefix="/api")


@session.post("/session", status_code=204, responses={401: {"description": "Wrong token"}})
async def sign_in(body: s.SessionIn, request: Request, response: Response) -> None:
    """Exchange the token for the cookie the web app then rides on."""
    if not token_ok(request, body.token):
        raise HTTPException(status_code=401, detail="wrong token")
    set_token_cookie(request, response, body.token)
