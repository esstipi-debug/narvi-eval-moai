"""Append-only bitemporal entity store (SQLite, stdlib).

The persistence half of the canonical model: it turns a stream of "system X
reported these attributes at time T" observations into entities with stable
identity, per-field provenance and a history you can query along both time axes.

**Genuinely append-only.** There is no ``UPDATE`` on ``entity_version`` - not
even to stamp a closing timestamp, which is where most bitemporal schemas quietly
start mutating history. Because every version is a *full* snapshot and versions
are ordered, "the version in effect at (valid_at, known_at)" is just the highest
version whose ``valid_from`` and ``recorded_at`` are both at or before those
instants. No closing stamps to write, no closing stamps to get wrong.
``valid_to``/``superseded_at`` still appear on the objects handed back, derived
from the neighbouring version at read time.

**An observation that changes nothing writes nothing.** A monitor re-reading an
unchanged catalogue every hour would otherwise append a version per cycle until
the history is unreadable. Same reasoning as ``scm_agent.events.EventLedger``'s
dedup window, enforced here by :attr:`~.resolution.Resolution.changed`.

**One source record maps to exactly one entity**, enforced by the primary key on
``entity_xref``. That invariant is what makes ``resolve_source`` a lookup instead
of a search, and it means a mis-link is a visible constraint violation rather
than a silently duplicated entity.

Follows the storage conventions already set by
``nosilo_core.writeback_store.SqliteAuditLedger`` and ``src.state.store``:
stdlib ``sqlite3``, an injectable path (``":memory:"`` in tests, a real file in
production), ``timeout=30`` for multi-worker contention, and an env override.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from ..access import (
    DEFAULT_TENANT,
    AccessRequest,
    Capability,
    Decision,
    Filtered,
    PolicyEngine,
    Principal,
)
from .migrations import MigrationRunner
from .model import (
    LINK_EXACT_KEY,
    LINK_HISTORICAL_ALIAS,
    LINK_MINTED,
    EntityType,
    EntityTypeRegistry,
    EntityVersion,
    FieldProvenance,
    FieldValue,
    SourceRef,
    StoredConflict,
    Xref,
    canonical_key_spec,
    encode_natural_key_value,
    new_entity_id,
    utc_now,
)
from .resolution import REASON_KEY_COLLISION, FieldConflict, Resolution, resolve

#: The action name a governed read is authorised against.
ACTION_READ = "entity.read"

DEFAULT_PATH = os.environ.get("LINCHPIN_ENTITIES_PATH", "").strip() or "data/entities.sqlite3"

#: JSON cannot carry Decimal, and going through float would defeat the entire
#: reason money is Decimal in the first place. Tagged round-trip instead.
_DECIMAL_TAG = "__decimal__"


class EntityStoreError(RuntimeError):
    """Raised when an observation cannot be stored as asked."""


def _encode(value: Any) -> Any:
    if isinstance(value, Decimal):
        return {_DECIMAL_TAG: str(value)}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        if _DECIMAL_TAG in value and len(value) == 1:
            return Decimal(value[_DECIMAL_TAG])
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


def _fields_to_json(fields: Mapping[str, FieldValue]) -> str:
    return json.dumps(
        {
            name: {
                "value": _encode(fv.value),
                "source": [fv.provenance.source.system, fv.provenance.source.entity, fv.provenance.source.id],
                "recorded_at": fv.provenance.recorded_at,
                "trust": fv.provenance.trust,
            }
            for name, fv in sorted(fields.items())  # sorted: byte-stable rows
        },
        sort_keys=True,
    )


def _fields_from_json(blob: str) -> dict[str, FieldValue]:
    return {
        name: FieldValue(
            value=_decode(payload["value"]),
            provenance=FieldProvenance(
                source=SourceRef(*payload["source"]),
                recorded_at=payload["recorded_at"],
                trust=payload["trust"],
            ),
        )
        for name, payload in json.loads(blob).items()
    }


@dataclass(frozen=True)
class ObserveResult:
    """What one :meth:`SqliteEntityStore.observe` call did.

    ``version is None`` means the observation was a no-op: the entity was
    resolved (or created) but nothing it claimed changed anything, so no version
    was appended. Callers that log "updated N entities" should count on
    ``version is not None``, not on the call succeeding.
    """

    nosilo_id: str
    entity_type: str
    version: EntityVersion | None
    conflicts: tuple[FieldConflict, ...]
    created: bool
    link_method: str

    @property
    def changed(self) -> bool:
        return self.version is not None


@dataclass(frozen=True)
class ReadResult:
    """What one :meth:`SqliteEntityStore.read` call returned, and under what decision.

    ``version is None`` covers both "no such entity" and "denied" - by design.
    Distinguishing them in the return value would turn every denial into an
    existence oracle, which is how access controls leak the shape of data they
    successfully protect the contents of. ``decision`` says which it was, and is
    what a caller shows the user and writes to the audit trail.

    ``values`` is the *filtered* attribute map. It is a plain mapping rather than
    an :class:`~.model.EntityVersion` precisely so a masked value cannot be
    mistaken for a real one and fed back into :meth:`observe`.
    """

    version: EntityVersion | None
    values: Mapping[str, Any]
    decision: Decision
    filtered: Filtered | None

    @property
    def allowed(self) -> bool:
        return self.decision.allowed

    @property
    def withheld(self) -> Mapping[str, str]:
        """``field -> transform`` for everything not returned intact."""
        return self.filtered.transformed if self.filtered else {}


class SqliteEntityStore:
    """Canonical entities, their versions, and their links to source systems.

    Scoped to one ``tenant``. Every table carries it and every query filters on
    it, so two stores over the same file see disjoint data - the isolation is a
    property of the schema rather than of each query author remembering a
    ``WHERE``. It is here from the first version on purpose: adding a tenant
    column later means a migration, a backfill, and re-auditing every query
    written in between, which is exactly the kind of work that never gets done.

    ``policy`` is the decision point used by :meth:`read`. Left unset, the store
    behaves exactly as it did before this existed - see :class:`PolicyEngine`
    for why the permissive default is the right one here and how a production
    deploy is told it is still in that state.
    """

    def __init__(
        self,
        registry: EntityTypeRegistry,
        path: str | Path = DEFAULT_PATH,
        *,
        tenant: str = DEFAULT_TENANT,
        policy: PolicyEngine | None = None,
        auto_migrate: bool = False,
    ) -> None:
        if not tenant or not tenant.strip():
            raise ValueError("tenant must be a non-empty string")
        self._registry = registry
        self._tenant = tenant
        self._policy = policy or PolicyEngine()
        self._auto_migrate = auto_migrate
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        # timeout=30 matches nosilo_core/writeback_store.py's SqliteAuditLedger.
        self._conn = sqlite3.connect(self._path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        try:
            self._ensure_schema()
        except BaseException:
            self._conn.close()
            raise

    @property
    def tenant(self) -> str:
        return self._tenant

    # ---- schema -------------------------------------------------------------

    def _ensure_schema(self) -> None:
        if not self._auto_migrate:
            self._reject_pre_tenant_schema()
        MigrationRunner(self._conn).upgrade()

    def _reject_pre_tenant_schema(self) -> None:
        """Fail loudly on a database written before tenant scoping existed.

        No data migration, deliberately. ``tenant`` is part of three primary
        keys, so the tables would have to be rebuilt - and this schema has never
        shipped, so the only databases in that shape are local scratch files from
        an unmerged branch. Writing a data-preserving migration for a state that
        has never existed in production is speculative work; failing with an
        instruction is honest and costs nothing.

        From here on the schema carries ``tenant``, and a real migration path can
        be sequenced properly the first time one is actually needed.
        """
        legacy = [
            table
            for table in ("entity", "entity_version", "entity_xref", "entity_natural_key")
            for columns in [{row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}]
            if columns and "tenant" not in columns
        ]
        if legacy:
            raise EntityStoreError(
                f"{self._path} was written by a pre-tenant build of the entity store "
                f"(tables {legacy} have no tenant column). That schema was never released, so "
                "there is no migration: delete the file and let it be recreated."
            )

    def close(self) -> None:
        self._conn.close()

    # ---- identity -----------------------------------------------------------

    def resolve_source(self, source: SourceRef) -> str | None:
        """The entity a source record is linked to, or ``None`` if never seen."""
        row = self._conn.execute(
            "SELECT nosilo_id FROM entity_xref"
            " WHERE tenant=? AND source_system=? AND source_entity=? AND source_id=?",
            (self._tenant, source.system, source.entity, source.id),
        ).fetchone()
        return row["nosilo_id"] if row else None

    def find_by_natural_key(self, entity_type: str, key_name: str, key_value: object) -> str | None:
        encoded = (
            json.dumps([str(v) for v in key_value], separators=(",", ":"))
            if isinstance(key_value, tuple)
            else str(key_value)
        )
        row = self._conn.execute(
            "SELECT nosilo_id FROM entity_natural_key"
            " WHERE tenant=? AND entity_type=? AND key_name=? AND key_value=?",
            (self._tenant, entity_type, key_name, encoded),
        ).fetchone()
        return row["nosilo_id"] if row else None

    def link(
        self,
        nosilo_id: str,
        source: SourceRef,
        *,
        confidence: float,
        method: str,
        recorded_at: str | None = None,
    ) -> Xref:
        """Link a source record to an entity.

        Re-linking the same source record to a *different* entity is refused: it
        is the signature of a bad match, and silently repointing it would orphan
        every fact already attributed to the first entity.
        """
        stamped = recorded_at or utc_now()
        existing = self.resolve_source(source)
        if existing is not None and existing != nosilo_id:
            raise EntityStoreError(
                f"{source} is already linked to {existing}; refusing to repoint it to {nosilo_id}. "
                "Unlink deliberately if this is a correction - silently repointing would strand "
                "every observation already attributed to the first entity."
            )
        self._conn.execute(
            "INSERT OR REPLACE INTO entity_xref"
            " (tenant, source_system, source_entity, source_id, nosilo_id, confidence, method, recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (self._tenant, source.system, source.entity, source.id, nosilo_id, confidence, method, stamped),
        )
        self._conn.commit()
        return Xref(nosilo_id, source, confidence, method, stamped)

    def xrefs(self, nosilo_id: str) -> tuple[Xref, ...]:
        rows = self._conn.execute(
            "SELECT * FROM entity_xref WHERE tenant=? AND nosilo_id=?"
            " ORDER BY source_system, source_entity, source_id",
            (self._tenant, nosilo_id),
        ).fetchall()
        return tuple(
            Xref(
                nosilo_id=r["nosilo_id"],
                source=SourceRef(r["source_system"], r["source_entity"], r["source_id"]),
                confidence=r["confidence"],
                method=r["method"],
                recorded_at=r["recorded_at"],
            )
            for r in rows
        )

    # ---- observation --------------------------------------------------------

    def observe(
        self,
        entity_type: str,
        source: SourceRef,
        attributes: Mapping[str, Any],
        *,
        valid_from: str | None = None,
        recorded_at: str | None = None,
        trust: float = 1.0,
        change_reason: str = "",
    ) -> ObserveResult:
        """Record what one source system currently says about one record.

        This is the only write path. It resolves the source record to an entity
        (by xref, then by exact natural key, then by minting a new one), merges
        the claimed attributes against what is already held, and appends a
        version only if something actually changed.

        ``valid_from`` is *business* time and defaults to ``recorded_at``. It must
        not move backwards for an entity: out-of-order corrections need an
        explicit correction path rather than a silently reordered history, and
        this layer does not have one yet.
        """
        declared: EntityType = self._registry.get(entity_type)
        stamped = recorded_at or utc_now()
        effective = valid_from or stamped

        nosilo_id = self.resolve_source(source)
        created = False
        link_method = ""

        if nosilo_id is None:
            nosilo_id, link_method = self._resolve_or_mint(declared, source, attributes, stamped)
            created = link_method == LINK_MINTED

        held = self.current(nosilo_id)
        resolution = resolve(
            declared,
            held.fields if held else {},
            attributes,
            FieldProvenance(source=source, recorded_at=stamped, trust=trust),
        )
        resolved_fields, accepted, conflicts = self._guard_natural_key_collisions(
            declared, nosilo_id, held, resolution, source
        )

        if conflicts:
            self._persist_conflicts(
                nosilo_id=nosilo_id,
                entity_type=entity_type,
                conflicts=conflicts,
                recorded_at=stamped,
            )

        if not accepted:
            if conflicts or created:
                self._conn.commit()
            return ObserveResult(nosilo_id, entity_type, None, tuple(conflicts), created, link_method)

        version = self._append_version(
            nosilo_id=nosilo_id,
            entity_type=entity_type,
            previous=held,
            fields=resolved_fields,
            valid_from=effective,
            recorded_at=stamped,
            change_reason=change_reason,
        )
        self._reindex_natural_keys(
            declared,
            nosilo_id,
            resolved_fields,
            valid_from=effective,
            recorded_at=stamped,
        )
        self._conn.commit()
        return ObserveResult(nosilo_id, entity_type, version, tuple(conflicts), created, link_method)

    def _candidate_compatible(
        self,
        declared: EntityType,
        candidate_id: str,
        attributes: Mapping[str, Any],
        *,
        skip_key_name: str | None = None,
    ) -> bool:
        held = self.current(candidate_id)
        if held is None:
            return True
        held_attrs = held.attributes
        for spec in declared.natural_keys:
            key_name, field_names = canonical_key_spec(spec)
            if key_name == skip_key_name:
                continue
            inc_val = encode_natural_key_value(attributes, field_names)
            if inc_val is None:
                continue
            held_val = encode_natural_key_value(held_attrs, field_names)
            if held_val is not None and held_val != inc_val:
                return False
        return True

    def _find_unique_historical_alias(
        self, entity_type: str, key_name: str, key_value: str
    ) -> str | None:
        rows = self._conn.execute(
            "SELECT DISTINCT nosilo_id FROM entity_key_history"
            " WHERE tenant=? AND entity_type=? AND key_name=? AND key_value=?",
            (self._tenant, entity_type, key_name, key_value),
        ).fetchall()
        if len(rows) != 1:
            return None
        return rows[0]["nosilo_id"]

    def _guard_natural_key_collisions(
        self,
        declared: EntityType,
        nosilo_id: str,
        previous: EntityVersion | None,
        resolution: Resolution,
        source: SourceRef,
    ) -> tuple[dict[str, FieldValue], set[str], list[FieldConflict]]:
        resolved = dict(resolution.fields)
        accepted = set(resolution.accepted)
        conflicts = list(resolution.conflicts)
        prev_fields = previous.fields if previous is not None else {}

        for spec in declared.natural_keys:
            key_name, field_names = canonical_key_spec(spec)
            encoded = encode_natural_key_value(
                {k: fv.value for k, fv in resolved.items()},
                field_names,
            )
            if encoded is None:
                continue
            existing_owner = self.find_by_natural_key(declared.name, key_name, encoded)
            if existing_owner is None or existing_owner == nosilo_id:
                continue
            for fn in field_names:
                if fn in prev_fields:
                    resolved[fn] = prev_fields[fn]
                else:
                    resolved.pop(fn, None)
                accepted.discard(fn)
            conflicts.append(
                FieldConflict(
                    field=key_name,
                    kept=existing_owner,
                    kept_source=f"entity:{existing_owner}",
                    rejected=encoded,
                    rejected_source=str(source),
                    reason=REASON_KEY_COLLISION,
                )
            )
        return resolved, accepted, conflicts

    def _persist_conflicts(
        self,
        *,
        nosilo_id: str,
        entity_type: str,
        conflicts: list[FieldConflict] | tuple[FieldConflict, ...],
        recorded_at: str,
    ) -> None:
        for c in conflicts:
            self._conn.execute(
                "INSERT INTO entity_conflict"
                " (conflict_id, tenant, nosilo_id, entity_type, field, kept_json, kept_source,"
                "  rejected_json, rejected_source, reason, recorded_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()),
                    self._tenant,
                    nosilo_id,
                    entity_type,
                    c.field,
                    json.dumps(_encode(c.kept)),
                    c.kept_source,
                    json.dumps(_encode(c.rejected)),
                    c.rejected_source,
                    c.reason,
                    recorded_at,
                ),
            )

    def _resolve_or_mint(
        self,
        declared: EntityType,
        source: SourceRef,
        attributes: Mapping[str, Any],
        recorded_at: str,
    ) -> tuple[str, str]:
        """Find the entity this record belongs to, or create it.

        Natural-key matching here is *exact only*. Probabilistic matching belongs
        behind a human review queue, not inside the write path where a wrong
        guess silently welds two real-world entities together.
        """
        encoded_keys: list[tuple[str, str]] = []
        for spec in declared.natural_keys:
            key_name, field_names = canonical_key_spec(spec)
            encoded = encode_natural_key_value(attributes, field_names)
            if encoded is not None:
                encoded_keys.append((key_name, encoded))

        for key_name, encoded in encoded_keys:
            found = self.find_by_natural_key(declared.name, key_name, encoded)
            if found is not None and self._candidate_compatible(declared, found, attributes):
                self.link(found, source, confidence=1.0, method=LINK_EXACT_KEY, recorded_at=recorded_at)
                return found, LINK_EXACT_KEY

        for key_name, encoded in encoded_keys:
            found = self._find_unique_historical_alias(declared.name, key_name, encoded)
            if found is not None and self._candidate_compatible(
                declared, found, attributes, skip_key_name=key_name
            ):
                self.link(
                    found,
                    source,
                    confidence=1.0,
                    method=LINK_HISTORICAL_ALIAS,
                    recorded_at=recorded_at,
                )
                return found, LINK_HISTORICAL_ALIAS

        nosilo_id = new_entity_id()
        self._conn.execute(
            "INSERT INTO entity (tenant, nosilo_id, entity_type, created_at) VALUES (?,?,?,?)",
            (self._tenant, nosilo_id, declared.name, recorded_at),
        )
        self.link(nosilo_id, source, confidence=1.0, method=LINK_MINTED, recorded_at=recorded_at)
        return nosilo_id, LINK_MINTED

    def _append_version(
        self,
        *,
        nosilo_id: str,
        entity_type: str,
        previous: EntityVersion | None,
        fields: Mapping[str, FieldValue],
        valid_from: str,
        recorded_at: str,
        change_reason: str,
    ) -> EntityVersion:
        if previous is not None and valid_from < previous.valid_from:
            raise EntityStoreError(
                f"{nosilo_id}: valid_from {valid_from!r} precedes the current version's "
                f"{previous.valid_from!r}. Backdated corrections would reorder history and this "
                "layer has no correction path yet - record it forward, or add one deliberately."
            )
        number = (previous.version + 1) if previous else 1
        self._conn.execute(
            "INSERT INTO entity_version"
            " (version_id, tenant, nosilo_id, entity_type, version, fields_json, valid_from, recorded_at,"
            "  change_reason)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), self._tenant, nosilo_id, entity_type, number, _fields_to_json(fields),
             valid_from, recorded_at, change_reason),
        )
        return EntityVersion(
            nosilo_id=nosilo_id,
            entity_type=entity_type,
            version=number,
            fields=dict(fields),
            valid_from=valid_from,
            recorded_at=recorded_at,
            change_reason=change_reason,
        )

    def _reindex_natural_keys(
        self,
        declared: EntityType,
        nosilo_id: str,
        fields: Mapping[str, FieldValue],
        *,
        valid_from: str,
        recorded_at: str,
    ) -> None:
        raw_attrs = {k: fv.value for k, fv in fields.items()}
        for spec in declared.natural_keys:
            key_name, field_names = canonical_key_spec(spec)
            encoded = encode_natural_key_value(raw_attrs, field_names)
            if encoded is None:
                continue
            self._conn.execute(
                "DELETE FROM entity_natural_key"
                " WHERE tenant=? AND entity_type=? AND key_name=? AND nosilo_id=?",
                (self._tenant, declared.name, key_name, nosilo_id),
            )
            self._conn.execute(
                "INSERT INTO entity_natural_key"
                " (tenant, entity_type, key_name, key_value, nosilo_id) VALUES (?,?,?,?,?)",
                (self._tenant, declared.name, key_name, encoded, nosilo_id),
            )
            last_hist = self._conn.execute(
                "SELECT key_value FROM entity_key_history"
                " WHERE tenant=? AND entity_type=? AND key_name=? AND nosilo_id=?"
                " ORDER BY rowid DESC LIMIT 1",
                (self._tenant, declared.name, key_name, nosilo_id),
            ).fetchone()
            if last_hist is None or last_hist["key_value"] != encoded:
                self._conn.execute(
                    "INSERT INTO entity_key_history"
                    " (history_id, tenant, entity_type, key_name, key_value, nosilo_id, valid_from, recorded_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (
                        str(uuid.uuid4()),
                        self._tenant,
                        declared.name,
                        key_name,
                        encoded,
                        nosilo_id,
                        valid_from,
                        recorded_at,
                    ),
                )

    # ---- reading ------------------------------------------------------------

    def current(self, nosilo_id: str) -> EntityVersion | None:
        """The newest version, regardless of either time axis."""
        row = self._conn.execute(
            "SELECT * FROM entity_version WHERE tenant=? AND nosilo_id=? ORDER BY version DESC LIMIT 1",
            (self._tenant, nosilo_id),
        ).fetchone()
        return self._row_to_version(row) if row else None

    def as_of(
        self, nosilo_id: str, *, valid_at: str | None = None, known_at: str | None = None
    ) -> EntityVersion | None:
        """The version in effect at a business instant, as known at a system instant.

        ``valid_at`` answers "what was true then". ``known_at`` answers "what did
        we know then" - the one that matters when judging a decision, because it
        reconstructs the information the decider actually had rather than the
        information that exists now.
        """
        clauses = ["tenant=?", "nosilo_id=?"]
        params: list[Any] = [self._tenant, nosilo_id]
        if valid_at is not None:
            clauses.append("valid_from<=?")
            params.append(valid_at)
        if known_at is not None:
            clauses.append("recorded_at<=?")
            params.append(known_at)
        row = self._conn.execute(
            f"SELECT * FROM entity_version WHERE {' AND '.join(clauses)} ORDER BY version DESC LIMIT 1",
            params,
        ).fetchone()
        if row is None:
            return None
        version = self._row_to_version(row)
        succ_clauses = ["tenant=?", "nosilo_id=?", "version>?"]
        succ_params: list[Any] = [self._tenant, nosilo_id, version.version]
        if known_at is not None:
            succ_clauses.append("recorded_at<=?")
            succ_params.append(known_at)
        succ = self._conn.execute(
            f"SELECT valid_from, recorded_at FROM entity_version WHERE {' AND '.join(succ_clauses)}"
            " ORDER BY version ASC LIMIT 1",
            succ_params,
        ).fetchone()
        if succ is None:
            return version
        return EntityVersion(
            nosilo_id=version.nosilo_id,
            entity_type=version.entity_type,
            version=version.version,
            fields=version.fields,
            valid_from=version.valid_from,
            recorded_at=version.recorded_at,
            valid_to=succ["valid_from"],
            superseded_at=succ["recorded_at"],
            change_reason=version.change_reason,
        )

    def as_of_bulk(
        self,
        entity_type: str,
        *,
        valid_at: str | None = None,
        known_at: str | None = None,
    ) -> tuple[EntityVersion, ...]:
        """Latest version per entity of ``entity_type`` in effect at ``(valid_at, known_at)``."""
        clauses = ["tenant=?", "entity_type=?"]
        params: list[Any] = [self._tenant, entity_type]
        if valid_at is not None:
            clauses.append("valid_from<=?")
            params.append(valid_at)
        if known_at is not None:
            clauses.append("recorded_at<=?")
            params.append(known_at)
        sql = (
            "SELECT nosilo_id, entity_type, version, fields_json, valid_from, recorded_at, change_reason"
            " FROM ("
            "   SELECT nosilo_id, entity_type, version, fields_json, valid_from, recorded_at, change_reason,"
            "          ROW_NUMBER() OVER (PARTITION BY nosilo_id ORDER BY version DESC) AS rn"
            f"   FROM entity_version WHERE {' AND '.join(clauses)}"
            " ) WHERE rn = 1 ORDER BY nosilo_id"
        )
        rows = self._conn.execute(sql, params).fetchall()
        return tuple(self._row_to_version(r) for r in rows)

    def current_bulk(self, entity_type: str) -> tuple[EntityVersion, ...]:
        """Current (newest) version for every entity of ``entity_type``."""
        return self.as_of_bulk(entity_type)

    def conflicts(
        self,
        *,
        nosilo_id: str | None = None,
        entity_type: str | None = None,
    ) -> tuple[StoredConflict, ...]:
        """Return persisted field or natural-key conflicts in chronological order."""
        clauses = ["tenant=?"]
        params: list[Any] = [self._tenant]
        if nosilo_id is not None:
            clauses.append("nosilo_id=?")
            params.append(nosilo_id)
        if entity_type is not None:
            clauses.append("entity_type=?")
            params.append(entity_type)
        rows = self._conn.execute(
            f"SELECT * FROM entity_conflict WHERE {' AND '.join(clauses)} ORDER BY rowid ASC",
            params,
        ).fetchall()
        return tuple(
            StoredConflict(
                conflict_id=r["conflict_id"],
                nosilo_id=r["nosilo_id"],
                entity_type=r["entity_type"],
                field=r["field"],
                kept=_decode(json.loads(r["kept_json"])),
                kept_source=r["kept_source"],
                rejected=_decode(json.loads(r["rejected_json"])),
                rejected_source=r["rejected_source"],
                reason=r["reason"],
                recorded_at=r["recorded_at"],
            )
            for r in rows
        )

    def historical_aliases(self, entity_type: str, key_name: str) -> dict[str, str]:
        """Return ``{key_value: nosilo_id}`` for unambiguous superseded key values.

        Excludes any key value currently active in ``entity_natural_key`` as well
        as any value ever held by more than one canonical entity.
        """
        active_rows = self._conn.execute(
            "SELECT key_value FROM entity_natural_key WHERE tenant=? AND entity_type=? AND key_name=?",
            (self._tenant, entity_type, key_name),
        ).fetchall()
        active = {r["key_value"] for r in active_rows}

        rows = self._conn.execute(
            "SELECT key_value, nosilo_id FROM entity_key_history"
            " WHERE tenant=? AND entity_type=? AND key_name=?",
            (self._tenant, entity_type, key_name),
        ).fetchall()
        owners_by_val: dict[str, set[str]] = {}
        for r in rows:
            val = r["key_value"]
            if val in active:
                continue
            owners_by_val.setdefault(val, set()).add(r["nosilo_id"])
        return {
            val: next(iter(owners))
            for val, owners in owners_by_val.items()
            if len(owners) == 1
        }

    def history(self, nosilo_id: str) -> tuple[EntityVersion, ...]:
        """Every version, oldest first, with closing bounds derived from neighbours."""
        rows = self._conn.execute(
            "SELECT * FROM entity_version WHERE tenant=? AND nosilo_id=? ORDER BY version ASC",
            (self._tenant, nosilo_id),
        ).fetchall()
        versions = [self._row_to_version(r) for r in rows]
        closed: list[EntityVersion] = []
        for index, version in enumerate(versions):
            successor = versions[index + 1] if index + 1 < len(versions) else None
            closed.append(
                version
                if successor is None
                else EntityVersion(
                    nosilo_id=version.nosilo_id,
                    entity_type=version.entity_type,
                    version=version.version,
                    fields=version.fields,
                    valid_from=version.valid_from,
                    recorded_at=version.recorded_at,
                    valid_to=successor.valid_from,
                    superseded_at=successor.recorded_at,
                    change_reason=version.change_reason,
                )
            )
        return tuple(closed)

    def read(
        self,
        nosilo_id: str,
        *,
        principal: Principal,
        purpose: str,
        capability: Capability | None = None,
        valid_at: str | None = None,
        known_at: str | None = None,
        now: str | None = None,
    ) -> ReadResult:
        """The governed read: authorise, then return only what may be seen.

        Deliberately a separate method rather than an optional ``principal=``
        argument on :meth:`current`. An optional security parameter is one a
        caller forgets and a reviewer cannot see the absence of; a differently
        named method makes "did this path go through policy?" answerable by
        reading the call site.

        :meth:`current`, :meth:`as_of` and :meth:`history` stay ungoverned on
        purpose - :meth:`observe` needs the true values to merge against, and a
        masked value must never be written back as if it were real.
        """
        request = AccessRequest(
            principal=principal,
            action=ACTION_READ,
            resource="",  # filled in once the entity type is known
            purpose=purpose,
            tenant=self._tenant,
        )
        version = self.as_of(nosilo_id, valid_at=valid_at, known_at=known_at)
        if version is None:
            decision = self._policy.decide(request, capability=capability, now=now)
            return ReadResult(version=None, values={}, decision=decision, filtered=None)

        request = AccessRequest(
            principal=principal,
            action=ACTION_READ,
            resource=version.entity_type,
            purpose=purpose,
            tenant=self._tenant,
        )
        decision = self._policy.decide(request, capability=capability, now=now)
        if not decision.allowed:
            # Nothing leaks on a denial - not the attributes, not the entity type.
            return ReadResult(version=None, values={}, decision=decision, filtered=None)

        clearance = capability.max_sensitivity if capability is not None else None
        filtered = self._policy.filter_fields(
            version.entity_type, version.attributes, clearance=clearance
        )
        return ReadResult(
            version=version, values=filtered.values, decision=decision, filtered=filtered
        )

    def entities_of_type(self, entity_type: str) -> tuple[str, ...]:
        rows = self._conn.execute(
            "SELECT nosilo_id FROM entity WHERE tenant=? AND entity_type=? ORDER BY nosilo_id",
            (self._tenant, entity_type),
        ).fetchall()
        return tuple(r["nosilo_id"] for r in rows)

    @staticmethod
    def _row_to_version(row: sqlite3.Row) -> EntityVersion:
        return EntityVersion(
            nosilo_id=row["nosilo_id"],
            entity_type=row["entity_type"],
            version=row["version"],
            fields=_fields_from_json(row["fields_json"]),
            valid_from=row["valid_from"],
            recorded_at=row["recorded_at"],
            change_reason=row["change_reason"],
        )
