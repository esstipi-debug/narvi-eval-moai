"""Integridad del registro de tools y contratos de packs por rubro.

El freno mecánico de congelamiento del 2026-09-05 (``FROZEN_TOOL_KEYS`` en 60 tools)
fue levantado el 2026-11-25 por decisión del dueño (Modo Exploración Abierta),
para permitir sumar, modificar o retirar tools, conectores y packs verticales
libremente sin bloquear la suite por conteo fijo.

Este archivo conserva validaciones estructurales no bloqueantes:
- todas las tools registradas tienen ``key`` no vacío y único (sin duplicados);
- ``VerticalProfile`` y ``ENGINE_PARAM_FIELDS`` mantienen los campos base esperados.
"""

from __future__ import annotations

import dataclasses

from scm_agent.tools import build_default_registry
from src import vertical_profile


def test_registry_tools_integrity() -> None:
    tools = build_default_registry().list()
    keys = [t.key for t in tools]
    assert len(keys) >= 1, "el registro debe contener al menos una tool"
    assert all(isinstance(k, str) and k.strip() for k in keys), "todas las tools deben tener key no vacio"
    assert len(keys) == len(set(keys)), "existen claves de tools duplicadas en el registro"


def test_vertical_pack_contract_integrity() -> None:
    fields = {f.name for f in dataclasses.fields(vertical_profile.VerticalProfile)}
    assert "vertical" in fields, "VerticalProfile debe exponer 'vertical'"
    assert "engine_params" in fields, "VerticalProfile debe exponer 'engine_params'"
    assert len(vertical_profile.ENGINE_PARAM_FIELDS) > 0, "ENGINE_PARAM_FIELDS no debe estar vacio"
