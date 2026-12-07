"""The taxonomy as YAML: the seed shipped with the package (`taxonomy.yaml`, built from
docs/specs/v1/taxonomy.md), and the format `litwatch taxonomy import` and `export` use. The
taxonomy lives in the database; these files are how it travels."""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from litwatch.core.taxonomy import Taxonomy, TaxonomyClass

TAXONOMY = "taxonomy.yaml"


def taxonomy(path: Path | None = None) -> Taxonomy:
    """The taxonomy in `path`, or the seed shipped with the package. Fails with every problem."""
    text = (
        path.read_text()
        if path
        else resources.files("litwatch.seeds").joinpath(TAXONOMY).read_text()
    )
    return taxonomy_from_text(text)


def taxonomy_from_text(text: str) -> Taxonomy:
    """The taxonomy a YAML text holds: the CLI's import and the API's read it so. ValueError for
    a key given twice in one mapping (YAML would keep the last silently: a second `classes`
    would retire the first's), as for any other problem; yaml.YAMLError for text that is not
    YAML."""
    return taxonomy_from_spec(yaml.load(text, Loader=_Unique) or {})  # noqa: S506 (safe loader)


MERGE = "tag:yaml.org,2002:merge"


class _Unique(yaml.SafeLoader):
    """The safe loader, refusing a key given twice in one mapping, or in a mapping merged into
    one (`<<: *defaults`); a key given beside a merge overrides the merged one, as YAML has it."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self._once(node)
        return super().construct_mapping(node, deep=deep)

    def _once(self, node: yaml.MappingNode) -> None:
        seen: set[Any] = set()
        for key_node, value_node in node.value:
            if key_node.tag == MERGE:
                one = not isinstance(value_node, yaml.SequenceNode)
                merged = [value_node] if one else value_node.value
                for operand in merged:
                    if isinstance(operand, yaml.MappingNode):
                        self._once(operand)
                continue
            key = self.construct_object(key_node)
            if key in seen:
                line = key_node.start_mark.line + 1
                raise ValueError(f"the key {key!r} is given twice (line {line})")
            seen.add(key)


def _list(value: Any, what: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"`{what}` is a list")
    return value


def taxonomy_from_spec(raw: dict[str, Any]) -> Taxonomy:
    """Nested classes (`children`) flattened parents first; a followed class takes its topic's
    subject as its description and may not carry one of its own."""
    if not isinstance(raw, dict):
        raise ValueError("a taxonomy is a mapping with `classes` and `topics`")
    if unknown := sorted(set(raw) - {"classes", "topics"}):
        raise ValueError(f"unknown taxonomy keys {unknown}; expected `classes` and `topics`")
    # Entries of the wrong shape are passed on as they are, for validation to report.
    topics = _list(raw.get("topics"), "topics")
    subjects = {t.get("class"): t.get("subject") for t in topics if isinstance(t, dict)}
    classes: list[Any] = []

    def walk(nodes: list[Any], parent: str | None) -> None:
        for node in nodes:
            if not isinstance(node, dict):
                classes.append(node)
                continue
            spec = {k: v for k, v in node.items() if k != "children"}
            if spec.get("slug") in subjects:
                if "description" in spec:
                    raise ValueError(
                        f"class {spec['slug']!r} is followed; its description is its topic's "
                        "subject"
                    )
                spec["description"] = subjects[spec["slug"]]
            classes.append({**spec, "parent": parent})
            walk(_list(node.get("children"), "children"), spec.get("slug"))

    walk(_list(raw.get("classes"), "classes"), None)
    return Taxonomy.model_validate({"classes": classes, "topics": topics})


def dump_taxonomy(tree: Taxonomy) -> str:
    """The inverse of `taxonomy_from_spec`."""
    followed = {t.slug for t in tree.topics}

    def node(c: TaxonomyClass) -> dict[str, Any]:
        spec: dict[str, Any] = {"slug": c.slug, "name": c.name}
        if c.slug not in followed:
            spec["description"] = c.description
        if c.threshold is not None:
            spec["threshold"] = c.threshold
        if children := tree.children(c.slug):
            spec["children"] = [node(child) for child in children]
        return spec

    topics = [
        t.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_defaults=True)
        for t in tree.topics
    ]
    spec = {"classes": [node(c) for c in tree.children(None)], "topics": topics}
    return yaml.safe_dump(spec, sort_keys=False, allow_unicode=True, width=96)
