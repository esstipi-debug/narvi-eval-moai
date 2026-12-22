"""Emit signed blind-count/1 fixtures using Mellon's InboundDeliveryFSM in an isolated subprocess."""

from __future__ import annotations

import argparse
import json
import os
import subprocess  # noqa: S404
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

DEFAULT_MELLON_REPO = Path(
    os.environ.get("NARVI_MELLON_REPO")
    or str(Path(__file__).resolve().parents[3] / "mellon")
)

# S1 physical count specifications matching S1 Postgres stock quants:
# (sku, manifest_expected_qty, counted_qty)
S1_PHYSICAL_COUNTS: tuple[tuple[str, int, int], ...] = (
    ("SKU-004", 180, 195),  # HIDDEN_STOCK (+15) -> DISCREPANCY_HOLD
    ("SKU-001", 60, 52),  # PHANTOM_STOCK (-8) -> DISCREPANCY_HOLD
    ("SKU-010", 5, 5),  # MATCH -> CLEARED_COMPLETE
    ("SKU-011", 8, 8),  # MATCH -> CLEARED_COMPLETE
    ("SKU-012", 2, 2),  # MATCH -> CLEARED_COMPLETE
)


def _run_mellon_worker(out_path: Path) -> int:
    """Execute inside isolated subprocess with PYTHONPATH=<mellon_repo>."""
    from core_event_contracts import BlindCycleCountEvent, YardGateEvent, compute_hmac_proof
    from inbound_fsm_guardrail import InboundDeliveryFSM

    raw_key = os.environ.get("CHAOS_BLIND_HMAC_KEY", "")
    secret_bytes = raw_key.encode("utf-8")
    if len(secret_bytes) < 16:
        raise ValueError("CHAOS_BLIND_HMAC_KEY must be at least 16 UTF-8 bytes")

    base_ts = datetime.now(timezone.utc) - timedelta(seconds=30)
    records: list[dict[str, Any]] = []

    for idx, (sku, expected_qty, counted_qty) in enumerate(S1_PHYSICAL_COUNTS):
        delivery_id = f"DEL-S1-{sku}"
        fsm = InboundDeliveryFSM(delivery_id=delivery_id, hmac_secret=secret_bytes)
        offset = idx * 5

        for step, state in enumerate(("GATE_ARRIVED", "WEIGHED_IN", "UNLOADING_ACTIVE"), start=1):
            ts = base_ts + timedelta(seconds=offset + step)
            draft_ev = YardGateEvent(
                transaction_id=f"TX-MLN-{sku}-GATE0{step}",
                delivery_id=delivery_id,
                truck_license_plate="TRK2026",
                carrier_id="CARRIER-01",
                latitude=Decimal("0.0"),
                longitude=Decimal("0.0"),
                geofence_id="DOCK-WH01",
                telemetry_timestamp=ts,
                is_transponder_active=True,
                optical_plate_scan_match=True,
                scale_weight_kg=Decimal("12500.00"),
                cryptographic_signature="0" * 64,
            )
            sig = compute_hmac_proof(secret_bytes, draft_ev.canonical_signing_payload())
            signed_ev = draft_ev.model_copy(update={"cryptographic_signature": sig})
            fsm.transition_to(state, signed_ev)

        t_count = base_ts + timedelta(seconds=offset + 4)
        bin_loc = "WH/Stock"
        blind_token = compute_hmac_proof(secret_bytes, f"{bin_loc}|{sku}|{expected_qty}")
        blind_ev = BlindCycleCountEvent(
            transaction_id=f"TX-MLN-{sku}-BLIND01",
            delivery_id=delivery_id,
            bin_location=bin_loc,
            sku_scanned=sku,
            counted_quantity=counted_qty,
            manifest_expected_units=expected_qty,
            rf_device_id="RF-DOCK-01",
            scan_timestamp=t_count,
            blind_token_hash=blind_token,
        )
        target_state = "DISCREPANCY_HOLD" if counted_qty != expected_qty else "CLEARED_COMPLETE"
        fsm.transition_to(target_state, blind_ev)
        actual_state = fsm.get_current_state()

        records.append(
            {
                "transaction_id": blind_ev.transaction_id,
                "delivery_id": blind_ev.delivery_id,
                "bin_location": blind_ev.bin_location,
                "sku": blind_ev.sku_scanned,
                "counted_qty": blind_ev.counted_quantity,
                "manifest_expected_qty": blind_ev.manifest_expected_units,
                "rf_device_id": blind_ev.rf_device_id,
                "scan_timestamp_utc": t_count.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "blind_token_hmac": blind_ev.blind_token_hash,
                "fsm_state": actual_state,
            }
        )

    pack = {
        "schema_version": "blind-count/1",
        "provenance_tag": "SYNTHETIC",
        "hmac_key_env": "CHAOS_BLIND_HMAC_KEY",
        "records": records,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(pack, indent=2) + "\n", encoding="utf-8", newline="\n")
    return 0


def emit_mellon_blind_counts(
    out_path: Path,
    *,
    hmac_key: str,
    mellon_repo: Path = DEFAULT_MELLON_REPO,
) -> dict[str, Any]:
    """Spawn an isolated Python subprocess against Mellon to emit blind_counts.json."""
    if len(hmac_key.encode("utf-8")) < 16:
        raise ValueError("hmac_key must be at least 16 UTF-8 bytes")
    if not mellon_repo.is_dir():
        raise FileNotFoundError(f"Mellon repository not found: {mellon_repo}")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(mellon_repo)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CHAOS_BLIND_HMAC_KEY"] = hmac_key

    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(Path(__file__).resolve()), "--worker", "--out", str(out_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Mellon fixture emitter failed (rc={proc.returncode}):\n"
            f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        )
    data = json.loads(out_path.read_text(encoding="utf-8"))
    return {
        "out_path": str(out_path),
        "schema_version": data["schema_version"],
        "provenance_tag": data["provenance_tag"],
        "record_count": len(data["records"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emit Mellon blind-count/1 fixture.")
    parser.add_argument("--out", type=Path, required=True, help="Destination blind_counts.json path")
    parser.add_argument("--mellon-repo", type=Path, default=DEFAULT_MELLON_REPO)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker:
        return _run_mellon_worker(args.out)

    hmac_key = os.environ.get("CHAOS_BLIND_HMAC_KEY", "")
    info = emit_mellon_blind_counts(args.out, hmac_key=hmac_key, mellon_repo=args.mellon_repo)
    print(json.dumps(info, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
