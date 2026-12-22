"""L3 knowledge layer — queries the SCM knowledge graphs for the agent.

Two graphs, one query surface:
  - books graph (knowledge/scm-books/graph.json) — domain theory from SCM
    books (incl. supply-chain leadership / the CHAIN model), with chapter
    citations. Committed to the repo.
  - code graph (graphify-out/graph.json) — the codebase structure. Gitignored
    (regenerable), so it may be absent on a fresh clone — handled gracefully.

The agent uses this to ground decisions: define a concept, find which method
applies, cite the book/chapter, and (the bridge) jump from theory to the
function that implements it.

Pure read-only. Frozen dataclasses for results. Stdlib only.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import ChainMap
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .community_summaries import CommunitySummaryIndex
from .embeddings import EmbeddingIndex
from .scm_ontology import (
    ScmAssumption,
    ScmDiagnosis,
    ScmNarviBridge,
    ScmOntology,
    ScmTradeoff,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
BOOKS_GRAPH = _REPO_ROOT / "knowledge" / "scm-books" / "graph.json"
CODE_GRAPH = _REPO_ROOT / "graphify-out" / "graph.json"
SCM_ONTOLOGY = _REPO_ROOT / "knowledge" / "scm-books" / "scm_ontology.json"

_LOG = logging.getLogger("linchpin.knowledge")

# Sources that live in the books graph but are NOT external field literature -
# they are Kern's own documents. They stay queryable (they are legitimate
# internal knowledge), but they must never surface as a *citation* in a client
# deliverable: the whole grounding claim is "we cite the field's published
# sources", and citing ourselves next to Chopra & Meindl silently voids it.
# Filtered in one place - see ``ground_citations_detailed``, the single
# chokepoint every citation path funnels through.
# Matched on the basename of the node's ``source_file``.
_INTERNAL_SOURCES: frozenset[str] = frozenset({
    "KERN_ATLAS_SOMBREROS_SCM.md",
    "KERN_BRECHAS_DE_CAPACIDAD.md",
    "KERN_BRECHAS_DE_LANZAMIENTO.md",
})


def _is_internal_source(concept: "Concept") -> bool:
    """True if this node comes from one of Kern's own documents (never citable)."""
    src = (concept.source or "").replace("\\", "/").rsplit("/", 1)[-1]
    return src in _INTERNAL_SOURCES


def _is_citable(concept: "Concept") -> bool:
    """True if this node may be offered to a client as a citation.

    Two ways to fail, same consequence. The node can come from one of Kern's own
    documents (``_INTERNAL_SOURCES`` above), or it can name no source at all: the
    books graph also carries Kern's internal notes, and a node with no
    ``source_file`` renders - see ``ground_citations_detailed`` - as a citation
    whose provenance reads literally ``None`` ("Reminder: ... - None" shipped that
    way). A citation that cannot say where it comes from is not a citation, so the
    rule is on the field itself, not on a denylist of offending ids.
    """
    return bool((concept.source or "").strip()) and not _is_internal_source(concept)


# Directory names and filename shapes that mark a module as something other than
# an implementation. Three families, one rule: none of them is where a concept
# actually lives, so none may be offered to a client as the code behind it.
_NON_IMPL_DIRS: frozenset[str] = frozenset({
    "tests", "test", "testing",                        # verify a concept
    "examples", "example", "demos", "demo",            # illustrate a concept
    "samples", "sample",
    "scripts", "script",                               # one-off tooling around it
})
_NON_IMPL_PREFIXES: tuple[str, ...] = ("test_", "demo_", "example_", "sample_")
_NON_IMPL_SUFFIXES: tuple[str, ...] = (
    "_test.py", "_demo.py", "_example.py", "_sample.py",
)


def _is_non_implementation_path(source_file: str) -> bool:
    """True if this path is test, demo, example or script code, not an implementation.

    Three kinds of false claim this shuts off, all of them client-facing:
    a test module *verifies* a concept (``tests/test_pricing.py`` as the code
    behind "Competitive Reference Price"); a demo *illustrates* one for a
    prospect (``webapp/demo_lead_time_scan.py`` as "Replenishment Lead Time");
    and an ingest script is circular (``scripts/merge_khan_resilience.py`` as
    the code behind a Khan concept is the script that *read* that book).

    Matches one of ``_NON_IMPL_DIRS`` anywhere in the path, plus the filename
    conventions — pytest's (``test_*.py``, ``*_test.py``, ``conftest.py``) and
    the demo/example/sample prefixes and suffixes. Anchored on prefix and
    suffix, never a substring, so ``src/order_demo_history.py`` stays citable.
    """
    parts = (source_file or "").replace("\\", "/").split("/")
    name = parts[-1]
    return (
        any(part in _NON_IMPL_DIRS for part in parts[:-1])
        or name.startswith(_NON_IMPL_PREFIXES)
        or name.endswith(_NON_IMPL_SUFFIXES)
        or name == "conftest.py"
    )


def _is_code_implementation(node: dict) -> bool:
    """True if a code-graph node points at where a concept actually lives.

    The rule behind ``bridge().implementation``, which the CLI prints as "where
    it lives". Three ways out: no ``source_file`` (nowhere to send the reader),
    a ``document`` node (a spec or guide talks *about* the concept), or a test,
    demo, example or script path (``_is_non_implementation_path``). A docstring
    (``rationale``) node stays in: it carries the file and line of the function
    it documents, which is exactly where to look.
    """
    src = node.get("source_file") or ""
    return (
        bool(src)
        and node.get("file_type") != "document"
        and not _is_non_implementation_path(src)
    )


_TOKEN = re.compile(r"[a-z0-9]{3,}")


@dataclass(frozen=True)
class Concept:
    """A node in one of the knowledge graphs."""

    id: str
    label: str
    source: str | None
    location: str | None
    graph: str  # "books" | "code"
    qualified_id: str = ""  # raw graph node id, e.g. "knowledge::x" - see _bare_id


@dataclass(frozen=True)
class ConceptDetail:
    """A concept plus its rationale and directly connected neighbors."""

    concept: Concept
    rationale: str | None
    neighbors: tuple[tuple[str, str], ...]  # (relation, neighbor_label)


@dataclass(frozen=True)
class Bridge:
    """A term resolved on both sides: theory (books) and implementation (code)."""

    term: str
    theory: tuple[Concept, ...]
    implementation: tuple[Concept, ...]


@dataclass(frozen=True)
class MethodAdvice:
    """A demand/situation pattern mapped to a citable graph concept."""

    pattern: str
    concept: Concept
    rationale: str | None


@dataclass(frozen=True)
class GroundedCitation:
    """A ranked citation plus the graph node it actually resolved to.

    ``text`` is the display string ``ground_citations`` has always returned;
    ``node_id`` is the *qualified* graph node id (e.g. ``"knowledge::x"``, not
    the bare ``"x"``) that ``scm_agent.citation_gate`` verifies against the
    graph before a citation is allowed to reach a client deliverable.
    Deliberately qualified rather than bare: if two source graphs are ever
    merged such that the same bare slug names two different nodes (this has
    happened before - see PR #121), a bare id re-resolved later via
    ``_resolve_node``'s namespace-tolerant fallback could silently land on
    the WRONG node - grounding a citation against a graph node it was never
    actually ranked against. A qualified id always hits ``_resolve_node``'s
    exact-match branch, so this class of bug can't occur regardless of future
    bare-id collisions.
    """

    text: str
    node_id: str
    graph: str = "books"


@dataclass(frozen=True)
class OntologyContext:
    """Formal SCM ontology enrichment surfaced alongside L3 citations."""

    matched_concepts: tuple[tuple[str, str, str], ...]  # (qualified_id, label, scm_class)
    tradeoffs: tuple[tuple[str, ScmTradeoff], ...]  # (source_label, tradeoff)
    fragile_assumptions: tuple[tuple[str, ScmAssumption], ...]  # (source_label, assumption)
    narvi_warnings: tuple[tuple[str, ScmNarviBridge], ...]  # (source_label, bridge)

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched_concepts": [
                {"id": qid, "label": label, "scm_class": scm_class}
                for qid, label, scm_class in self.matched_concepts
            ],
            "tradeoffs": [
                {
                    "source": source_label,
                    "other_id": t.other_id,
                    "other_label": t.other_label,
                    "other_class": t.other_class,
                    "rationale": t.rationale,
                }
                for source_label, t in self.tradeoffs
            ],
            "fragile_assumptions": [
                {
                    "source": source_label,
                    "target_id": a.target_id,
                    "target_label": a.target_label,
                    "target_class": a.target_class,
                    "rationale": a.rationale,
                }
                for source_label, a in self.fragile_assumptions
            ],
            "narvi_warnings": [
                {
                    "source": source_label,
                    "relation": b.relation,
                    "narvi_id": b.narvi_id,
                    "rationale": b.rationale,
                }
                for source_label, b in self.narvi_warnings
            ],
        }


# Brief-token triggers -> graph concept id (method advisor for routing / grounding).
_METHOD_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("intermittent", "lumpy", "sporadic", "adi"), "crostons_method", "intermittent demand"),
    (("seasonal", "seasonality", "mstl", "holt", "winters"), "time_series_decomposition", "seasonal demand"),
    (("elasticity", "markdown", "price", "pricing"), "price_elasticity_of_demand", "pricing / elasticity"),
    (("safety", "stockout", "service", "level"), "safety_stock", "buffer / service level"),
    (("reorder", "rop", "review"), "reorder_point", "reorder policy"),
    (("ddmrp", "buffer", "decoupling"), "demand_driven_material_requirements_planning", "DDMRP buffers"),
    (("abc", "xyz", "pareto", "classification"), "abc_analysis", "ABC / XYZ classification"),
    (("sop", "aggregate", "planning"), "sales_and_operations_planning", "S&OP / IBP"),
    (("landed", "incoterm", "duty", "freight"), "landed_cost", "landed cost / TCO"),
    (("leadership", "chain", "collaborative"), "chain_model", "CHAIN leadership"),
    (("resilience", "risk", "disruption"), "supply_chain_resilience", "risk / resilience"),
    (("sustainab", "carbon", "circular"), "sustainable_procurement", "sustainable logistics"),
    (("hierarch", "reconciliation", "mint"), "temporal_hierarchy", "hierarchical reconciliation / MinT"),
    (("quantile", "pinball", "wspl"), "forecast_uncertainty_communication", "forecast uncertainty / quantiles"),
)

_MIN_INFERRED_CONFIDENCE = 0.75


def _tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))


# Function words that carry no domain meaning. ``_TOKEN`` already drops anything
# under three characters, so this only needs the 3+ ones, in both languages the
# graph is written in.
#
# Why a hand-written list and not IDF, which ``search`` uses: measured on this
# repo's graphs, neither IDF table separates function words from domain terms.
# In the code graph "they" and "just" both score 6.65, above "newsvendor" (5.70)
# and every other domain term; in the books graph "just" (4.20) ties "safety"
# and dwarfs "supply" (1.62). An IDF floor set high enough to cut "they" would
# cut "pricing", "demand" and "supply" first. Re-check before swapping this out.
_STOPWORDS: frozenset[str] = frozenset({
    # English
    "the", "and", "for", "with", "from", "that", "this", "not", "are", "was",
    "were", "been", "being", "has", "have", "had", "does", "did", "but", "its",
    "their", "them", "they", "you", "your", "our", "his", "her", "who", "how",
    "what", "when", "where", "why", "which", "while", "into", "over", "under",
    "than", "then", "each", "such", "only", "also", "must", "may", "should",
    "will", "can", "just", "more", "most", "some", "any", "all", "one", "two",
    "new", "out", "per", "via", "use", "about", "after", "before", "between",
    "through",
    # Spanish - the books graph carries Spanish concept labels too
    "del", "los", "las", "por", "con", "para", "que", "una", "como", "sobre",
    "entre", "desde", "hasta", "este", "esta", "son", "mas", "sus",
})


def _content_tokens(tokens: set[str]) -> set[str]:
    """Drop function words, leaving only tokens that carry domain meaning."""
    return tokens - _STOPWORDS


# Acronyms the CODE writes where a query writes the words: acronym -> the ways a
# query spells it (first one canonical, the phrase in words). Read by ``_rank``
# on graph="code" only, so by ``search(graph="code")`` and by ``bridge``'s code
# side, and by ``implements``, which reads the books concept as the query.
#
# A row earns its place by a measured miss, not by being an SCM acronym. On
# 2026-09-23 "sales and operations planning" ranked src/scheduling.py first and
# the first S&OP node 14th: the S&OP modules carry "sop" in their ids, but
# their docstrings write "S&OP", which ``_TOKEN`` reads as nothing (so "S&OP"
# typed as such found no code at all). "on time in full" loses "on" and "in" to
# the same rule and ranked autonomy and risk code, no OTIF measure. "minimum
# order quantity" missed src/constraints.py, where the MOQ rounding lives.
# EOQ, DRP, DDMRP and FEFO are NOT rows: their docstrings spell the phrase out,
# so their modules already rank 1st-2nd. Neither is ROP: the code also writes
# "reorder point", and adding "rop" pushed src/decision_support.py out of the
# top-5. Not derived from initials either: "supply of parts" would spell SOP,
# and no one rule says which short words count (S&OP drops "and", OTIF keeps
# "on" and "in", BOM keeps "of").
#
# Searching the books graph needs none of this: its concepts spell the phrase
# out ("Sales and Operations Planning (S&OP)").
_ACRONYMS: dict[str, tuple[str, ...]] = {
    "sop": ("sales and operations planning", "s&op"),
    "otif": ("on time in full",),
    "moq": ("minimum order quantity",),
    "mint": ("minimum trace",),
    "wspl": ("weighted scaled pinball loss",),
}


def _spelled_out_acronyms(query: str, *, phrase_only: bool = False) -> dict[str, set[str]]:
    """The ``_ACRONYMS`` a query writes out, each mapped to its phrase's words.

    Matched on the query's raw words, not its tokens: "on time in full" keeps its
    "on" and "in", and "S&OP" stays one word instead of vanishing. A lone "&"
    reads as "and" and a hyphen splits words, so "Sales & Operations Planning"
    and "on-time in-full" count. Only the whole phrase does. With
    ``phrase_only`` the acronym's own written forms ("S&OP") don't count either:
    only the phrase in words does (see ``implements``).
    """
    words = ["and" if w == "&" else w for w in re.findall(r"[a-z0-9&]+", query.lower())]
    padded = f" {' '.join(words)} "
    return {
        acronym: _content_tokens(_tokens(spellings[0]))
        for acronym, spellings in _ACRONYMS.items()
        if any(f" {s} " in padded for s in (spellings[:1] if phrase_only else spellings))
    }


def _load(path: Path) -> tuple[dict, str | None]:
    """Load a node-link graph JSON.

    Returns ``(graph, problem)``. ``problem`` is ``None`` on success, otherwise a
    short human-readable reason ("missing", "unreadable (...)", "malformed ..."):
    a degraded graph yields an empty node set *plus* a surfaced reason, so callers
    can fail loud (a visible warning) instead of silently dropping citations.
    """
    p = Path(path)
    if not p.exists():
        return {"nodes": [], "links": []}, "missing"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"nodes": [], "links": []}, f"unreadable ({type(exc).__name__})"
    if not isinstance(data, dict) or "nodes" not in data:
        return {"nodes": [], "links": []}, "malformed (no 'nodes' key)"
    data.setdefault("links", data.get("edges", []))
    return data, None


class _OntologyContextAccumulator:
    """Deduplicating collector for ``KnowledgeBase.ontology_context``."""

    def __init__(self, ontology: ScmOntology) -> None:
        self._ontology = ontology
        self._matched: list[tuple[str, str, str]] = []
        self._seen_nids: set[str] = set()
        self._tradeoffs: list[tuple[str, ScmTradeoff]] = []
        self._seen_tradeoffs: set[tuple[str, str, str]] = set()
        self._assumptions: list[tuple[str, ScmAssumption]] = []
        self._seen_assumptions: set[tuple[str, str, str]] = set()
        self._narvi: list[tuple[str, ScmNarviBridge]] = []
        self._seen_narvi: set[tuple[str, str, str]] = set()

    def _add_tradeoff(self, src_label: str, t: ScmTradeoff) -> None:
        key = (src_label, t.other_id, t.rationale)
        if key not in self._seen_tradeoffs:
            self._seen_tradeoffs.add(key)
            self._tradeoffs.append((src_label, t))

    def _add_assumption(self, src_label: str, a: ScmAssumption) -> None:
        key = (src_label, a.target_id, a.rationale)
        if key not in self._seen_assumptions:
            self._seen_assumptions.add(key)
            self._assumptions.append((src_label, a))

    def _add_narvi(self, src_label: str, b: ScmNarviBridge) -> None:
        key = (src_label, b.relation, b.narvi_id)
        if key not in self._seen_narvi:
            self._seen_narvi.add(key)
            self._narvi.append((src_label, b))

    def visit_concept(self, concept: Concept) -> None:
        nid = self._ontology.resolve_id(concept.qualified_id) or self._ontology.resolve_id(concept.id)
        if not nid or nid in self._seen_nids:
            return
        self._seen_nids.add(nid)
        scm_class = self._ontology.class_of(nid) or ""
        label = self._ontology.label_of(nid) or concept.label
        if len(self._matched) < 6:
            self._matched.append((nid, label, scm_class))

        for t in self._ontology.tradeoffs(nid):
            self._add_tradeoff(label, t)
        for a in self._ontology.assumptions_of(nid):
            self._add_assumption(label, a)
        for b in self._ontology.narvi_links(nid):
            self._add_narvi(label, b)
        if scm_class == "Pathology":
            self._visit_pathology(nid, label)

    def _visit_pathology(self, nid: str, label: str) -> None:
        diag = self._ontology.diagnose(nid)
        if diag is None:
            return
        for m_id, tos in sorted(diag.mitigation_tradeoffs.items()):
            m_label = self._ontology.label_of(m_id) or m_id
            for t in tos:
                self._add_tradeoff(m_label, t)
        for m_id, assumps in sorted(diag.fragile_assumptions.items()):
            m_label = self._ontology.label_of(m_id) or m_id
            for a in assumps:
                self._add_assumption(m_label, a)
        for b in diag.narvi_links:
            self._add_narvi(label, b)

    def build(self) -> "OntologyContext":
        return OntologyContext(
            matched_concepts=tuple(self._matched[:6]),
            tradeoffs=tuple(self._tradeoffs[:8]),
            fragile_assumptions=tuple(self._assumptions[:8]),
            narvi_warnings=tuple(self._narvi[:6]),
        )


class KnowledgeBase:
    """Read-only query surface over the books + code knowledge graphs."""

    def __init__(
        self,
        books_path: str | Path = BOOKS_GRAPH,
        code_path: str | Path = CODE_GRAPH,
        ontology_path: str | Path = SCM_ONTOLOGY,
    ) -> None:
        self._graphs: dict[str, dict] = {}
        self._problems: dict[str, str] = {}
        for name, path in (("books", Path(books_path)), ("code", Path(code_path))):
            graph, problem = _load(path)
            self._graphs[name] = graph
            if problem:
                self._problems[name] = problem
                # The books graph is committed, so a problem there is an error; the
                # code graph is regenerable (gitignored), so a problem is a warning.
                level = logging.ERROR if name == "books" else logging.WARNING
                _LOG.log(level, "%s knowledge graph %s (%s) - %s citations degraded",
                         name, problem, path, name)
        # id -> node index, per graph, for O(1) explain()
        self._index = {
            name: {n["id"]: n for n in g["nodes"] if "id" in n}
            for name, g in self._graphs.items()
        }
        # Precompute searchable token sets + IDF once at load, so search()/
        # bridge()/implements() never re-tokenize the whole graph on each call.
        # Two fields per node: the *title* (label/id/norm_label — what it is) and
        # the *body* (rationale — why it matters). IDF weights a rare, specific
        # term (e.g. "newsvendor") above a ubiquitous one (e.g. "demand").
        self._title_tokens: dict[str, dict[str, set[str]]] = {}
        self._body_tokens: dict[str, dict[str, set[str]]] = {}
        self._idf: dict[str, dict[str, float]] = {}
        for name, nodes_by_id in self._index.items():
            titles: dict[str, set[str]] = {}
            bodies: dict[str, set[str]] = {}
            doc_freq: dict[str, int] = {}
            for nid, node in nodes_by_id.items():
                title = _tokens(
                    f"{node.get('label', '')} {node.get('id', '')} {node.get('norm_label', '')}"
                )
                body = _tokens(node.get("rationale") or "")
                titles[nid] = title
                bodies[nid] = body
                for tok in title | body:
                    doc_freq[tok] = doc_freq.get(tok, 0) + 1
            n_docs = max(len(nodes_by_id), 1)
            # log(1 + N/df): always positive, monotonically smaller as a token
            # spreads across more nodes. A token in 1 node scores high; one in all
            # scores near log(2).
            self._title_tokens[name] = titles
            self._body_tokens[name] = bodies
            self._idf[name] = {tok: math.log(1 + n_docs / df) for tok, df in doc_freq.items()}
        # Undirected adjacency per graph, precomputed once - concept_distance()
        # does a bounded BFS per citation check (scm_agent.citation_gate calls
        # it per candidate citation per package step), so this avoids an O(E)
        # linear scan of `links` on every single call.
        self._adjacency: dict[str, dict[str, set[str]]] = {}
        for name, g in self._graphs.items():
            index = self._index[name]
            adj: dict[str, set[str]] = {}
            for e in g["links"]:
                conf = e.get("confidence")
                if conf == "INFERRED":
                    score = e.get("confidence_score")
                    if score is not None and score < _MIN_INFERRED_CONFIDENCE:
                        continue
                src, tgt = e.get("source"), e.get("target")
                if src in index and tgt in index:
                    adj.setdefault(src, set()).add(tgt)
                    adj.setdefault(tgt, set()).add(src)
            self._adjacency[name] = adj

        # --- RAG enhancements (graceful fallback when fastembed absent) ---
        # Semantic embedding index for the books graph
        self._embedding_index = EmbeddingIndex()
        self._embedding_cache = _REPO_ROOT / "knowledge" / "embeddings_cache.json"
        books_nodes = self._graphs.get("books", {}).get("nodes", [])
        if books_nodes:
            self._embedding_index.build(
                books_nodes,
                adjacency=self._adjacency.get("books"),
                cache_path=self._embedding_cache,
            )

        # Community summaries (template-based, no LLM, cached)
        self._community_summaries = CommunitySummaryIndex.from_graph(
            self._graphs.get("books", {}),
            cache_path=_REPO_ROOT / "knowledge" / "community_summaries.json",
        )
        ont_path = Path(ontology_path)
        self._ontology: ScmOntology | None = (
            ScmOntology.from_file(ont_path) if ont_path.is_file() else None
        )

    def available(self) -> dict[str, int]:
        """Node count per graph (0 means the graph file was missing/empty)."""
        return {name: len(g["nodes"]) for name, g in self._graphs.items()}

    def warnings(self) -> list[str]:
        """Actionable warnings for any graph that did not load cleanly.

        Empty when both graphs are healthy. Callers (orchestrator, deliverable)
        surface these so a missing or corrupt code graph shows up as an explicit
        note instead of citations silently going theory-only.
        """
        fix = {
            "books": "restore knowledge/scm-books/graph.json",
            "code": "regenerate graphify-out/ with /graphify",
        }
        return [
            f"{name}: graph {self._problems[name]} - {name} citations unavailable ({fix[name]})"
            for name in ("books", "code")
            if name in self._problems
        ]

    # Field weights for ranking: a query hit in the title (what the concept *is*)
    # counts more than one in the rationale (why it matters), so a terse-titled
    # exact match still outranks a node that only mentions the term in passing.
    _W_TITLE = 2.0
    _W_BODY = 1.0

    def advise(
        self, brief: str, *, limit: int = 3, domain_terms: frozenset[str] | None = None
    ) -> list[MethodAdvice]:
        """Map brief language to citable methods/concepts in the books graph.

        When ``domain_terms`` is given (the active tool's own keyword vocabulary), a
        rule only fires if at least one of its trigger tokens is ALSO a domain term.
        Without this gate, a bare "chain" mention - present in nearly every SCM brief
        via "supply chain" - fired the leadership CHAIN-model rule regardless of the
        tool's actual subject, surfacing leadership citations on e.g. an EOQ brief.
        """
        terms = _tokens(brief)
        if not terms:
            return []
        out: list[MethodAdvice] = []
        seen: set[str] = set()
        for triggers, concept_id, pattern in _METHOD_RULES:
            trigger_set = set(triggers)
            if not (trigger_set & terms):
                continue
            if domain_terms is not None and not (trigger_set & domain_terms):
                continue
            node = self._resolve_node(concept_id, "books")
            if node is None:
                hits = self.search(concept_id.replace("_", " "), graph="books", limit=1)
                if not hits:
                    continue
                node = self._resolve_node(hits[0].id, "books")
            if node is None or node["id"] in seen:
                continue
            seen.add(node["id"])
            out.append(MethodAdvice(
                pattern=pattern,
                concept=self._to_concept(node, "books"),
                rationale=node.get("rationale"),
            ))
            if len(out) >= limit:
                break
        return out

    def ground_citations(
        self,
        tool_keywords: tuple[str, ...] | list[str],
        brief: str = "",
        *,
        limit: int = 5,
    ) -> list[str]:
        """Ranked L3 citations from tool keywords, the client brief, and method advice.

        Re-ranks candidates by IDF-weighted token overlap, not a raw count: a common,
        low-information word shared by nearly every SCM brief ("supply", "chain",
        "across") must not outrank a rarer, precisely on-topic term ("eoq", "reorder
        point"). A raw count previously let an unrelated chapter that merely mentioned
        "supply chain" outrank the tool's own subject matter. Method-advice hits are
        also gated to the tool's own domain vocabulary (see ``advise``) and scored by
        their trigger's own specificity instead of a flat constant.

        Thin wrapper over :meth:`ground_citations_detailed` for callers that only
        want display text (most of them) - see there for the underlying node id,
        which ``scm_agent.citation_gate`` needs to actually verify a citation
        resolves to something real and topically connected, not merely formatted.
        """
        return [c.text for c in self.ground_citations_detailed(tool_keywords, brief, limit=limit)]

    def ground_citations_detailed(
        self,
        tool_keywords: tuple[str, ...] | list[str],
        brief: str = "",
        *,
        limit: int = 5,
    ) -> list[GroundedCitation]:
        """Same ranking as :meth:`ground_citations`, but keeps each citation's
        resolved node id alongside its display text - see ``scm_agent.citation_gate``,
        the only current consumer that needs the id (to verify the citation
        actually resolves to a real, topically-connected graph node before it
        reaches a client deliverable)."""
        domain_terms = frozenset(_tokens(" ".join(tool_keywords)))
        idf = self._idf.get("books", {})
        queries = [" ".join(tool_keywords)]
        if brief.strip():
            queries.append(brief)
        # Keyed by qualified_id, not the bare Concept.id: two distinct graph
        # nodes can share a bare slug across source namespaces (see
        # GroundedCitation's docstring), and keying by the bare form would
        # silently collapse them into one ranking slot - dropping whichever
        # scored lower, unrelated to which one is actually topical.
        scored: dict[str, tuple[float, int, Concept]] = {}
        for qi, query in enumerate(queries):
            weight = 2.0 if qi == 0 else 3.0  # brief matches weigh more
            for hit in self.search(query, graph="books", limit=limit + 2):
                if not _is_citable(hit):
                    continue
                loc_bonus = 1 if hit.location else 0
                shared = _tokens(query) & _tokens(f"{hit.label} {hit.id}")
                weighted = sum(idf.get(t, 0.0) for t in shared) * weight
                key = hit.qualified_id
                rank = (weighted + loc_bonus, loc_bonus, hit)
                prev = scored.get(key)
                if prev is None or rank[:2] > prev[:2]:
                    scored[key] = rank
        for advice in self.advise(brief, limit=2, domain_terms=domain_terms):
            if not _is_citable(advice.concept):
                continue
            key = advice.concept.qualified_id
            # Score by the trigger's own specificity (highest IDF among its trigger
            # tokens) rather than a flat constant, so a rare, precise trigger (e.g.
            # "ddmrp") ranks higher than a broad one and can't win by merely existing.
            base = max((idf.get(t, 0.0) for t in _tokens(advice.pattern)), default=1.0)
            rank = (base + (1 if advice.concept.location else 0), 1 if advice.concept.location else 0, advice.concept)
            prev = scored.get(key)
            if prev is None or rank[:2] > prev[:2]:
                scored[key] = rank
        ordered = sorted(scored.values(), key=lambda r: (-r[0], -r[1], r[2].label))
        cites: list[GroundedCitation] = []
        for _, _, hit in ordered[:limit]:
            loc = f" {hit.location}" if hit.location else ""
            cite = f"{hit.label} — {hit.source}{loc}".strip()
            impl = self.implements(hit)
            if impl and impl.source:
                impl_loc = f":{impl.location}" if impl.location else ""
                cite += f"  -> {impl.source}{impl_loc}"
            cites.append(GroundedCitation(text=cite, node_id=hit.qualified_id, graph="books"))
        return cites

    def search(self, query: str, graph: str = "both", limit: int = 8) -> list[Concept]:
        """Rank concept nodes by IDF-weighted token overlap with the query.

        Matches on the node title (label/id/norm_label) *and* its rationale, with
        the title weighted higher; rarer query terms (high IDF) dominate common
        ones. graph: "books", "code", or "both".

        Code-graph nodes with no ``source_file`` never rank. graphify mints them as
        per-file stubs for imported names (``DataFrame``, ``Path``) and external
        modules, and a stub's id inherits its file's words: measured 2026-09-23,
        ``jobs_vehicle_routing_job_py_dataframe`` took two of the top three code
        hits for "vehicle routing" with nowhere to send the reader. Books nodes
        without a source stay searchable - they are Kern's internal notes, kept
        out of *citations* by ``_is_citable``, not out of discovery.

        On ``graph="code"`` a spelled-out acronym (see ``_ACRONYMS``) also
        matches the acronym. The books graph is ranked as is.
        """
        return self._rank(query, graph, limit)

    def _rank(
        self, query: str, graph: str, limit: int, *, implementations_only: bool = False,
    ) -> list[Concept]:
        """``search()``'s ranking. ``implementations_only`` narrows the code graph
        to ``_is_code_implementation`` nodes BEFORE truncating to ``limit``, so a
        pile of better-scoring tests cannot crowd the real modules out of the cut.

        It also breaks score TIES the way ``implements()`` does: first the file
        named after the query, then ``src/``, and only then the label. Ties are the
        norm, not the edge case: 35 nodes score exactly the same for "safety
        stock", and alphabetical order put ``src/safety_stock.py`` seventh behind
        ``jobs/multi_echelon_job.py`` ("Compose..." sorts before "Nudge..."). The
        score itself is untouched, so a better match in another file still wins.
        """
        terms = _tokens(query)
        # The code graph searched alone, never "both": that one sets books and
        # code scores side by side, and the acronym's weight put S&OP docstrings
        # above Vollmann's S&OP concept in ``explain``'s fallback.
        acronyms = _spelled_out_acronyms(query) if graph == "code" else {}
        if not terms and not acronyms:
            return []
        names = ("books", "code") if graph == "both" else (graph,)
        wanted = _content_tokens(terms)

        def _tiebreak(node: dict, name: str) -> tuple[int, int]:
            # Code only: a book's source file is named after the book, so on
            # ``explain``'s mixed ranking Vollmann's CPFR beat Christopher's exact
            # label on "planning" in vollmann-manufacturing-planning-control.
            if not implementations_only or name != "code":
                return (0, 0)
            src = node.get("source_file") or ""
            named_after = len(_tokens(Path(src).stem) & wanted)
            return (-named_after, 0 if src.startswith("src/") else 1)

        scored: list[tuple[float, tuple[int, int], Concept]] = []
        for name in names:
            idf = self._idf.get(name, {})
            matched = terms
            if acronyms:
                matched = terms | set(acronyms)
                # The acronym is worth the whole phrase it stands for. At its own
                # IDF it is cheap - "sop" sits in 442 nodes, every one of the
                # module's - and S&OP out-scored the scheduler by 0.2 points of
                # 21, a lead the next regeneration of the graph could flip. A
                # phrase word the node also writes counts again, on purpose: it
                # ranks the module's planning entry points above its helpers.
                idf = ChainMap(
                    {a: sum(idf.get(t, 0.0) for t in words) for a, words in acronyms.items()},
                    idf,
                )
            titles = self._title_tokens.get(name, {})
            bodies = self._body_tokens.get(name, {})
            for nid, node in self._index.get(name, {}).items():
                if name == "code" and not (
                    _is_code_implementation(node) if implementations_only
                    else node.get("source_file")
                ):
                    continue
                title_hit = matched & titles.get(nid, set())
                body_hit = (matched & bodies.get(nid, set())) - title_hit
                if not title_hit and not body_hit:
                    continue
                score = self._W_TITLE * sum(idf.get(t, 0.0) for t in title_hit) + (
                    self._W_BODY * sum(idf.get(t, 0.0) for t in body_hit)
                )
                scored.append((score, _tiebreak(node, name), self._to_concept(node, name)))

        scored.sort(key=lambda x: (-x[0], x[1], x[2].label))
        return [c for _, _, c in scored[:limit]]

    def search_semantic(
        self, query: str, *, graph: str = "books", limit: int = 5
    ) -> list[tuple[Concept, float]]:
        """Semantic search using fastembed embeddings — returns (concept, score) pairs.

        Scores are cosine similarity (0-1, higher = more similar). Falls back
        to an empty list if fastembed is not installed or the index is empty.

        This catches paraphrases, synonyms, and conceptual proximity that
        IDF-weighted token overlap misses — e.g. "buffer for uncertainty" matches
        "safety stock" even though "buffer" and "safety" share no tokens.
        """
        if not self._embedding_index.ready:
            return []

        results = self._embedding_index.search(query, top_k=limit)
        if not results:
            return []

        index = self._index.get(graph, {})
        out: list[tuple[Concept, float]] = []
        for node_id, score in results:
            # node_id might be qualified (knowledge::x) or bare (x)
            node = index.get(node_id) or index.get(f"knowledge::{node_id}")
            if node is None:
                continue
            out.append((self._to_concept(node, graph), score))
        return out

    def community_summary(self, community_id: int | str | None) -> str:
        """Return a plain-language summary of a community's key concepts."""
        return self._community_summaries.get(community_id)

    def community_summaries_all(self) -> dict[str, str]:
        """Return all community summaries."""
        return self._community_summaries.all()

    def search_hybrid(
        self, query: str, *, graph: str = "books", limit: int = 8
    ) -> list[Concept]:
        """Hybrid search: semantic results boosted with IDF-weighted keyword results.

        Merges both result lists, preferring nodes that appear in both.
        Falls back to pure keyword if fastembed is unavailable.
        """
        # Semantic pass
        sem_results = self.search_semantic(query, graph=graph, limit=limit)

        # Keyword pass
        kw_results = self.search(query, graph=graph, limit=limit)
        kw_ids = {c.id for c in kw_results}

        # Merge: nodes in both get a boost, then union
        merged: dict[str, tuple[float, Concept]] = {}
        for concept, score in sem_results:
            boost = 1.5 if concept.id in kw_ids else 1.0
            merged[concept.id] = (score * boost, concept)
        for concept in kw_results:
            if concept.id not in merged:
                # Give keyword-only results a baseline score so they're not invisible
                merged[concept.id] = (0.3, concept)

        ordered = sorted(merged.values(), key=lambda x: -x[0])
        return [c for _, c in ordered[:limit]]

    def explain(self, concept_id: str) -> ConceptDetail | None:
        """Return a concept's rationale + neighbors.

        An id-like argument (no spaces) is looked up exactly. A label-like
        argument (with spaces) falls back to a fuzzy search, so callers can
        pass either `crostons_method` or `Croston's Method`. That search leaves
        out tests, demos, examples, scripts and documents, as ``bridge`` does.
        """
        for name in ("books", "code"):
            node = self._resolve_node(concept_id, name)
            if node is not None:
                return self._detail(node, name)

        # Only fuzzy-resolve genuine label phrases; an unknown id stays unknown
        # (avoids a stray common token matching an unrelated node).
        if " " not in concept_id.strip():
            return None
        # A test or a spec describes a concept in words, so it is the closest word
        # match for the concept's own name. Measured 2026-09-23 over the 2,881
        # books labels with a space: 88 answered with a test, demo or script and
        # 72 with a document - "Sales and Operations Planning" with the docstring
        # of a test about S&OP. Leaving them out gives 74 of them back their own
        # concept and costs none.
        hits = self._rank(concept_id, "both", 1, implementations_only=True)
        if not hits:
            return None
        node = self._resolve_node(hits[0].id, hits[0].graph)
        return self._detail(node, hits[0].graph) if node else None

    def node_exists(self, concept_id: str, graph: str = "books") -> bool:
        """Whether a (possibly bare) concept id resolves to a real graph node.

        Used by ``scm_agent.citation_gate`` to reject a citation whose id came
        back from ranking but doesn't actually exist as a node - shouldn't
        happen in practice (ids come straight from the graph), but a citation
        that can't be re-resolved must never be silently trusted.
        """
        return self._resolve_node(concept_id, graph) is not None

    def concept_distance(
        self, from_id: str, to_id: str, *, graph: str = "books", max_hops: int = 2,
    ) -> int | None:
        """BFS hop count between two (possibly bare) concept ids, or ``None``
        if either doesn't resolve or they aren't connected within ``max_hops``.

        0 means ``from_id`` and ``to_id`` resolve to the SAME node (the
        strongest possible match - the citation IS one of the anchor
        concepts). Undirected: a citation's relevance to a tool's subject
        doesn't depend on which end of an edge the graph happened to record.
        """
        a = self._resolve_node(from_id, graph)
        b = self._resolve_node(to_id, graph)
        if a is None or b is None:
            return None
        a_id, b_id = a["id"], b["id"]
        if a_id == b_id:
            return 0
        adjacency = self._adjacency.get(graph, {})
        frontier = {a_id}
        visited = {a_id}
        for hop in range(1, max_hops + 1):
            next_frontier: set[str] = set()
            for node in frontier:
                for neighbor in adjacency.get(node, ()):
                    if neighbor == b_id:
                        return hop
                    if neighbor not in visited:
                        visited.add(neighbor)
                        next_frontier.add(neighbor)
            frontier = next_frontier
            if not frontier:
                break
        return None

    def bridge(self, term: str) -> Bridge:
        """Resolve a term on both sides: theory (books) and code (implementation).

        This is the cross-graph link: e.g. bridge("newsvendor") returns the
        book concept (with chapter) AND the source file that implements it.

        The theory side uses hybrid (semantic + keyword) retrieval so a
        paraphrased term ("buffer for uncertainty") still surfaces the right
        book concept ("safety stock"). Falls back to pure keyword when
        fastembed is absent, so behaviour is unchanged without the [rag] extra.
        The code side stays keyword-only (no embedding index over the gitignored
        code graph), and holds implementations only (``_is_code_implementation``):
        it used to be plain ``search(graph="code")``, and on 20 domain terms a
        quarter of its top-5 were tests - the #1 hit for "writeback changeset
        approval" was ``tests/test_writeback.py``. Tests stay findable through
        ``search()`` itself; they just are not "where it lives". This is a
        discovery surface only — the client-facing citation path
        (jobs/*::gated_citations -> citation_gate) is untouched.
        """
        theory = tuple(self.search_hybrid(term, graph="books", limit=5))
        impl = tuple(self._rank(term, "code", 5, implementations_only=True))
        return Bridge(term=term, theory=theory, implementation=impl)

    # -- Formal SCM ontology queries (read-only) ------------------------

    def ontology_class(self, concept_id: str) -> str | None:
        """Closed SCM taxonomy class for a books concept, or None if unavailable."""
        if self._ontology is None:
            return None
        return self._ontology.class_of(concept_id)

    def tradeoffs(self, concept_id: str) -> tuple[ScmTradeoff, ...]:
        """Symmetric SCM trade-offs (TRADES_OFF_WITH) involving concept_id."""
        if self._ontology is None:
            return ()
        return self._ontology.tradeoffs(concept_id)

    def assumptions_of(self, concept_id: str) -> tuple[ScmAssumption, ...]:
        """Fragile preconditions (ASSUMES) required by a method or lever."""
        if self._ontology is None:
            return ()
        return self._ontology.assumptions_of(concept_id)

    def diagnose_scm(self, pathology_id: str) -> ScmDiagnosis | None:
        """Structured SCM Manager diagnosis: causes, metrics, mitigations, trade-offs, assumptions, Kern & NARVI."""
        if self._ontology is None:
            return None
        return self._ontology.diagnose(pathology_id)

    def _ontology_candidates(
        self,
        tool_keywords: tuple[str, ...] | list[str],
        brief: str,
        limit: int,
    ) -> list[Concept]:
        candidates: list[Concept] = []
        if brief.strip():
            candidates.extend(adv.concept for adv in self.advise(brief, limit=3))
        kw_query = " ".join(str(k).strip() for k in tool_keywords if str(k).strip())
        if kw_query:
            candidates.extend(self.search(kw_query, graph="books", limit=limit))
        if brief.strip():
            candidates.extend(self.search(brief, graph="books", limit=limit))
        return candidates

    def ontology_context(
        self,
        tool_keywords: tuple[str, ...] | list[str],
        brief: str = "",
        *,
        limit: int = 4,
    ) -> "OntologyContext":
        """Surface formal SCM ontology trade-offs, fragile assumptions, and NARVI warnings.

        Read-only enrichment from ``self._ontology`` combining ``advise`` and ``search``
        candidates. Returns an empty ``OntologyContext`` if the ontology is unavailable.
        """
        if self._ontology is None:
            return OntologyContext((), (), (), ())

        acc = _OntologyContextAccumulator(self._ontology)
        for concept in self._ontology_candidates(tool_keywords, brief, limit):
            acc.visit_concept(concept)
        return acc.build()

    def implements(self, concept: Concept, min_overlap: int = 2) -> Concept | None:
        """Best code node that implements a books concept (theory -> code), or None.

        The precise half of bridge() for grounding: requires at least `min_overlap`
        shared *domain* tokens between the concept and a `.py` code node, so a
        single common word (e.g. "price") can't forge a spurious link, and neither
        can a handful of function words - "Meeting the Team Where They Are" used
        to resolve to jobs/reconciliation_job.py on ``are the they where``.

        Tests, demos, examples and one-off scripts are excluded outright (see
        ``_is_non_implementation_path``) — none of them is where a concept lives,
        and together they outnumber src/ nodes better than 2:1 in the code graph.
        Prefers real src/ modules. Returns None when the code graph is absent or
        nothing clears the bar — the caller then cites theory only.
        """
        text = f"{concept.label} {concept.id}"
        # A concept that spells an acronym's phrase out also wants the acronym:
        # the S&OP modules carry it only as "sop" (ids, filenames - their docstrings
        # write "S&OP", which ``_TOKEN`` drops), so on 2026-09-23 Christopher's and
        # Vollmann's "Sales and Operations Planning" linked to nothing while
        # "vollmann_sop" linked to src/sop.py. Only the phrase in words earns it: a
        # label that writes "S&OP" uses it as a qualifier, and "Master Scheduler
        # (S&OP -> MPS)" then tied 63 src/sop_engine/ nodes on "sop" + "plan",
        # none of them a master schedule.
        want = _content_tokens(_tokens(text)) | set(_spelled_out_acronyms(text, phrase_only=True))
        if not want:
            return None
        titles = self._title_tokens.get("code", {})
        best: tuple[int, int, Concept] | None = None
        for nid, n in self._index.get("code", {}).items():
            src = n.get("source_file") or ""
            if not src.endswith(".py") or _is_non_implementation_path(src):
                continue
            stem = Path(src).stem
            have = titles.get(nid, set()) | _tokens(stem)
            # ``want`` is already content-only, so the intersection is too: a node
            # cannot buy its way over the bar with "and", "the" and "for".
            score = len(want & have)
            # A 2-token hit is only trustworthy when the file is named after the
            # concept (eoq.py for "Economic Order Quantity"); otherwise a pair of
            # common domain words ("dynamic", "pricing") forges a link, so require
            # 3+. Keeps the strong bridges, drops the coincidental ones. The stem
            # has to share a *domain* word to earn that discount - src/how_it_works.py
            # sharing "how" with a concept is not "named after" it.
            named_after = bool(_content_tokens(_tokens(stem)) & want)
            if score < (min_overlap if named_after else min_overlap + 1):
                continue
            rank = (score, 1 if src.startswith("src/") else 0, self._to_concept(n, "code"))
            if best is None or rank[:2] > best[:2]:
                best = rank
        return best[2] if best else None

    # -- internals ------------------------------------------------------

    @staticmethod
    def _bare_id(node_id: str) -> str:
        """Strip a leading ``<source>::`` namespace from a node id.

        The committed books graph namespaces ids by source (``knowledge::x``,
        ``cohen-dai-...::y``); the method rules, the ``--explain`` CLI, and every
        test use the bare slug (``x``). Normalizing here keeps ``Concept.id``
        stable across graph re-merges that change the source prefix.
        """
        return node_id.split("::", 1)[1] if "::" in node_id else node_id

    def _resolve_node(self, concept_id: str, graph: str) -> dict | None:
        """Resolve a (possibly bare) concept id to a node, tolerant of namespacing.

        Tries an exact match, then the curated ``knowledge::`` namespace, then any
        source-prefixed ``<ns>::<id>`` - so a bare id like ``chain_model`` keeps
        resolving after a merge re-prefixes it to ``knowledge::chain_model``. The
        exact-then-``knowledge::`` order means the original curated source always
        wins over a same-slug node from a newer source.
        """
        index = self._index.get(graph, {})
        node = index.get(concept_id) or index.get(f"knowledge::{concept_id}")
        if node is not None:
            return node
        suffix = f"::{concept_id}"
        for nid, candidate in index.items():
            if nid.endswith(suffix):
                return candidate
        return None

    def _to_concept(self, node: dict, graph: str) -> Concept:
        raw_id = node.get("id", "")
        return Concept(
            id=self._bare_id(raw_id),
            label=node.get("label", raw_id),
            source=node.get("source_file"),
            location=node.get("source_location"),
            graph=graph,
            qualified_id=raw_id,
        )

    def _detail(self, node: dict, graph: str) -> ConceptDetail:
        nid = node["id"]
        index = self._index[graph]
        neighbors: list[tuple[str, str]] = []
        for e in self._graphs[graph]["links"]:
            rel = e.get("relation", "related")
            conf = e.get("confidence")
            if conf == "INFERRED":
                score = e.get("confidence_score")
                if score is not None and score < _MIN_INFERRED_CONFIDENCE:
                    continue
            if e.get("source") == nid and e.get("target") in index:
                neighbors.append((rel, index[e["target"]].get("label", e["target"])))
            elif e.get("target") == nid and e.get("source") in index:
                neighbors.append((f"{rel} (from)", index[e["source"]].get("label", e["source"])))
        return ConceptDetail(
            concept=self._to_concept(node, graph),
            rationale=node.get("rationale"),
            neighbors=tuple(neighbors[:15]),
        )
