"""Politica de borde (``nosilo_core.edge_policy``): la banda que calibra el dueno, dentro de la carta
que firma el ejecutivo.

Fuente: *The Deployment Chasm*, §5.1 (el Edge-Policy Owner calibra bandas de tolerancia) y la fila
"4. Commit" de los cuatro niveles de autoridad (lo que pasa directo lo hace bajo una autorizacion
permanente firmada por un ejecutivo nombrado, dentro de limites de perdida). Lo que se prueba aca es
la parte determinista: que pasa directo, que va a la cola y por que.
"""
from __future__ import annotations

import json

import pytest

from nosilo_core import edge_policy, writeback
from nosilo_core.edge_policy import (
    Charter,
    EdgePolicy,
    EdgePolicyStore,
    Envelope,
    apply_calibration,
    evaluate,
    load_policy,
    propose_calibration,
    tightens,
    validate_policy,
)


def _charter(**overrides) -> Charter:
    values = dict(charter_id="C1", signed_by="a.rojas", version=1, max_loss=3000.0,
                  fields=frozenset({"reorder_point", "safety_stock"}))
    values.update(overrides)
    return Charter(**values)


def _band(**overrides) -> Envelope:
    values = dict(field="reorder_point", owner="m.rios", version=2, min_review_seconds=20.0,
                  max_pct_change=0.20, max_loss=1500.0)
    values.update(overrides)
    return Envelope(**values)


def _policy(*bands: Envelope, charter: Charter | None = None) -> EdgePolicy:
    bands = bands or (_band(),)
    return EdgePolicy(charter=charter or _charter(), envelopes={b.field: b for b in bands})


def _changeset(before, after, *, field="reorder_point", tier=writeback.TIER_REVERSIBLE):
    store = writeback.InMemoryStore({"SKU-A": {field: before}})
    return writeback.stage(store, "erp", {"SKU-A": {field: after}}, risk_tier=tier, idempotency_key="k1")


# ---- evaluate(): que pasa directo y que va a la cola -----------------------------


def test_evaluate_in_band_passes_straight_through_citing_charter_and_band():
    verdict = evaluate(_changeset(100, 110), _policy(), exposure=500.0)

    assert verdict.straight_through is True
    assert verdict.breaches == ()
    assert verdict.authority == "carta C1@v1 (firma a.rojas); banda reorder_point@v2 (dueno m.rios)"
    assert verdict.min_review_seconds == 20.0


def test_evaluate_pct_over_band_is_a_breach():
    verdict = evaluate(_changeset(100, 130), _policy(), exposure=500.0)

    assert verdict.straight_through is False
    assert verdict.authority is None
    assert any("variacion 30% supera el tope 20%" in b for b in verdict.breaches)


def test_evaluate_abs_over_band_is_a_breach():
    policy = _policy(_band(max_pct_change=None, max_abs_change=5.0))

    verdict = evaluate(_changeset(100, 110), policy, exposure=10.0)

    assert verdict.straight_through is False
    assert any("supera el tope absoluto 5" in b for b in verdict.breaches)


def test_evaluate_field_without_band_is_a_breach():
    verdict = evaluate(_changeset(9.9, 10.5, field="price"), _policy(), exposure=1.0)

    assert verdict.straight_through is False
    assert any("SKU-A.price: sin banda para el campo" in b for b in verdict.breaches)


def test_evaluate_bool_is_not_numeric():
    verdict = evaluate(_changeset(100, True), _policy(), exposure=1.0)

    assert verdict.straight_through is False
    assert any("valor no numerico" in b for b in verdict.breaches)


def test_evaluate_pct_without_base_is_a_breach():
    verdict = evaluate(_changeset(0, 10), _policy(), exposure=1.0)

    assert verdict.straight_through is False
    assert any("sin valor previo distinto de cero" in b for b in verdict.breaches)


def test_evaluate_irreversible_never_passes_straight_through():
    verdict = evaluate(_changeset(100, 105, tier=writeback.TIER_IRREVERSIBLE), _policy(), exposure=1.0)

    assert verdict.straight_through is False
    assert any("riesgo irreversible: siempre firma humana" in b for b in verdict.breaches)


def test_evaluate_without_exposure_never_passes_straight_through():
    verdict = evaluate(_changeset(100, 105), _policy(), exposure=None)

    assert verdict.straight_through is False
    assert "exposicion no informada: no puede pasar directo" in verdict.breaches


def test_evaluate_exposure_over_the_lowest_limit_is_a_breach():
    verdict = evaluate(_changeset(100, 105), _policy(), exposure=2000.0)

    assert verdict.straight_through is False
    assert any("exposicion 2000 supera el limite 1500" in b for b in verdict.breaches)


def test_evaluate_charter_limit_applies_when_the_band_has_none():
    verdict = evaluate(_changeset(100, 105), _policy(_band(max_loss=None)), exposure=3500.0)

    assert verdict.straight_through is False
    assert any("exposicion 3500 supera el limite 3000" in b for b in verdict.breaches)


def test_evaluate_negative_exposure_is_a_breach():
    verdict = evaluate(_changeset(100, 105), _policy(), exposure=-1.0)

    assert verdict.straight_through is False
    assert any("exposicion invalida" in b for b in verdict.breaches)


def test_evaluate_fails_closed_when_policy_is_invalid():
    loose = _policy(_band(max_loss=4000.0))

    verdict = evaluate(_changeset(100, 105), loose, exposure=10.0)

    assert verdict.straight_through is False
    assert verdict.breaches[0].startswith("politica invalida:")


def test_min_review_is_the_largest_of_the_touched_bands():
    policy = _policy(_band(), _band(field="safety_stock", min_review_seconds=45.0))
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100, "safety_stock": 40}})
    cs = writeback.stage(store, "erp", {"SKU-A": {"reorder_point": 110, "safety_stock": 44}},
                         risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="k2")

    verdict = evaluate(cs, policy, exposure=10.0)

    assert verdict.straight_through is True
    assert verdict.min_review_seconds == 45.0
    assert "banda reorder_point@v2 (dueno m.rios); banda safety_stock@v2 (dueno m.rios)" in verdict.authority


# ---- validate_policy(): el dueno achica, nunca pasa la carta ---------------------


def test_validate_policy_rejects_a_band_looser_than_the_charter():
    errors = validate_policy(_policy(_band(max_loss=4000.0)))

    assert any("supera la carta C1" in e for e in errors)


def test_validate_policy_rejects_a_field_outside_the_charter():
    errors = validate_policy(_policy(_band(field="price")))

    assert any("banda price: el campo no esta en la carta C1" in e for e in errors)


def test_validate_policy_rejects_negative_values():
    errors = validate_policy(_policy(_band(min_review_seconds=-1.0, max_pct_change=-0.1)))

    assert any("min_review_seconds" in e for e in errors)
    assert any("max_pct_change" in e for e in errors)


def test_validate_policy_accepts_a_band_within_the_charter():
    assert validate_policy(_policy()) == []


# ---- tightens(): que cuenta como ajuste a la baja --------------------------------


def test_tightens_when_every_limit_is_equal_or_stricter():
    assert tightens(_band(), _band(max_pct_change=0.15, max_loss=1000.0, min_review_seconds=30.0))


def test_loosening_any_limit_is_not_tightening():
    assert not tightens(_band(), _band(max_pct_change=0.25))
    assert not tightens(_band(), _band(max_loss=None))
    assert not tightens(_band(), _band(min_review_seconds=10.0))


def test_changing_owner_or_field_is_not_tightening():
    assert not tightens(_band(), _band(owner="otra.persona"))
    assert not tightens(_band(), _band(field="safety_stock"))


# ---- load_policy(): archivo ausente = sin gobierno; archivo roto = error fuerte --


def _write_policy(path, *, envelopes=None, charter=None):
    doc = {
        "charter": charter or {"charter_id": "C1", "signed_by": "a.rojas", "version": 1,
                               "max_loss": 3000, "min_review_seconds": 0, "fields": ["reorder_point"]},
        "envelopes": envelopes if envelopes is not None else {
            "reorder_point": {"owner": "m.rios", "version": 2, "min_review_seconds": 20,
                              "max_abs_change": None, "max_pct_change": 0.2, "max_loss": 1500},
        },
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_load_policy_missing_file_is_ungoverned(tmp_path):
    assert load_policy(tmp_path / "no_existe.json") is None


def test_load_policy_reads_charter_and_bands(tmp_path):
    policy = load_policy(_write_policy(tmp_path / "politica.json"))

    assert policy.charter == Charter(charter_id="C1", signed_by="a.rojas", version=1, max_loss=3000.0,
                                     fields=frozenset({"reorder_point"}))
    assert policy.envelopes["reorder_point"] == Envelope(field="reorder_point", owner="m.rios", version=2,
                                                          min_review_seconds=20.0, max_abs_change=None,
                                                          max_pct_change=0.2, max_loss=1500.0)


def test_load_policy_rejects_malformed_file(tmp_path):
    broken = tmp_path / "rota.json"
    broken.write_text("{no es json", encoding="utf-8")
    with pytest.raises(ValueError, match="politica de borde invalida"):
        load_policy(broken)

    missing_owner = _write_policy(tmp_path / "sin_dueno.json",
                                  envelopes={"reorder_point": {"version": 1, "min_review_seconds": 0}})
    with pytest.raises(ValueError, match="politica de borde invalida"):
        load_policy(missing_owner)


# ---- calibracion: un changeset firmado, con deshacer -----------------------------


def test_tightening_applies_without_signature_and_bumps_the_version(tmp_path):
    store = EdgePolicyStore(_write_policy(tmp_path / "politica.json"))

    cs = propose_calibration(store, "reorder_point", {"max_pct_change": 0.15}, requested_by="m.rios")
    result = apply_calibration(store, cs, requested_by="m.rios")

    assert result.applied is True
    band = store.policy().envelopes["reorder_point"]
    assert (band.max_pct_change, band.version) == (0.15, 3)
    assert store.audit_entry(cs.idempotency_key).approved_by == "ajuste a la baja por m.rios"


def test_loosening_needs_the_owners_signed_approval(tmp_path):
    store = EdgePolicyStore(_write_policy(tmp_path / "politica.json"))
    cs = propose_calibration(store, "reorder_point", {"max_pct_change": 0.25}, requested_by="m.rios")

    with pytest.raises(writeback.WritebackRefused):
        apply_calibration(store, cs, requested_by="m.rios")
    assert store.policy().envelopes["reorder_point"].max_pct_change == 0.2

    approval = writeback.approve(cs, "m.rios")
    result = apply_calibration(store, cs, requested_by="m.rios", approval=approval)

    assert result.applied is True
    assert store.policy().envelopes["reorder_point"].max_pct_change == 0.25
    assert store.audit_entry(cs.idempotency_key).approved_by == "m.rios"


def test_loosening_signed_by_someone_else_is_refused(tmp_path):
    store = EdgePolicyStore(_write_policy(tmp_path / "politica.json"))
    cs = propose_calibration(store, "reorder_point", {"max_pct_change": 0.25}, requested_by="m.rios")

    with pytest.raises(ValueError, match="la firma tiene que ser del dueno"):
        apply_calibration(store, cs, requested_by="m.rios", approval=writeback.approve(cs, "otra.persona"))


def test_only_the_owner_calibrates_the_band(tmp_path):
    store = EdgePolicyStore(_write_policy(tmp_path / "politica.json"))

    with pytest.raises(ValueError, match="solo el dueno de la banda"):
        propose_calibration(store, "reorder_point", {"max_pct_change": 0.1}, requested_by="otra.persona")


def test_calibration_beyond_the_charter_is_refused(tmp_path):
    store = EdgePolicyStore(_write_policy(tmp_path / "politica.json"))

    with pytest.raises(ValueError, match="carta C1"):
        propose_calibration(store, "reorder_point", {"max_loss": 4000}, requested_by="m.rios")


def test_calibration_of_an_unknown_band_is_refused(tmp_path):
    store = EdgePolicyStore(_write_policy(tmp_path / "politica.json"))

    with pytest.raises(ValueError, match="no hay banda para el campo price"):
        propose_calibration(store, "price", {"max_pct_change": 0.1}, requested_by="m.rios")


def test_calibration_rolls_back_to_the_previous_version(tmp_path):
    path = _write_policy(tmp_path / "politica.json")
    store = EdgePolicyStore(path)
    cs = propose_calibration(store, "reorder_point", {"max_pct_change": 0.15}, requested_by="m.rios")
    apply_calibration(store, cs, requested_by="m.rios")

    store.rollback(cs.idempotency_key)

    band = load_policy(path).envelopes["reorder_point"]
    assert (band.max_pct_change, band.version) == (0.2, 2)


def test_apply_calibration_revalidates_a_hand_built_changeset(tmp_path):
    store = EdgePolicyStore(_write_policy(tmp_path / "politica.json"))
    hand_built = writeback.Changeset(
        edge_policy.TARGET,
        (writeback.Change("reorder_point", "max_pct_change", 0.2, float("nan")),
         writeback.Change("reorder_point", "version", 2, 3)),
        writeback.TIER_REVERSIBLE, "k-nan",
    )

    with pytest.raises(ValueError, match="no cabe en la carta C1"):
        apply_calibration(store, hand_built, requested_by="m.rios")
    assert store.policy().envelopes["reorder_point"].max_pct_change == 0.2


def test_store_refuses_to_write_the_owner_or_unknown_fields(tmp_path):
    path = _write_policy(tmp_path / "politica.json")
    store = EdgePolicyStore(path)
    takeover = writeback.stage(store, edge_policy.TARGET, {"reorder_point": {"owner": "intruso"}},
                               risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="k-owner")

    with pytest.raises(ValueError, match="eso no se calibra"):
        writeback.apply(store, takeover, now=0.0, auto_apply_reversible=True)
    assert load_policy(path).envelopes["reorder_point"].owner == "m.rios"


# ---- piso de revision y firmantes de la carta --------------------------------------


def test_an_unbanded_change_gets_the_charter_review_floor():
    policy = _policy(charter=_charter(min_review_seconds=60.0))

    verdict = evaluate(_changeset(9.9, 10.5, field="price"), policy, exposure=1.0)

    assert verdict.min_review_seconds == 60.0


def test_the_band_review_wins_when_it_is_stricter_than_the_floor():
    verdict = evaluate(_changeset(100, 110), _policy(charter=_charter(min_review_seconds=5.0)), exposure=1.0)

    assert verdict.min_review_seconds == 20.0


def test_an_invalid_policy_gets_the_strictest_review_it_declares():
    loose = _policy(_band(max_loss=4000.0, min_review_seconds=90.0), charter=_charter(min_review_seconds=10.0))

    verdict = evaluate(_changeset(100, 105), loose, exposure=10.0)

    assert verdict.straight_through is False
    assert verdict.min_review_seconds == 90.0


def test_validate_policy_rejects_a_bad_floor_or_an_empty_signer():
    errors = validate_policy(_policy(charter=_charter(min_review_seconds=-1.0, signers=frozenset({" "}))))

    assert any("carta C1: min_review_seconds" in e for e in errors)
    assert any("carta C1: firmante vacio" in e for e in errors)


def test_load_policy_reads_the_floor_and_the_signers(tmp_path):
    path = _write_policy(tmp_path / "politica.json", charter={
        "charter_id": "C1", "signed_by": "a.rojas", "version": 1, "max_loss": 3000, "min_review_seconds": 45,
        "fields": ["reorder_point"], "signers": ["c.mora", "j.perez"],
    })

    charter = load_policy(path).charter

    assert charter.min_review_seconds == 45.0
    assert charter.signers == frozenset({"c.mora", "j.perez"})


def test_load_policy_requires_the_charter_review_floor(tmp_path):
    path = _write_policy(tmp_path / "politica.json", charter={
        "charter_id": "C1", "signed_by": "a.rojas", "version": 1, "max_loss": 3000, "fields": ["reorder_point"],
    })

    with pytest.raises(ValueError, match="min_review_seconds"):
        load_policy(path)


def test_two_changes_to_the_same_cell_are_a_breach():
    chained = writeback.Changeset("erp", (
        writeback.Change("SKU-A", "reorder_point", 100, 115),
        writeback.Change("SKU-A", "reorder_point", 115, 130),
    ), writeback.TIER_REVERSIBLE, "k-cadena")

    verdict = evaluate(chained, _policy(), exposure=10.0)

    assert verdict.straight_through is False
    assert any("mas de un cambio sobre el mismo dato" in b for b in verdict.breaches)


def test_a_huge_integer_is_a_breach_not_a_crash():
    verdict = evaluate(_changeset(100, 10**400), _policy(), exposure=1.0)

    assert verdict.straight_through is False
    assert any("valor no numerico" in b for b in verdict.breaches)


def test_zero_to_false_is_not_a_noop():
    verdict = evaluate(_changeset(0, False), _policy(), exposure=1.0)

    assert verdict.straight_through is False
    assert any("valor no numerico" in b for b in verdict.breaches)


def test_a_required_policy_that_is_missing_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="no hay politica de borde"):
        load_policy(tmp_path / "no_existe.json", required=True)


def test_store_has_no_policy_until_the_file_exists(tmp_path):
    assert EdgePolicyStore(tmp_path / "todavia_no.json").policy() is None


def test_module_names_its_source_in_the_docstring():
    assert "Deployment Chasm" in (edge_policy.__doc__ or "")
