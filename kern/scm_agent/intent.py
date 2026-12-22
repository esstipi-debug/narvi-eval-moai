"""Intent classification — rules first, deterministic two-regime scoping + routed LLM when ambiguous."""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field

from nosilo_core.llm import TASK_CLASSIFY, LLMProvider, extract_routed
from nosilo_core.registry import Tool, ToolRegistry

logger = logging.getLogger(__name__)

REGIME_A_TIE = "regime_a_tie"
REGIME_B_LEXICAL = "regime_b_lexical"
REGIME_B_COMPACT_FALLBACK = "regime_b_compact_fallback"

DEFAULT_MAX_CANDIDATES = 12
MIN_LEXICAL_SCORE = 1.8

_INTENT_SCHEMA = {
    "type": "object",
    "properties": {"job_type": {"type": "string"}},
    "required": ["job_type"],
}

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "our", "are", "was",
    "were", "will", "can", "could", "should", "would", "how", "what", "which", "when", "where",
    "who", "why", "many", "much", "more", "most", "less", "than", "then", "also", "all", "any",
    "each", "per", "via", "not", "only", "one", "two", "before", "after", "near", "about",
    "against", "versus", "para", "con", "por", "los", "las", "del", "una", "uno", "unos", "unas",
    "que", "como", "cual", "cuales", "cuando", "donde", "cuanto", "cuantos", "cuantas", "sin",
    "sobre", "entre", "contra", "mas", "menos", "son", "esta", "estan", "tienen", "llevan",
    "hacer", "hace", "hacen", "falta", "evitar", "medir", "revisar", "comparar", "armar",
    "evaluar", "help", "need", "want", "check", "find", "pick", "determine", "keep", "build",
    "supply", "chain", "management",
    "my", "me", "we", "us", "to", "of", "in", "on", "at", "is", "be", "by", "or", "an", "as",
    "if", "it", "do", "no", "so", "up", "el", "la", "lo", "le", "se", "de", "en", "es", "un",
    "mi", "su", "tu", "al", "ni", "si", "ya", "hay", "mis", "sus", "nos",
})

# Bilingual domain synonym bridge (Spanish <-> English SCM vocabulary) for zero-hit paraphrases.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "articul": ("sku", "item", "product"),
    "almacen": ("warehouse", "storage", "inventory"),
    "bodeg": ("warehouse", "storage"),
    "guardad": ("stock", "inventory", "storage"),
    "mes": ("month",),
    "mover": ("moving", "non", "slow"),
    "vender": ("sale", "sell"),
    "efectiv": ("cash",),
    "cash": ("working", "capital", "excess"),
    "tie": ("excess", "stranded"),
    "storage": ("warehouse", "stock"),
    "recorrid": ("route", "routing"),
    "camion": ("truck", "vehicle"),
    "furgon": ("van", "truck", "vehicle"),
    "van": ("truck", "vehicle"),
    "fleet": ("vehicle", "truck", "route"),
    "itinerar": ("route", "routing", "schedule"),
    "kilometraj": ("route", "distance", "vehicle"),
    "entreg": ("delivery", "deliver"),
    "pedid": ("order", "delivery"),
    "lot": ("lot", "batch", "fefo"),
    "batch": ("lot", "expiry"),
    "refriger": ("perishable", "chilled", "shelf", "expiry"),
    "chilled": ("perishable", "shelf", "expiry"),
    "dairy": ("perishable", "expiry"),
    "spoil": ("spoilage", "expiry", "perishable"),
    "venc": ("expiry", "expiration", "fefo"),
    "caduc": ("expiry", "expiration", "fefo"),
    "merm": ("spoilage", "shrinkage", "expiry"),
    "despach": ("issue", "dispatch", "ship"),
    "cajer": ("checkout", "server", "staff"),
    "operari": ("staff", "server", "operator"),
    "fila": ("queue", "queuing", "waiting"),
    "esper": ("wait", "waiting", "queue"),
    "punta": ("congestion", "peak"),
    "caller": ("call", "support", "queue"),
    "counter": ("desk", "service", "queue"),
    "agent": ("staff", "server"),
    "repar": ("refurbish", "return"),
    "revend": ("restock", "return"),
    "desech": ("scrap", "return"),
    "devuelt": ("return", "reverse"),
    "devolucion": ("return", "reverse"),
    "flet": ("freight", "shipping", "transport"),
    "maritim": ("freight", "ocean", "import", "landed"),
    "segur": ("insurance",),
    "arancel": ("tariff", "duty", "customs"),
    "aduan": ("customs", "duty", "import"),
    "internacion": ("import", "landed", "customs"),
    "conte": ("count", "reconcil"),
    "fisic": ("physical",),
    "registr": ("record", "system", "register"),
    "diferenci": ("variance", "discrepancy", "reconcil"),
    "proveedor": ("supplier", "vendor"),
    "puntual": ("otif", "delivery"),
    "calidad": ("quality",),
    "plaz": ("lead", "time"),
    "tarif": ("price", "rate", "cost"),
    "adjudic": ("award", "selection", "sourcing"),
    "compr": ("procurement", "sourcing", "purchas"),
    "instructiv": ("procedure", "sop"),
    "procedim": ("procedure", "sop"),
    "atrasad": ("overdue",),
    "responsabl": ("owner",),
    "asign": ("owner",),
    "carton": ("lot", "sample", "inspect", "slotting"),
    "inspect": ("inspection", "sampling", "aql"),
    "vendor": ("supplier",),
    "flower": ("perishable", "seasonal"),
    "holiday": ("seasonal", "one"),
    "courier": ("parcel", "carrier", "freight"),
    "pallet": ("ltl", "ftl", "truckload", "freight"),
    "truck": ("truckload", "ltl", "freight", "vehicle"),
    "corridor": ("lane", "freight", "transport"),
    "bulky": ("cube", "slotting"),
    "aisl": ("zone", "pick", "slot"),
    "ergonom": ("pick", "golden", "slot"),
    "midpoint": ("center", "gravity", "location"),
    "coordin": ("location", "center", "gravity"),
    "depot": ("dc", "facility", "warehouse", "location"),
}


def _strip_accents(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if unicodedata.category(ch) != "Mn"
    )


def _stem_token(tok: str) -> str:
    for suffix in ("aciones", "amiento", "imientos", "idades", "mente", "ation", "ments", "ings", "ies", "ing", "ed", "es", "os", "as", "er", "or", "s"):
        if len(tok) > len(suffix) + 3 and tok.endswith(suffix):
            return tok[: -len(suffix)]
    return tok


def _tokenize(text: str, *, expand_synonyms: bool) -> list[str]:
    cleaned = _strip_accents(text.lower())
    raw_tokens = _TOKEN_RE.findall(cleaned)
    tokens: list[str] = []
    for tok in raw_tokens:
        if tok in _STOPWORDS:
            continue
        stem = _stem_token(tok)
        tokens.append(tok)
        if stem != tok:
            tokens.append(stem)
        if expand_synonyms:
            for key_prefix, expansions in _SYNONYMS.items():
                if tok.startswith(key_prefix) or stem.startswith(key_prefix):
                    tokens.extend(expansions)
    return tokens


def _tool_document_tokens(tool: Tool) -> list[str]:
    text = " ".join((
        tool.key.replace("_", " "),
        tool.title,
        tool.description,
        " ".join(tool.intent_keywords),
    ))
    return _tokenize(text, expand_synonyms=False)


def _bm25_scores(brief: str, all_tools: list[Tool]) -> dict[str, float]:
    """Compute zero-dependency Okapi BM25 scores over tool metadata."""
    q_tokens = _tokenize(brief, expand_synonyms=True)
    if not q_tokens or not all_tools:
        return {t.key: 0.0 for t in all_tools}

    docs: list[tuple[str, Counter[str], int]] = []
    df: Counter[str] = Counter()
    total_len = 0
    for tool in all_tools:
        dtoks = _tool_document_tokens(tool)
        tf = Counter(dtoks)
        docs.append((tool.key, tf, len(dtoks)))
        total_len += len(dtoks)
        for term in tf:
            df[term] += 1

    n_docs = len(all_tools)
    avgdl = total_len / n_docs if n_docs else 1.0
    k1 = 1.5
    b = 0.75
    unique_q = list(dict.fromkeys(q_tokens))

    scores: dict[str, float] = {}
    for key, tf, dlen in docs:
        score = 0.0
        for term in unique_q:
            freq = tf.get(term, 0)
            if not freq:
                continue
            n_q = df.get(term, 0)
            idf = math.log(((n_docs - n_q + 0.5) / (n_q + 0.5)) + 1.0)
            denom = freq + k1 * (1.0 - b + b * (dlen / avgdl))
            score += idf * ((freq * (k1 + 1.0)) / denom)
        scores[key] = score
    return scores


@dataclass(frozen=True)
class ScopeSelection:
    """Deterministic shell decision bounding which tools enter the classifier prompt."""

    regime: str
    tools: tuple[Tool, ...]
    compact_mode: bool
    top_lexical_score: float


@dataclass(frozen=True)
class IntentResult:
    job_type: str | None
    confidence: float
    params: dict = field(default_factory=dict)
    candidates: list[str] = field(default_factory=list)


def select_candidates(
    brief: str,
    registry: ToolRegistry,
    ranked: list[tuple[Tool, float]],
    *,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    semantic_scores: Mapping[str, float] | None = None,
) -> ScopeSelection:
    """Deterministically scope tool candidates across Regime A (ties) and Regime B (zero hits).

    Never slices ``ranked[:K]`` in registration order when ``top_score == 0``.
    """
    all_tools = registry.list()
    top_score = ranked[0][1] if ranked else 0.0

    if len(all_tools) <= max_candidates:
        regime = REGIME_A_TIE if top_score >= 1.0 else REGIME_B_LEXICAL
        return ScopeSelection(
            regime=regime,
            tools=tuple(all_tools),
            compact_mode=False,
            top_lexical_score=float(top_score),
        )

    bm25 = _bm25_scores(brief, all_tools)
    if semantic_scores:
        for k, s in semantic_scores.items():
            if k in bm25:
                bm25[k] = bm25[k] + float(s)

    # Regime A: at least one deterministic keyword hit -> keep positive-score ties first.
    if top_score >= 1.0:
        positive = [t for t, score in ranked if score > 0]
        selected: list[Tool] = list(positive[:max_candidates])
        seen_keys = {t.key for t in selected}
        if len(selected) < max_candidates:
            by_bm25 = sorted(
                (t for t in all_tools if t.key not in seen_keys and bm25.get(t.key, 0.0) >= 2.0),
                key=lambda t: bm25[t.key],
                reverse=True,
            )
            extra_cap = min(2, max_candidates - len(selected))
            selected.extend(by_bm25[:extra_cap])
        return ScopeSelection(
            regime=REGIME_A_TIE,
            tools=tuple(selected),
            compact_mode=False,
            top_lexical_score=float(top_score),
        )

    # Regime B: zero exact keyword hits -> lexical/BM25+IDF ranking + fail-open compact fallback.
    if not brief.strip():
        return ScopeSelection(
            regime=REGIME_B_COMPACT_FALLBACK,
            tools=tuple(all_tools),
            compact_mode=True,
            top_lexical_score=0.0,
        )

    ordered_b = sorted(all_tools, key=lambda t: bm25.get(t.key, 0.0), reverse=True)
    top_bm25 = bm25.get(ordered_b[0].key, 0.0) if ordered_b else 0.0
    above_floor = sum(1 for t in ordered_b if bm25.get(t.key, 0.0) >= MIN_LEXICAL_SCORE)
    score_at_k = (
        bm25.get(ordered_b[max_candidates - 1].key, 0.0)
        if len(ordered_b) >= max_candidates
        else 0.0
    )

    discriminative = (
        top_bm25 >= MIN_LEXICAL_SCORE
        and (above_floor <= max_candidates * 2 or top_bm25 >= max(score_at_k * 1.25, MIN_LEXICAL_SCORE))
    )
    if discriminative:
        return ScopeSelection(
            regime=REGIME_B_LEXICAL,
            tools=tuple(ordered_b[:max_candidates]),
            compact_mode=False,
            top_lexical_score=float(top_bm25),
        )

    return ScopeSelection(
        regime=REGIME_B_COMPACT_FALLBACK,
        tools=tuple(all_tools),
        compact_mode=True,
        top_lexical_score=float(top_bm25),
    )


def build_classify_prompt(brief: str, selection: ScopeSelection) -> tuple[str, str]:
    """Build deterministic ``(system_prompt, user_prompt)`` for intent disambiguation."""
    if selection.compact_mode:
        catalog = "\n".join(f"- {t.key}: {t.title}" for t in selection.tools)
    else:
        catalog = "\n".join(f"- {t.key}: {t.description}" for t in selection.tools)
    system_prompt = (
        "Pick the single best capability for this request. Respond with the exact key only.\n\n"
        f"Capabilities:\n{catalog}"
    )
    user_prompt = f"Request:\n{brief}"
    return system_prompt, user_prompt


def _llm_classify(
    provider: LLMProvider,
    brief: str,
    registry: ToolRegistry,
    *,
    ranked: list[tuple[Tool, float]] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> str | None:
    all_keys = {t.key for t in registry.list()}
    effective_ranked = ranked if ranked is not None else registry.match(brief)
    selection = select_candidates(brief, registry, effective_ranked, max_candidates=max_candidates)
    system_prompt, user_prompt = build_classify_prompt(brief, selection)
    obj = extract_routed(
        provider,
        user_prompt,
        _INTENT_SCHEMA,
        task=TASK_CLASSIFY,
        system=system_prompt,
    )
    guess = str(obj.get("job_type", "")).strip()
    return guess if guess in all_keys else None


def classify(
    brief: str,
    registry: ToolRegistry,
    provider: LLMProvider,
    *,
    job_type_override: str | None = None,
) -> IntentResult:
    if job_type_override:
        keys = [t.key for t in registry.list()]
        if job_type_override in keys:
            return IntentResult(job_type=job_type_override, confidence=1.0)
        # Unknown override -> ask for clarification instead of crashing on registry.get
        return IntentResult(job_type=None, confidence=0.0, candidates=keys)

    ranked = registry.match(brief)
    top_tool, top_score = ranked[0] if ranked else (None, 0.0)
    second_score = ranked[1][1] if len(ranked) > 1 else 0.0
    total = sum(score for _, score in ranked)

    if top_tool is not None and top_score >= 1 and top_score > second_score:
        confidence = top_score / total if total else 0.0
        return IntentResult(job_type=top_tool.key, confidence=confidence)

    if provider.available():
        try:
            guess = _llm_classify(provider, brief, registry, ranked=ranked)
        except Exception:
            # A flaky LLM call must degrade to the same candidate-based
            # clarification path as "no key at all" - never worse. Left
            # uncaught, this exception used to escape all the way to the
            # orchestrator's generic handler and surface as an opaque
            # "An internal error occurred." with no candidates at all.
            logger.warning("LLM intent classification failed; falling back to keyword ranking", exc_info=True)
            guess = None
        if guess:
            return IntentResult(job_type=guess, confidence=0.6)

    candidates = [t.key for t, score in ranked if score > 0][:3] or [t.key for t in registry.list()]
    confidence = top_score / total if total else 0.0
    return IntentResult(job_type=None, confidence=confidence, candidates=candidates)
