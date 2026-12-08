"""Classification (docs/specs/v1/pipeline.md, section 2): one decision request per paper, built
from the tree, read back as class probabilities and a primary class, and turned into direct
memberships with their sources. `classify` asks and writes nothing; `record` stores what it found.
The comparison of classifiers (`litwatch eval classify`) uses the same request."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any

from litwatch import events
from litwatch.concurrency import bounded
from litwatch.core import Paper
from litwatch.core.classification import (
    CHOSEN,
    Classified,
    Membership,
    Source,
    Thresholds,
    keyword,
    memberships,
    rules_version,
    standing,
)
from litwatch.core.taxonomy import Taxonomy
from litwatch.gates.database import WriteUnit
from litwatch.llm import CallError, Gateway, Usage
from litwatch.llm.decisions import Decision
from litwatch.llm.types import Choice, DecisionRequest, Predicate, Question
from litwatch.store import classifications as store
from litwatch.store import failures, outbox
from litwatch.store import papers as papers_store

ROLE = "classify"
# Not a possible class slug (slugs have no underscore), so it never names a yes/no question.
PRIMARY = "primary_class"
OWNER = "owner"  # the model of a classification by hand


def questions(tree: Taxonomy) -> tuple[Question, ...]:
    """A yes/no question per class and one choice of the primary class, offered by name:
    decision models choose by an option's name more than by its definition."""
    per_class = tuple(
        Predicate(c.slug, f"Does this arXiv paper belong to {c.name}: {c.description}")
        for c in tree.classes
    )
    primary = Choice(
        PRIMARY,
        "Which one class does this arXiv paper belong to most? Judge by its main contribution, "
        "not by every subject it mentions. Choose the most specific class that fits; choose a "
        "parent only when none of its children fits.",
        tuple((c.name, c.description) for c in tree.classes),
    )
    return (*per_class, primary)


def request(tree: Taxonomy, title: str, abstract: str) -> DecisionRequest:
    return DecisionRequest(f"Title: {title}\n\nAbstract: {abstract}", questions(tree))


def classified(tree: Taxonomy, decision: Decision) -> Classified:
    """The decision in class slugs. The gateway has checked that the choice is an option, so
    it names a class of this tree."""
    by_name = {c.name: c.slug for c in tree.classes}
    return Classified(
        probabilities=decision.probabilities,
        primary=by_name[decision.choices[PRIMARY].option],
    )


@dataclass
class Classification:
    """One paper's classification under one tree, or why there is none."""

    paper: Paper
    taxonomy_revision: str  # `Taxonomy.classes_version` of the tree it was asked under
    versions: dict[str, str]  # class slug -> its version in that tree
    rules: str | None = None  # the rules its memberships are derived under (`rules_version`)
    classified: Classified | None = None
    memberships: list[Membership] = field(default_factory=list)
    response: dict[str, Any] | None = None  # the decision as the model gave it
    model: str | None = None
    usage: Usage | None = None
    error: str | None = None
    # The model answered and the answer could not be used: a failed run toward awaiting
    # classification. Any other error (a timeout, a provider down) is retried without counting.
    unusable: bool = False
    refused: bool = False  # the classifier refused: its role has no other model, so it stops
    failed_runs: int = 0  # its failed runs in a row as it was selected, which its failure follows
    # Set by `record` when another try's failure from the same runs was recorded first: this
    # failure stands, recorded once (the nightly's judging evidence still counts it, D8).
    duplicate: bool = False


async def _one(
    paper: Paper, tree: Taxonomy, gateway: Gateway, thresholds: Thresholds, failed_runs: int
) -> Classification:
    found = Classification(
        paper, tree.classes_version, {c.slug: c.version for c in tree.classes},
        rules_version(tree.topics, thresholds), failed_runs=failed_runs,
    )  # fmt: skip
    try:
        answer = await gateway.decide(
            ROLE, request(tree, paper.title, paper.abstract), paper_id=paper.id
        )
    except CallError as exc:
        # Every question answered, every probability in [0, 1], the choice a class of the tree:
        # anything less is a failed call (pipeline.md, section 2).
        found.error, found.usage, found.unusable = str(exc), exc.usage, exc.unusable
        found.refused = exc.kind == "refused"
        return found
    found.classified = classified(tree, answer.value)
    found.memberships = memberships(tree, found.classified, paper.title, paper.abstract, thresholds)
    found.response = answer.value.model_dump(mode="json")
    found.model, found.usage = answer.model, answer.usage
    return found


def classify(
    papers: list[Paper],
    tree: Taxonomy,
    gateway: Gateway,
    thresholds: Thresholds = CHOSEN,
    concurrency: int = 16,
    *,
    failed_runs: Mapping[str, int] | None = None,
) -> AbstractAsyncContextManager[AsyncIterator[Classification]]:
    """Ask the `classify` role about each paper, giving results as they arrive, held with
    `async with` (`concurrency.bounded`: leaving it stops every call). Writes nothing. A paper
    whose call fails is given with its error and stops nothing else; with its `failed_runs` as
    selected (none when not given), which its failure is recorded against (`record`)."""
    runs = failed_runs or {}
    return bounded(
        papers,
        lambda p: _one(p, tree, gateway, thresholds, runs.get(p.id, 0)),
        gateway.width(concurrency),
    )


async def _announce(unit: WriteUnit, paper: Paper, primary: str, by_owner: bool) -> None:
    """`paper.classified`, with the classes the paper is a direct member of now that it is
    recorded, the owner's labels applied."""
    classes = sorted({m.slug for m in standing(await store.memberships(unit, paper.id))})
    await outbox.emit(
        unit,
        events.PAPER_CLASSIFIED,
        paper.id,
        revision=paper.revision,
        primary=primary,
        classes=classes,
        by_owner=by_owner,
    )


async def record(unit: WriteUnit, c: Classification, *, versioned: bool = False) -> bool:
    """Store one paper's classification, or record its failure, in the unit of a change of the
    paper (`word.change`). Returns False when there was nothing to record: the paper's text
    changed meanwhile, it was dismissed, or another job's step classified it first (record
    once: the answer is dropped, its call perhaps paid twice): one on the paper's text, or
    `versioned`, a class re-run's, one under the tree it was asked under; or, for a failure,
    its failed runs moved since it was selected (`failures.moved`: another try's failure
    recorded meanwhile, so two tries begun on one count record one). A class re-run records no
    failure: its failures are the job's.

    The classifier's memberships replace the paper's earlier ones; the owner's class labels
    stay and outrank them (`core.classification.standing`). The change settles the paper:
    classified, it is in the collection and has a rarity, from its Weight alone until it is
    graded.
    """
    if not await papers_store.still_current(unit, c.paper):
        return False
    version = c.taxonomy_revision if versioned else None
    if await store.recorded(unit, c.paper.id, c.paper.revision, version):
        return False
    if c.error is not None or c.classified is None or c.model is None:
        if versioned:
            return False
        if await failures.moved(unit, c.paper, "classification", c.failed_runs):
            c.duplicate = True  # another try's failure was recorded meanwhile, from the same runs
            return False
        error = c.error or "no answer"
        await failures.failed(
            unit,
            c.paper,
            "classification",
            error,
            counts=c.unusable,
            refused=[ROLE] if c.refused else [],
            stops=c.refused,
        )
        return True
    primary = c.classified.primary
    await store.add(unit, c.paper, c.taxonomy_revision, primary, c.response, c.model, c.rules)
    await store.replace(unit, c.paper, c.memberships, c.versions)
    await failures.succeeded(unit, c.paper.id, "classification")
    await _announce(unit, c.paper, primary, by_owner=False)
    return True


async def rederive(
    unit: WriteUnit,
    paper: Paper,
    tree: Taxonomy,
    newest: dict[str, Any],
    thresholds: Thresholds = CHOSEN,
) -> None:
    """Derive the paper's machine memberships again from its newest classification (`newest`,
    a row of `store.classifications.newest`, under `tree`'s classes) under the rules now, no
    new call (a class re-run's, once the Focus topics, their keywords or the thresholds moved),
    and record the rules on it. The classifier's answer gives them all again; one with no
    answer (by hand) its keyword check alone, as `by_hand` made it. In the unit of a change of the
    paper (`word.change`), its text the classification's, which settles it."""
    if newest["response"] is None:
        hits = keyword(tree, paper.title, paper.abstract)
        found = [Membership(slug=f, source=Source.KEYWORD) for f in sorted(hits)]
        sources = [Source.KEYWORD.value]
    else:
        decided = classified(tree, Decision.model_validate(newest["response"]))
        found = memberships(tree, decided, paper.title, paper.abstract, thresholds)
        sources = store.MACHINE
    versions = {c.slug: c.version for c in tree.classes}
    await store.replace(unit, paper, found, versions, sources)
    await store.derived(unit, newest["id"], rules_version(tree.topics, thresholds))
    await _announce(unit, paper, newest["primary_class"], by_owner=newest["model"] == OWNER)


async def by_hand(
    unit: WriteUnit,
    paper: Paper,
    tree: Taxonomy,
    classes: list[str],
    primary: str | None = None,
) -> bool:
    """The owner classifies a paper: its classes, each an owner membership, and its primary
    class (the first named, unless given). The keyword check runs as usual. Raises ValueError
    for a class not in the tree. Returns False when the paper's text changed meanwhile, or it
    was dismissed. In the unit of a change of the paper (`word.change`), which settles it."""
    if not classes:
        raise ValueError("name at least one class")
    if unknown := sorted(set(classes) - {c.slug for c in tree.classes}):
        raise ValueError(f"not classes of the tree: {', '.join(unknown)}")
    primary = primary or classes[0]
    if primary not in classes:
        raise ValueError("the primary class must be one of the classes named")
    versions = {c.slug: c.version for c in tree.classes}
    hits = keyword(tree, paper.title, paper.abstract)
    if not await papers_store.still_current(unit, paper):
        return False
    await store.add(unit, paper, tree.classes_version, primary, None, OWNER)
    for slug in dict.fromkeys(classes):
        await store.put_owner(unit, paper, slug, True, versions[slug])
    found = [Membership(slug=f, source=Source.KEYWORD) for f in sorted(hits)]
    await store.replace(unit, paper, found, versions)
    await failures.succeeded(unit, paper.id, "classification")
    await _announce(unit, paper, primary, by_owner=True)
    return True
