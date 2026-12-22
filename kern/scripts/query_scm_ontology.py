"""Interactive read-only CLI for the formal Supply Chain ontology.

Usage:
  python scripts/query_scm_ontology.py --diagnose bullwhip_effect
  python scripts/query_scm_ontology.py --tradeoffs just_in_time
  python scripts/query_scm_ontology.py --assumptions material_requirements_planning
  python scripts/query_scm_ontology.py --class economic_order_quantity
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scm_agent.knowledge import KnowledgeBase  # noqa: E402
from scm_agent.scm_ontology import ScmOntology  # noqa: E402

ONTOLOGY_JSON = REPO / "knowledge" / "scm-books" / "scm_ontology.json"


def _cmd_brief(brief_text: str) -> int:
    kb = KnowledgeBase(ontology_path=ONTOLOGY_JSON)
    ctx = kb.ontology_context((), brief_text)
    print(f"=== Brief Ontological Context: {brief_text!r} ===")
    if not ctx.matched_concepts:
        print("  (no matched concepts)")
        return 0
    print("Matched concepts:")
    for qid, label, scm_cls in ctx.matched_concepts:
        print(f"  - {label} ({qid}) [{scm_cls}]")
    if ctx.tradeoffs:
        print("Trade-offs:")
        for src_label, to in ctx.tradeoffs:
            print(f"  - {src_label} <-> {to.other_label}: {to.rationale}")
    if ctx.fragile_assumptions:
        print("Fragile assumptions:")
        for src_label, a in ctx.fragile_assumptions:
            print(f"  - {src_label} assumes {a.target_label}: {a.rationale}")
    if ctx.narvi_warnings:
        print("NARVI warnings:")
        for src_label, b in ctx.narvi_warnings:
            print(f"  - {src_label} [{b.relation}] {b.narvi_id}: {b.rationale}")
    return 0


def _cmd_class(ont: ScmOntology, query: str) -> int:
    nid = ont.resolve_id(query)
    cls = ont.class_of(query)
    if not cls:
        print(f"Not found: {query}", file=sys.stderr)
        return 1
    print(f"{nid} -> class={cls} | label={ont.label_of(nid)}")
    mods = ont.kern_modules_for(nid)
    if mods:
        print("Kern modules:", ", ".join(mods))
    return 0


def _cmd_tradeoffs(ont: ScmOntology, query: str) -> int:
    nid = ont.resolve_id(query)
    if not nid:
        print(f"Not found: {query}", file=sys.stderr)
        return 1
    tos = ont.tradeoffs(nid)
    print(f"Trade-offs for {ont.label_of(nid)} ({nid}):")
    if not tos:
        print("  (none)")
    for t in tos:
        print(f"  <-> {t.other_label} [{t.other_class}]: {t.rationale}")
    return 0


def _cmd_assumptions(ont: ScmOntology, query: str) -> int:
    nid = ont.resolve_id(query)
    if not nid:
        print(f"Not found: {query}", file=sys.stderr)
        return 1
    assumps = ont.assumptions_of(nid)
    print(f"Fragile assumptions of {ont.label_of(nid)} ({nid}):")
    if not assumps:
        print("  (none)")
    for a in assumps:
        print(f"  -> {a.target_label} [{a.target_class}]: {a.rationale}")
    return 0


def _cmd_diagnose(ont: ScmOntology, query: str) -> int:
    diag = ont.diagnose(query)
    if diag is None:
        print(f"Pathology not found (or not classified as Pathology): {query}", file=sys.stderr)
        return 1
    print(f"=== SCM Diagnosis: {diag.pathology_label} ({diag.pathology_id}) ===")
    print("Causes:")
    for c in diag.causes:
        print(f"  - {ont.label_of(c)} ({c})")
    print("Measured by:")
    for m in diag.measured_by:
        print(f"  - {ont.label_of(m)} ({m})")
    print("Mitigated by (direct + PART_OF+ inherited):")
    for lv in diag.mitigated_by:
        print(f"  - {ont.label_of(lv)} ({lv})")
        for t in diag.mitigation_tradeoffs.get(lv, ()):
            print(f"      trade-off <-> {t.other_label}: {t.rationale}")
        for a in diag.fragile_assumptions.get(lv, ()):
            print(f"      assumes -> {a.target_label}: {a.rationale}")
    print("Kern implementations:")
    for mod in diag.kern_modules:
        print(f"  - {mod}")
    print("NARVI links / Deployment Chasm warnings:")
    for b in diag.narvi_links:
        print(f"  - [{b.relation}] {b.narvi_id}: {b.rationale}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Query the formal SCM ontology (read-only).")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--diagnose", metavar="PATHOLOGY", help="Full SCM Manager diagnosis of a pathology.")
    group.add_argument("--tradeoffs", metavar="CONCEPT", help="Symmetric trade-offs for a lever/model/metric.")
    group.add_argument("--assumptions", metavar="CONCEPT", help="Fragile assumptions required by a method/lever.")
    group.add_argument("--class", dest="cls_query", metavar="CONCEPT", help="Closed SCM class of a concept.")
    group.add_argument("--brief", metavar="TEXT", help="Plain-language brief -> SCM trade-offs, fragile assumptions & NARVI warnings.")
    args = parser.parse_args(argv)

    if args.brief:
        return _cmd_brief(args.brief)

    ont = ScmOntology.from_file(ONTOLOGY_JSON)
    if args.cls_query:
        return _cmd_class(ont, args.cls_query)
    if args.tradeoffs:
        return _cmd_tradeoffs(ont, args.tradeoffs)
    if args.assumptions:
        return _cmd_assumptions(ont, args.assumptions)
    return _cmd_diagnose(ont, args.diagnose)


if __name__ == "__main__":
    raise SystemExit(main())
