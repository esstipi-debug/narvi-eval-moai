"""Per-client parameter profile — durable, client-wide cost/capacity defaults.

Closes the gap between a one-off ``params`` override and the engine's generic
hardcoded defaults (0.95 service level, 0.25 holding rate, $75 order cost, ...):
an analyst records a client's real numbers once via :func:`upsert_profile`, and
every later run for that client reuses them through :func:`merge_params`.

Not a connector to a client's own system of record — see ``nosilo_core/writeback.py``
for that. This is Kern's own local operating data about a client, so it
carries none of the risk-tier/approval ceremony writeback does.

Resolution priority (highest first), enforced by the caller via
``merge_params``: explicit per-call ``params`` > this profile > the client's
industry pack (``src.vertical_profile``, keyed on this profile's ``vertical``
field) > the engine's own hardcoded default.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
import unicodedata
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # import-only: src.vertical_profile imports THIS module at
    # runtime (for _require_positive_finite), so a runtime import back would
    # be a cycle. `from __future__ import annotations` keeps the hint a string.
    from src.vertical_profile import VerticalProfile

from src.deliverable import Branding
from src.hats import HAT_KEYS

DEFAULT_CLIENTS_ROOT = Path("clients")

SCHEMA_VERSION = 1

# Provenance of a profile's numbers. Free text is rejected so a future
# "operator-confirmed vs machine-inferred" branch can trust the label.
VALID_SOURCES = frozenset({"manual", "elicited", "csv_inferred"})

# Placeholder labels that anonymous/unlabeled callers collapse to
# (JobRequest.client's own default and the webapp's blank-field fallback; the
# MCP surface's default client_label). They carry no real tenant identity, so a
# profile keyed on them would be shared by every unrelated caller — see
# is_generic_client_label().
GENERIC_CLIENT_LABEL = "Client"
_GENERIC_SLUGS = frozenset({"client", "mcp-client"})

_SLUG_COLLAPSE_RE = re.compile(r"[^a-z0-9]+")

# upsert_profile is last-writer-wins across processes (no cross-process lock);
# concurrent upserts for the same client can drop each other's fields. Fine for
# the single-operator workflow this serves — revisit before multi-writer use.


def slugify_client_id(name: str) -> str:
    """Stable, filesystem-safe key derived from a display name.

    Accents transliterate instead of vanishing ("Café" -> "cafe",
    "Ñandú SA" -> "nandu-sa") so distinct Spanish client names don't collide.
    Raises ``ValueError`` if nothing alphanumeric survives (all-punctuation or
    non-Latin-script names) — callers treat that as "this label has no profile".
    """
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_COLLAPSE_RE.sub("-", ascii_name.strip().lower()).strip("-")
    if not slug:
        raise ValueError(f"client name yields an empty slug: {name!r}")
    return slug


def is_generic_client_label(name: str) -> bool:
    """Whether ``name`` slugifies to a placeholder label (case/whitespace-insensitive).

    A trust-boundary check, not cosmetics: these labels carry no real tenant
    identity, so they must never resolve to (or persist) a shared profile.
    """
    try:
        return slugify_client_id(name) in _GENERIC_SLUGS
    except ValueError:
        return False


def _require_positive_finite(value: float | None, field_name: str) -> None:
    if value is not None and not (math.isfinite(value) and value > 0):
        raise ValueError(f"{field_name} must be a finite number > 0")


@dataclass(frozen=True)
class WarehouseCapacity:
    """A physical storage limit. Stored for now; not yet enforced as a hard
    constraint by the optimization engine (see CAPABILITY_EXPANSION_PLAN for
    the capacitated-allocation follow-up) — ``unit`` is free-form ("m3",
    "pallets", "sku_slots") because it is not yet interpreted by any model.
    """

    value: float
    unit: str

    def __post_init__(self) -> None:
        _require_positive_finite(self.value, "warehouse_capacity.value")
        if not self.unit.strip():
            raise ValueError("warehouse_capacity.unit is required")


@dataclass(frozen=True)
class ClientProfile:
    """Durable per-client parameters, loaded once and reused across runs."""

    client_id: str
    display_name: str
    schema_version: int = SCHEMA_VERSION
    currency: str | None = None
    service_level: float | None = None
    holding_rate: float | None = None
    order_cost: float | None = None
    lead_time_days: float | None = None
    # Price floor as a MARKUP fraction over landed cost (not a gross margin):
    # src/price_optimizer.py computes floor_price = landed_cost * (1 + this).
    # Beats the vertical pack's value, per merge_params' asymmetry -- a number an
    # operator recorded for THIS client outranks an industry default.
    min_margin_pct: float | None = None
    warehouse_capacity: WarehouseCapacity | None = None
    # Per-area tolerance for the cross_impact tool (spec 2026-07-31, sec 5.2).
    # Keys are exactly src.hats.HAT_KEYS; values are the maximum tolerated
    # DETERIORATION in that area's own headline-KPI units, always positive:
    #   comprador -> effective_unit_cost (usd/unit)   planner -> policy_cost (usd/yr)
    #   cfo       -> capital_charge_usd (usd/yr)      comercial -> fill_rate (fraction)
    #   transporte -> freight_per_unit_usd (usd/unit)
    # A PARTIAL dict is legal and intended: an area with no threshold comes out
    # NO_EVALUABLE rather than silently taking an assumed tolerance. A declared
    # transporte threshold is NOT enough on its own, though: that area also needs
    # a unit weight and a lane distance to be measurable at all, and without them
    # it stays NO_EVALUABLE no matter what tolerance is recorded here. Unlike
    # warehouse_capacity this IS included in as_params() - it is a plain dict of
    # floats, so it does not break JSON-serializing the merged params.
    objection_thresholds: dict[str, float] | None = None
    # La promesa de entrega que el CLIENTE declara, en dias habiles desde la fecha de
    # orden: canal -> dias, con "*" como canal por defecto. Existe porque Unleashed y
    # Cin7 Core dejan la fecha pactada vacia en casi todo el libro, y sin fecha
    # prometida no hay OTIF -- justo el numero que el producto dice medir. Se pregunta
    # UNA vez, en la llamada ("¿en cuanto se comprometen a despachar?"), y queda aca.
    #
    # Es `client_reported`, no medido, y el motor lo trata asi: solo se usa donde el
    # sistema no dato la linea, nunca pisa una fecha del ERP, y cada linea puntuada con
    # ella se cuenta aparte (`RealizedService.lines_scored_against_declared_promise`) para que el
    # entregable diga contra que vara se juzgo la puntualidad. Es un dict plano de
    # floats, asi que SI viaja en as_params() sin romper la serializacion.
    delivery_promise_days: dict[str, float] | None = None
    # A partner reselling under the white-label/rev-share model (E6) - see
    # src/deliverable.py's Branding docstring. Deliberately NOT an engine
    # param (no Tool reads it), so excluded from as_params(); only
    # scm_agent/packages.py::run_package reads it directly off the loaded
    # profile, threading it into the package's consolidated deck (mirrors
    # lang/contingent_fee_pct below).
    branding: Branding | None = None
    # The Sprint de Liquidacion's negotiated contingent-fee rate (see
    # src/contingent_fee.py) — 10-20%, the range the commercial brief
    # authorizes. Deliberately NOT an engine param (no Tool reads it), so it
    # is excluded from as_params(); the package CLI reads it directly off the
    # loaded profile.
    contingent_fee_pct: float | None = None
    # Deck language (see src/i18n.py) — a per-client default, e.g. an
    # English-speaking client's decks default to "en" without the operator
    # having to pass --lang on every run. Deliberately NOT an engine param
    # (no Tool reads it), so excluded from as_params(); the package CLI reads
    # it directly off the loaded profile, same as contingent_fee_pct.
    lang: str = "es"
    # The client's industry -- the key into config/verticals/<vertical>.yaml,
    # which supplies the defaults BELOW this profile (see
    # src.vertical_profile). Deliberately NOT an engine param (no Tool reads
    # the slug itself), so it is excluded from as_params(); the caller resolves
    # it to a VerticalProfile and passes that to merge_params.
    #
    # Not validated here beyond "a string if present": the only place the value
    # can do harm is when it becomes a path, and _vertical_config_path()
    # validates it there. One regex, one home -- see that module's note on the
    # three copies of _norm this repo already paid for.
    vertical: str | None = None
    # Opt-in Pre-Commercial Playbook activation (OFF by default -- never runs
    # passively or enters general SCM routing unless explicitly enabled per client).
    # Profile-only metadata, excluded from as_params().
    pre_commercial_enabled: bool = False
    pre_commercial_market: str | None = None
    source: str = "manual"
    updated_at: str | None = None  # ISO date; caller-supplied (module stays pure)

    def _validate_delivery_promise_days(self) -> None:
        if self.delivery_promise_days is None:
            return
        if not self.delivery_promise_days:
            raise ValueError(
                "delivery_promise_days vacio significa 'no declaro ninguna promesa': "
                "usa None en vez de un mapa sin canales, o el OTIF queda pareciendo "
                "no medible por una razon distinta de la real")
        for canal, dias in self.delivery_promise_days.items():
            if not str(canal).strip():
                raise ValueError("delivery_promise_days: el canal no puede ser vacio")
            if (isinstance(dias, bool)
                    or not (isinstance(dias, (int, float)) and math.isfinite(dias) and dias >= 0)):
                raise ValueError(
                    f"delivery_promise_days[{canal!r}] debe ser un numero finito >= 0 "
                    f"de dias habiles, got {dias!r}")
            if dias > 90:
                raise ValueError(
                    f"delivery_promise_days[{canal!r}] = {dias}: mas de 90 dias habiles "
                    "de promesa de DESPACHO es casi siempre un plazo de importacion "
                    "cargado en el lugar equivocado; el plazo de proveedor es "
                    "lead_time_days")

    def _validate_pre_commercial(self) -> None:
        if not isinstance(self.pre_commercial_enabled, bool):
            raise ValueError(
                f"pre_commercial_enabled must be a bool, got {self.pre_commercial_enabled!r}"
            )
        if self.pre_commercial_market is not None:
            if (
                not isinstance(self.pre_commercial_market, str)
                or not re.fullmatch(r"[a-z]{2}", self.pre_commercial_market)
            ):
                raise ValueError(
                    "pre_commercial_market must be a 2-letter lowercase market code "
                    f"(e.g. 'cl', 'eu'), got {self.pre_commercial_market!r}"
                )

    def __post_init__(self) -> None:
        if self.service_level is not None and not 0 < self.service_level < 1:
            raise ValueError("service_level must be in (0, 1)")
        _require_positive_finite(self.holding_rate, "holding_rate")
        _require_positive_finite(self.order_cost, "order_cost")
        _require_positive_finite(self.lead_time_days, "lead_time_days")
        if self.min_margin_pct is not None:
            if isinstance(self.min_margin_pct, bool) or not isinstance(self.min_margin_pct, (int, float)):
                raise ValueError(f"min_margin_pct must be a number, got {self.min_margin_pct!r}")
            if not math.isfinite(self.min_margin_pct) or not 0 <= self.min_margin_pct < 1:
                raise ValueError(f"min_margin_pct must be in [0, 1), got {self.min_margin_pct!r}")
        if self.objection_thresholds is not None:
            for key, value in self.objection_thresholds.items():
                if key not in HAT_KEYS:
                    raise ValueError(
                        f"objection_thresholds key {key!r} is not a known area "
                        f"(expected one of {HAT_KEYS})")
                if (isinstance(value, bool)
                        or not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0)):
                    raise ValueError(
                        f"objection_thresholds[{key!r}] must be a finite number > 0, "
                        f"got {value!r}")
        self._validate_delivery_promise_days()
        if self.contingent_fee_pct is not None and not 0.10 <= self.contingent_fee_pct <= 0.20:
            raise ValueError("contingent_fee_pct must be in [0.10, 0.20]")
        if self.lang not in ("es", "en"):
            raise ValueError(f"lang must be 'es' or 'en', got {self.lang!r}")
        self._validate_pre_commercial()
        if self.source not in VALID_SOURCES:
            raise ValueError(f"source must be one of {sorted(VALID_SOURCES)}, got {self.source!r}")

    def as_params(self) -> dict:
        """Non-None engine params, keyed exactly as the tools already read them.

        ``lead_time_days`` acts as the default lead time when a client's CSV
        carries none (per-SKU CSV values still win). ``warehouse_capacity`` is
        deliberately NOT included: no engine consumes it yet, and a dataclass
        object inside ``params`` would poison any JSON-serialization of the
        merged dict — it stays profile-only reference data until the
        capacitated-allocation capability lands. ``objection_thresholds`` IS
        included: it is a plain dict of floats, so it serializes fine.
        """
        fields = ("service_level", "holding_rate", "order_cost", "lead_time_days",
                  "objection_thresholds", "min_margin_pct",
                  "delivery_promise_days")
        return {k: v for k in fields if (v := getattr(self, k)) is not None}


def _profile_path(client_id: str, root: Path) -> Path:
    return root / client_id / "profile.json"


def load_profile(client_id: str, *, root: Path | str = DEFAULT_CLIENTS_ROOT) -> ClientProfile | None:
    """Load a client's profile, or ``None`` if it has never been recorded.

    Always ``None`` for the generic placeholder labels/slugs — regardless of
    whether a file happens to exist there — so an anonymous/unlabeled caller
    can never inherit another (unrelated) profile's real numbers.
    """
    if is_generic_client_label(client_id):
        return None
    path = _profile_path(client_id, Path(root))
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        stored_version = raw.get("schema_version", 1)
        if stored_version > SCHEMA_VERSION:
            raise ValueError(
                f"profile schema v{stored_version} is newer than this code understands "
                f"(v{SCHEMA_VERSION}) — refusing to reinterpret or silently downgrade it"
            )
        capacity_raw = raw.get("warehouse_capacity")
        branding_raw = raw.get("branding")
        return ClientProfile(
            client_id=raw["client_id"],
            display_name=raw.get("display_name", raw["client_id"]),
            schema_version=stored_version,
            currency=raw.get("currency"),
            service_level=raw.get("service_level"),
            holding_rate=raw.get("holding_rate"),
            order_cost=raw.get("order_cost"),
            lead_time_days=raw.get("lead_time_days"),
            min_margin_pct=raw.get("min_margin_pct"),
            warehouse_capacity=WarehouseCapacity(**capacity_raw) if capacity_raw else None,
            branding=Branding(**branding_raw) if branding_raw else None,
            objection_thresholds=raw.get("objection_thresholds"),
            delivery_promise_days=raw.get("delivery_promise_days"),
            contingent_fee_pct=raw.get("contingent_fee_pct"),
            vertical=raw.get("vertical"),
            pre_commercial_enabled=raw.get("pre_commercial_enabled", False),
            pre_commercial_market=raw.get("pre_commercial_market"),
            lang=raw.get("lang", "es"),
            source=raw.get("source", "manual"),
            updated_at=raw.get("updated_at"),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"corrupt client profile at {path}: {exc}") from exc


def save_profile(profile: ClientProfile, *, root: Path | str = DEFAULT_CLIENTS_ROOT) -> Path:
    """Persist a profile to ``<root>/<client_id>/profile.json``. Returns the path written.

    ``client_id`` must be canonical (its own slug): that both guarantees the
    orchestrator's slugified lookup will find the file again, and makes a path
    escape (separators, '..', absolute prefixes) impossible. Written atomically
    (temp file + ``os.replace``) so a crash mid-write can never corrupt the
    previous, still-valid profile — this is hand-answered operator data with no
    other source to regenerate it from.
    """
    if is_generic_client_label(profile.client_id):
        raise ValueError(
            "refusing to save a profile under a generic placeholder client label "
            f"({GENERIC_CLIENT_LABEL!r} etc.) — it has no real tenant identity and would "
            "be shared by every unlabeled caller; use a specific client identifier"
        )
    if profile.client_id != slugify_client_id(profile.client_id):
        raise ValueError(
            f"client_id must be a canonical slug (got {profile.client_id!r}, expected "
            f"{slugify_client_id(profile.client_id)!r}) — the orchestrator looks profiles "
            "up by slug, so anything else would save under a key that is never loaded"
        )
    path = _profile_path(profile.client_id, Path(root))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".profile-", suffix=".json.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(asdict(profile), indent=2, sort_keys=True, allow_nan=False))
        # Windows: os.replace over a file a concurrent reader holds open raises a
        # transient PermissionError (no FILE_SHARE_DELETE) — retry briefly.
        for attempt in range(3):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


_UNSET = object()  # sentinel: "caller did not pass this" (None is a legal stored value)


def upsert_profile(
    client_id: str,
    display_name: str,
    *,
    root: Path | str = DEFAULT_CLIENTS_ROOT,
    source: str | object = _UNSET,
    updated_at: str | None | object = _UNSET,
    **fields: object,
) -> ClientProfile:
    """Load-or-create a client's profile, apply field updates, validate, and persist.

    ``client_id`` is canonicalized (slugified) first, so passing the display
    name directly ("Acme Corp") lands on the same file the orchestrator will
    look up ("acme-corp"). Fields not passed — including ``source`` and
    ``updated_at`` — are preserved from the existing profile rather than reset:
    an analyst answering one missing question never has to re-supply (or
    accidentally destroy) anything already on record.
    """
    client_id = slugify_client_id(client_id)
    existing = load_profile(client_id, root=root)
    base = existing or ClientProfile(client_id=client_id, display_name=display_name)
    meta: dict[str, object] = {}
    if source is not _UNSET:
        meta["source"] = source
    if updated_at is not _UNSET:
        meta["updated_at"] = updated_at
    updated = replace(base, display_name=display_name, **meta, **fields)
    save_profile(updated, root=root)
    return updated


def merge_params(
    params: dict,
    profile: ClientProfile | None,
    vertical: VerticalProfile | None = None,
) -> dict:
    """Layer the parameter sources, lowest precedence first::

        vertical pack  <  client profile  <  explicit per-call params

    Both lower layers fill gaps only: any key already in ``params`` always
    wins, and any number the client's own profile records beats the industry
    default. An industry default is a better starting point than the engine's
    textbook constants (0.95 service level, 0.25 holding rate) but a worse one
    than a number an operator actually recorded for this client.

    ``vertical`` is a plain argument rather than something resolved from
    ``profile.vertical`` in here on purpose: this function never touches disk,
    so it stays pure and trivially testable. The caller resolves the slug via
    ``src.vertical_profile.load_vertical_profile``.
    """
    merged: dict = {}
    for layer in (
        vertical.as_params() if vertical is not None else {},
        profile.as_params() if profile is not None else {},
        params,
    ):
        merged.update(layer)
    return merged
