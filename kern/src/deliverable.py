"""Client-ready deliverable composer (capability gap #1: artifacts that sell).

The engines compute; consultants get paid for *documents*. This turns any tool's
output into a professional, sectioned deliverable:

- executive summary (narrative)
- quantified findings / recommendations
- a KPI table with selection rationale (why each KPI, what it tells the client)
- a data-source map (where every number came from + refresh cadence)
- L3 citations (book/chapter grounding)
- reading passages (optional, empty by default): book + PHYSICAL PDF page +
  a short excerpt from the separate reading index. A weaker, UNGATED kind of
  grounding that renders downstream of `scm_agent.citation_gate` and never
  mixes with `citations` - see the `readings` field's own comment.
- a coverage & handoff block (confidence + "what I could NOT do, what you must do")
  honoring the never-unprotected contract of the Guided Execution Layer.

Renders to Markdown (universal) and XLSX (clients live in Excel). Engine-agnostic;
a `scm_agent` JobResult composes directly via `from_result`. Pure/deterministic:
the prepared date is passed in, never read from the clock, so output is testable.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from src import i18n
from src.connectors.lectura import Reading
from src.sanitize import defuse_formula

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

def not_measured(lang: str = "en") -> str:
    """What a deliverable prints where a number was never measured.

    Defaults to English because an individual tool deck is English by design
    (``Deliverable.lang`` defaults to ``"en"`` - see ``src/i18n.py``); the package
    deck asks for its own language. Lets a reader tell "we looked and it was zero"
    from "we never looked", which is the distinction a rate over zero observations
    destroys when it renders as "0%".
    """
    return i18n.label("not_measured", lang)


# The three shapes a supplier-performance figure takes on a page. They live here, next
# to the token they fall back to, because every caller that renders a `float | None`
# was otherwise re-deriving the same conditional privately - and one of them getting it
# wrong prints an absence as a measurement, which is the defect this vocabulary exists
# to prevent. A *genuine* zero still renders as a number: that is a measurement.

def pct(rate: float | None, lang: str = "en") -> str:
    """A share as a percentage, or the words that say it was never observed."""
    return not_measured(lang) if rate is None else f"{rate * 100:.0f}%"


def days(value: float | None, lang: str = "en") -> str:
    """A duration in days, or the words that say it was never observed."""
    return not_measured(lang) if value is None else f"{value:.0f} days"


def ppm(value: float | None, lang: str = "en") -> str:
    """A defect rate in parts per million, or the words that say it was never observed."""
    return not_measured(lang) if value is None else f"{value:,.0f} PPM"


def money(value: float | None, lang: str = "en", *, symbol: str = "$") -> str:
    """An amount, or the words that say it was never observed.

    ``landed_cost(...).per_unit`` is ``None`` over zero units; printing ``$0.00/unit``
    there says the goods are free, which is the most expensive kind of wrong.
    """
    return not_measured(lang) if value is None else f"{symbol}{value:,.2f}"


def _visible(text: str) -> str:
    """``text`` with Unicode format characters (category "Cf" - zero-width
    space/joiner/word-joiner, the BOM, etc.) stripped, so a name made only of
    invisible characters doesn't pass a truthiness/``.strip()`` check."""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


@dataclass(frozen=True)
class Branding:
    """The identity a deck is presented under - who a client sees as having
    prepared their deliverable. Defaults to Kern's own (``DEFAULT_BRANDING``
    below); a partner reselling under the white-label/rev-share model (E6)
    supplies their own via ``ClientProfile.branding`` (``src/client_profile.py``).
    Scope: only the CONSOLIDATED package deck (``jobs/package_deliverable.py``)
    resolves and threads a client's custom branding in today - each individual
    tool's own deck in a package run, and the single-tool Orchestrator path,
    keep rendering this default (see ``scm_agent/packages.py``'s own docstring).

    ``logo_url``/``primary_color`` are referenced, never fetched: ``to_markdown``
    emits a Markdown image tag a viewer resolves client-side, and ``to_excel``
    writes the URL as plain text - this module never makes a network call
    rendering a deck, keeping it pure/deterministic (see the module docstring)
    and avoiding a server-side fetch of a partner-supplied URL. ``primary_color``
    is stored for a future richer (HTML/PDF) renderer; the current Markdown/XLSX
    decks don't apply it visually yet. A non-ASCII ``name`` renders fine in the
    UTF-8 files ``write_all`` produces, but breaks ``to_markdown``'s own
    ASCII/cp1252 console-print guarantee if a caller prints its return value
    directly (no current call site does - decks are always written to file).
    """

    name: str
    logo_url: str | None = None
    primary_color: str | None = None  # "#RRGGBB"

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _visible(self.name).strip():
            raise ValueError("branding.name is required")
        if self.primary_color is not None and not _HEX_COLOR_RE.fullmatch(self.primary_color):
            raise ValueError(f"branding.primary_color must be '#RRGGBB', got {self.primary_color!r}")


DEFAULT_BRANDING = Branding(name="Kern")


@dataclass(frozen=True)
class Finding:
    """A single result the client should act on; `impact` is the quantified $/%/days."""

    title: str
    detail: str
    impact: str = ""


@dataclass(frozen=True)
class Kpi:
    """A metric with its target and the rationale for why it was chosen."""

    name: str
    value: str
    target: str = ""
    rationale: str = ""


@dataclass(frozen=True)
class DataSource:
    """One row of the data-source map: a metric, where it came from, how often it refreshes."""

    field: str
    source: str
    cadence: str = ""


@dataclass(frozen=True)
class Deliverable:
    """A composed client deliverable. Empty sections are omitted on render."""

    title: str
    client: str
    summary: str
    findings: tuple[Finding, ...] = ()
    kpis: tuple[Kpi, ...] = ()
    data_sources: tuple[DataSource, ...] = ()
    recommendations: tuple[str, ...] = ()
    options: tuple = ()   # ranked ExecutionOptions (recommended first) - the action menu
    citations: tuple[str, ...] = ()
    # Book passages from the separate reading index (``src/connectors/lectura.py``),
    # rendered as their OWN section. They are NOT citations and must never be merged
    # into the field above: a passage has no ``node_id``, so ``filter_citations``
    # would reject it with reason - this field lives strictly DOWNSTREAM of that
    # gate, and nothing here ever enters the candidate pool. Empty by default, so
    # every deck that never populates it renders byte-for-byte as before
    # (``tests/test_deliverable_lecturas.py`` holds the two golden renders).
    readings: tuple[Reading, ...] = ()
    confidence: float | None = None
    residual: str = ""
    prepared: str = ""
    # Structural-scaffolding language (section headers, table columns, sheet
    # names) - see src/i18n.py. Defaults to "en", so a tool run on its own
    # renders exactly as before. Two callers opt in: jobs/package_deliverable.py's
    # CONSOLIDATED deck, and - since a Spanish package handing back English tool
    # decks is not a Spanish deliverable - scm_agent/packages.py, which passes
    # spec.lang to every registered deck whose build_deck accepts it (3 of ~37
    # today; scm_agent.packages.deck_accepts_lang is the live inventory).
    # This does NOT translate the content (summary/findings/KPI values etc.) -
    # only the scaffolding around it; see i18n.py's docstring for the boundary.
    lang: str = "en"
    # Who this deck is presented as prepared by - see Branding's own docstring.
    # Defaults to Kern's own identity, so every deck (all ~37 individual
    # tool decks AND the package deck) is branded out of the box with zero
    # caller changes. A partner's white-label identity is threaded in ONLY by
    # jobs/package_deliverable.py (via ClientProfile.branding). Note this is
    # NARROWER than ``lang`` above, which a package now also threads into the
    # individual tool decks: a white-label identity is a commercial decision per
    # deliverable, not a rendering detail that follows the package.
    branding: Branding = DEFAULT_BRANDING

    def to_markdown(self) -> str:
        """Render a professional, sectioned Markdown document (ASCII-only for cp1252 safety)."""
        L = lambda key: i18n.label(key, self.lang)  # noqa: E731
        out: list[str] = []
        if self.branding.logo_url:
            out += [f"![{self.branding.name}]({self.branding.logo_url})", ""]
        out.append(f"# {self.title} - {self.client}")
        if self.prepared:
            out.append(f"*{L('hdr_prepared_field')} {self.prepared}*")
        out.append("")

        if self.summary:
            out += [f"## {L('hdr_executive_summary')}", "", self.summary, ""]

        if self.findings:
            out += [f"## {L('hdr_key_findings')}", ""]
            for f in self.findings:
                line = f"- **{f.title}** - {f.detail}"
                if f.impact:
                    line += f" _(impact: {f.impact})_"
                out.append(line)
            out.append("")

        if self.recommendations:
            out += [f"## {L('hdr_recommendations')}", ""]
            out += [f"{i}. {r}" for i, r in enumerate(self.recommendations, 1)]
            out.append("")

        if self.options:
            out += [f"## {L('hdr_options')}", "", L("options_intro"), ""]
            for i, o in enumerate(self.options, 1):
                flag = L("recommended_flag") if getattr(o, "recommended", False) else ""
                out.append(f"{i}. **{o.label}**{flag} - {o.summary}")
                if getattr(o, "action", ""):
                    out.append(f"   - {L('action_label')}: {o.action}")
                if getattr(o, "tradeoffs", ""):
                    out.append(f"   - {L('tradeoff_label')}: {o.tradeoffs}")
            out.append("")

        if self.kpis:
            out += [f"## {L('hdr_kpis')}", "",
                    f"| {L('col_kpi')} | {L('col_value')} | {L('col_target')} | {L('col_why_it_matters')} |",
                    "|---|---|---|---|"]
            for k in self.kpis:
                out.append(f"| {k.name} | {k.value} | {k.target or '-'} | {k.rationale or '-'} |")
            out.append("")

        if self.data_sources:
            out += [f"## {L('hdr_data_sources')}", "", L("data_sources_intro"), "",
                    f"| {L('col_metric')} | {L('col_source')} | {L('col_refresh')} |", "|---|---|---|"]
            for d in self.data_sources:
                out.append(f"| {d.field} | {d.source} | {d.cadence or '-'} |")
            out.append("")

        if self.citations:
            out += [f"## {L('hdr_methodology')}", "", L("methodology_intro"), ""]
            out += [f"- {c}" for c in self.citations]
            out.append("")

        # Reading passages: after the citations section (they are a weaker, ungated
        # kind of grounding and must not be read as an extension of it) and before
        # the coverage block, which closes the document. The excerpt is quoted only
        # when there IS one - the connector allows a passage with a page but no body,
        # and an empty pair of quotes would assert a quotation nobody read. That case is
        # not rare: the connector also DROPS an excerpt it measured as unreadable
        # (`lectura.MAX_RELLENO_EXCERPT` - one book in the index has a destroyed PDF
        # glyph map), keeping book + page, which is complete provenance on its own.
        #
        # One line per passage, and nothing here re-checks that: `Reading.__post_init__`
        # refuses a line break and an over-cap excerpt at construction time, so the cap
        # (``lectura.MAX_EXCERPT_CHARS``) stays a single truth instead of being applied
        # twice with two different answers.
        if self.readings:
            out += [f"## {L('hdr_readings')}", "", L("readings_intro"), ""]
            for r in self.readings:
                line = f"- **{r.source}** {r.page_label}"
                if r.excerpt:
                    line += f' - "{r.excerpt}"'
                out.append(line)
            out.append("")

        # Coverage & handoff is always shown: it states confidence and the residual
        # human action, so no deliverable ever reads as "fully autonomous" when it isn't.
        out += [f"## {L('hdr_coverage_handoff')}", ""]
        if self.confidence is not None:
            out.append(f"{L('hdr_confidence_field')}: **{self.confidence * 100:.0f}%**.")
        out.append(self.residual or L("no_residual"))
        out.append("")

        out.append("---")
        out.append(f"_{L('footer_prepared_by')} {self.branding.name}_")

        return "\n".join(out).rstrip() + "\n"

    def to_excel(self, path: str | Path) -> Path:
        """Write the deliverable as a multi-sheet workbook (Summary/KPIs/Findings/Data Sources)."""
        from openpyxl import Workbook

        L = lambda key: i18n.label(key, self.lang)  # noqa: E731
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        wb = Workbook()

        ws = wb.active
        ws.title = L("sheet_summary")
        ws.append([L("hdr_title_field"), defuse_formula(self.title)])
        ws.append([L("hdr_client_field"), defuse_formula(self.client)])
        if self.prepared:
            ws.append([L("hdr_prepared_field"), defuse_formula(self.prepared)])
        if self.confidence is not None:
            ws.append([L("hdr_confidence_field"), f"{self.confidence * 100:.0f}%"])
        ws.append([L("branding_name_field"), defuse_formula(self.branding.name)])
        if self.branding.logo_url:
            ws.append([L("branding_logo_field"), defuse_formula(self.branding.logo_url)])
        ws.append([])
        ws.append([L("hdr_executive_summary")])
        ws.append([defuse_formula(self.summary)])
        if self.residual:
            ws.append([])
            ws.append([L("hdr_coverage_handoff")])
            ws.append([defuse_formula(self.residual)])

        if self.kpis:
            k = wb.create_sheet(L("sheet_kpis"))
            k.append([L("col_kpi"), L("col_value"), L("col_target"), L("col_why_it_matters")])
            for kpi in self.kpis:
                k.append([defuse_formula(kpi.name), kpi.value, kpi.target, defuse_formula(kpi.rationale)])

        if self.findings:
            fnd = wb.create_sheet(L("sheet_findings"))
            fnd.append([L("col_finding"), L("col_detail"), L("col_impact")])
            for f in self.findings:
                fnd.append([defuse_formula(f.title), defuse_formula(f.detail), f.impact])

        if self.data_sources:
            d = wb.create_sheet(L("sheet_data_sources"))
            d.append([L("col_metric"), L("col_source"), L("col_refresh")])
            for ds in self.data_sources:
                d.append([defuse_formula(ds.field), defuse_formula(ds.source), ds.cadence])

        if self.options:
            o = wb.create_sheet(L("sheet_options"))
            o.append([L("col_option"), L("col_recommended"), L("col_summary"),
                      L("action_label"), L("tradeoff_label")])
            for opt in self.options:
                o.append([opt.label, L("yes_flag") if getattr(opt, "recommended", False) else "",
                          opt.summary, getattr(opt, "action", ""), getattr(opt, "tradeoffs", "")])

        if self.citations:
            c = wb.create_sheet(L("sheet_citations"))
            c.append([L("col_source")])
            for cite in self.citations:
                c.append([cite])

        # Its own sheet, never extra rows on "Citations" - the same separation the
        # Markdown keeps. Row 1 carries ``readings_intro`` verbatim, above the header
        # row: a "Page (PDF)" column that travels alone in a spreadsheet (sorted,
        # filtered, pasted into a mail) is exactly how a client ends up opening the
        # printed book at the physical page and falsifying the citation themselves.
        # The excerpt keeps its LENGTH as it arrives: the copyright cap is the
        # connector's (``lectura.MAX_EXCERPT_CHARS``), enforced by
        # ``Reading.__post_init__`` when the value is built - a second cap here would be
        # a second truth about the same text.
        #
        # But it does NOT reach the cell raw. These are the first cells in this workbook
        # fed by text from another process (a third-party PDF), and openpyxl turns any
        # string starting with "=" into a live formula: the client then opens Excel and
        # sees ``#NAME?`` where the passage should be, i.e. the Markdown keeps the text
        # and the XLSX silently loses it. A book on inventory is full of lines that
        # survive ``_sanear`` starting with "=" or "-" ("= 1.65 x sigma x raiz L"), so
        # this is reachable from the real producer, not a contrived payload.
        # ``defuse_formula`` is the same single answer every other Excel writer in the
        # house already gives (``src/excel_export.py``, ``jobs/deliverables.py``,
        # ``jobs/price_intelligence.py``). Its cost is one visible leading apostrophe in
        # the cell - openpyxl writes it as literal text, not as the ``quotePrefix``
        # style - and one apostrophe next to the passage beats the passage being gone.
        if self.readings:
            r = wb.create_sheet(L("sheet_readings"))
            r.append([L("readings_intro")])
            r.append([L("readings_col_book"), L("readings_col_page"), L("readings_col_excerpt")])
            for reading in self.readings:
                r.append([defuse_formula(reading.source), defuse_formula(reading.page_label),
                          defuse_formula(reading.excerpt)])

        wb.save(out)
        return out

    def write_all(self, out_dir: str | Path) -> dict[str, Path]:
        """Write both the Markdown report and the XLSX workbook; return their paths."""
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        md = d / "deliverable.md"
        md.write_text(self.to_markdown(), encoding="utf-8")
        xlsx = self.to_excel(d / "deliverable.xlsx")
        return {"report": md, "workbook": xlsx}


def from_result(
    result: object,
    *,
    title: str,
    client: str = "Client",
    prepared: str = "",
    findings: tuple[Finding, ...] = (),
    kpis: tuple[Kpi, ...] = (),
    data_sources: tuple[DataSource, ...] = (),
    recommendations: tuple[str, ...] = (),
    residual: str = "",
) -> Deliverable:
    """Compose a Deliverable from a `scm_agent` JobResult plus caller-supplied detail.

    Reads the stable JobResult fields (`summary`, `confidence`, `citations`) without
    depending on orchestrator internals. Findings / KPIs / data-source map come from
    the caller (the tool that knows its own numbers). `residual` defaults to the
    guided outcome's summary when present, so the handoff block is populated.
    """
    summary = getattr(result, "summary", "") or ""
    confidence = getattr(result, "confidence", None)
    citations = tuple(getattr(result, "citations", ()) or ())
    if not residual:
        guided = getattr(result, "guided", None)
        residual = getattr(guided, "summary", "") or ""
    return Deliverable(
        title=title,
        client=client,
        summary=summary,
        findings=findings,
        kpis=kpis,
        data_sources=data_sources,
        recommendations=recommendations,
        citations=citations,
        confidence=confidence,
        residual=residual,
        prepared=prepared,
    )
