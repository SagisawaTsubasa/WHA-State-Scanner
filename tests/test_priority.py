# -*- coding: utf-8 -*-
"""Priority merge group (0.19.0) — schema + engine semantics.

Faces pinned here:
  - schema: member-list rules (ids, no duplicates, 2..8 terminal cap —
    a member list longer than ``terminals`` would be silently re-derived
    shorter by the next canvas save, the historical silent-drop class),
    terminals default derivation, GET→PUT byte round-trip;
  - engine: FIRST true member wins (order = priority), all-false → False,
    disabled member treated True (engine convention — it wins at the top),
    nested (inline) members evaluate, NO short-circuit (every member id
    shows up in the trace), hit-terminal provenance key "<group>→<winner>".
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # noqa: E402

from tests.conftest import _INSTALL_STUBS  # noqa: E402,F401 — installs HA stubs

from custom_components.sensor_switch_controller.condition_engine import (  # noqa: E402
    GROUP_TYPES as ENGINE_GROUP_TYPES,
    ConditionEngine,
)
from custom_components.sensor_switch_controller.const import (  # noqa: E402
    COND_PRIORITY,
    PRIORITY_MEMBER_MAX,
)
from custom_components.sensor_switch_controller.schema import (  # noqa: E402
    GROUP_TYPES,
    validate_controller,
)


def _hex(ch: str) -> str:
    return "cond_" + ch * 32


def _dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False, sort_keys=False)


def _controller(conditions: list[dict], on: list[str]) -> dict:
    leaf = _hex("1")
    return {
        "name": "priority-样例",
        "enabled": True,
        "logging_enabled": False,
        "triggers": [
            {"id": "trg_" + "9" * 32, "type": "state", "label": "",
             "enabled": True, "entity_id": "switch.c",
             "routes": {"conditions": [leaf]}},
        ],
        "conditions": [
            {"id": leaf, "type": "state", "label": "c", "enabled": True,
             "entity_id": "switch.c", "state": "on"},
            *conditions,
        ],
        "outputs": [
            {"name": "o", "type": "switch", "entity_id": "ssc_" + "7" * 32,
             "on_conditions": on, "off_conditions": []},
        ],
    }


# ----------------------------------------------------------------- schema


def test_priority_in_group_types_both_faces() -> None:
    assert COND_PRIORITY in GROUP_TYPES
    assert COND_PRIORITY in ENGINE_GROUP_TYPES


def test_priority_schema_normalizes_and_defaults_terminals() -> None:
    p, a, b = _hex("a"), _hex("2"), _hex("3")
    cfg = _controller(
        [
            {"id": a, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 1},
            {"id": b, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 2},
            {"id": p, "type": "priority", "label": "优先级", "enabled": True,
             "conditions": [a, b]},
        ],
        [p],
    )
    stored = validate_controller(cfg)
    prio = next(c for c in stored["conditions"] if c["id"] == p)
    assert prio["type"] == "priority"
    assert prio["conditions"] == [a, b]
    # terminals absent → derived from the wired members (canvas floor 2)
    assert prio["terminals"] == 2


def test_priority_terminals_kept_when_larger_than_members() -> None:
    p, a = _hex("a"), _hex("2")
    cfg = _controller(
        [
            {"id": a, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 1},
            {"id": p, "type": "priority", "label": "", "enabled": True,
             "conditions": [a], "terminals": 4},
        ],
        [p],
    )
    prio = next(
        c for c in validate_controller(cfg)["conditions"] if c["id"] == p
    )
    assert prio["terminals"] == 4  # unwired terminals persist (round-trip)


def test_priority_roundtrip_is_byte_identical() -> None:
    p, a, b = _hex("a"), _hex("2"), _hex("3")
    cfg = _controller(
        [
            {"id": a, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 1},
            {"id": b, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 2},
            {"id": p, "type": "priority", "label": "", "enabled": True,
             "conditions": [a, b], "terminals": 3},
        ],
        [p],
    )
    stored = validate_controller(cfg)
    again = validate_controller(json.loads(_dumps(stored)))
    assert _dumps(again) == _dumps(stored), "round-trip mutated the stored form"


def test_priority_rejects_duplicate_members() -> None:
    import pytest

    a = _hex("2")
    cfg = _controller(
        [
            {"id": a, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 1},
            {"id": _hex("a"), "type": "priority", "label": "", "enabled": True,
             "conditions": [a, a]},
        ],
        [_hex("a")],
    )
    with pytest.raises(ValueError):
        validate_controller(cfg)


def test_priority_rejects_more_members_than_terminal_cap() -> None:
    import pytest

    members = [
        {"id": f"cond_{(i + 1):032x}", "type": "literal", "label": "",
         "enabled": True, "value_type": "number", "value": i}
        for i in range(PRIORITY_MEMBER_MAX + 1)
    ]
    ids = [m["id"] for m in members]
    assert len(set(ids)) == PRIORITY_MEMBER_MAX + 1
    cfg = _controller(members, [])
    cfg["conditions"].append(
        {"id": _hex("a"), "type": "priority", "label": "", "enabled": True,
         "conditions": ids}
    )
    with pytest.raises(ValueError):
        validate_controller(cfg)


def test_priority_rejects_terminals_below_members() -> None:
    import pytest

    a, b, p = _hex("2"), _hex("3"), _hex("a")
    cfg = _controller(
        [
            {"id": a, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 1},
            {"id": b, "type": "literal", "label": "", "enabled": True,
             "value_type": "number", "value": 2},
            {"id": p, "type": "priority", "label": "", "enabled": True,
             "conditions": [a, b], "terminals": 1},
        ],
        [p],
    )
    with pytest.raises(ValueError):
        validate_controller(cfg)


def test_priority_empty_members_saveable() -> None:
    # same provisional-empty face as the and/or/not groups: an empty
    # priority stays saveable once REFERENCED (the has-members check is the
    # shared group gate — an UNreferenced empty group is rejected exactly
    # like an unreferenced empty and/or/not), the empty-group warning face
    # covers the runtime-False semantics
    p = _hex("a")
    out_id = "ssc_" + "7" * 32
    cfg = _controller(
        [{"id": p, "type": "priority", "label": "", "enabled": True,
          "conditions": []}],
        [p],
    )
    assert cfg["outputs"][0]["entity_id"] == out_id
    stored = validate_controller(cfg)
    prio = next(c for c in stored["conditions"] if c["id"] == p)
    assert prio["terminals"] == 2


# ----------------------------------------------------------------- engine


class _Hass:
    """Minimal hass stub: only .states is read (leaf evaluation)."""

    def __init__(self) -> None:
        self.states = type("S", (), {"get": lambda self, eid: None})()


def _engine(conditions: list[dict]) -> ConditionEngine:
    return ConditionEngine(_Hass(), json.loads(json.dumps(conditions)))


def _prio_cfg(members: list, extra: list | None = None) -> tuple:
    p = _hex("a")
    top_id = _hex("2")   # literal (constant True)
    bot_id = _hex("3")   # empty non-signal group (constant False)
    bot2_id = _hex("5")  # second constant-False member (all-false case)
    conds = [
        {"id": top_id, "type": "literal", "label": "", "enabled": True,
         "value_type": "number", "value": 1},
        {"id": bot_id, "type": "or", "label": "", "enabled": True,
         "conditions": []},
        {"id": bot2_id, "type": "or", "label": "", "enabled": True,
         "conditions": []},
    ]
    conds.append(
        {"id": p, "type": "priority", "label": "优先级", "enabled": True,
         "conditions": members, "terminals": 2}
    )
    conds.extend(extra or [])
    return p, conds


def test_priority_first_true_wins_and_trace_names_winner() -> None:
    import asyncio

    p, conds = _prio_cfg([_hex("2"), _hex("3")])
    eng = _engine(conds)
    trace: dict[str, bool] = {}
    met = asyncio.run(eng._evaluate_id(p, set(), trace=trace))
    assert met is True
    assert trace[p] is True
    assert trace[_hex("2")] is True and trace[_hex("3")] is False
    # hit-terminal provenance: the synthetic key names the FIRST true member
    assert trace.get(f"{p}→{_hex('2')}") is True, trace


def test_priority_all_false_evaluates_false() -> None:
    import asyncio

    p, conds = _prio_cfg([_hex("3"), _hex("5")])
    eng = _engine(conds)
    trace: dict[str, bool] = {}
    met = asyncio.run(eng._evaluate_id(p, set(), trace=trace))
    assert met is False
    assert trace[p] is False
    assert trace[_hex("3")] is False and trace[_hex("5")] is False


def test_priority_no_short_circuit_all_members_in_trace() -> None:
    import asyncio

    p, conds = _prio_cfg([_hex("2"), _hex("3")])
    eng = _engine(conds)
    trace: dict[str, bool] = {}
    asyncio.run(eng._evaluate_id(p, set(), trace=trace))
    # FOR/duration freshness rule: every member evaluates every cycle, so
    # every member id must appear in the trace regardless of verdict order
    member_ids = {_hex("2"), _hex("3")}
    assert member_ids <= set(trace), (member_ids, set(trace))


def test_priority_disabled_member_true_wins() -> None:
    import asyncio

    dis = _hex("4")
    p, conds = _prio_cfg(
        [dis, _hex("2"), _hex("3")],
        extra=[
            {"id": dis, "type": "state", "label": "", "enabled": False,
             "entity_id": "switch.x", "state": "on"}
        ],
    )
    eng = _engine(conds)
    trace: dict[str, bool] = {}
    met = asyncio.run(eng._evaluate_id(p, set(), trace=trace))
    # engine convention: disabled = satisfied → the top terminal wins even
    # though the literal below it is also true
    assert met is True
    assert trace.get(f"{p}→{dis}") is True, trace
    assert trace[_hex("2")] is True  # still evaluated (no short-circuit)


def test_priority_nested_inline_member_evaluates() -> None:
    # engine-level legacy shape: members may be inline condition dicts
    # (same rule as the other groups — schema-normalized configs only ever
    # carry id strings, the engine mirror keeps accepting both)
    import asyncio

    p = _hex("a")
    top = {"type": "literal", "value_type": "number", "value": 1}
    bot = {"type": "or", "conditions": []}
    eng = ConditionEngine(
        _Hass(),
        [{"id": p, "type": "priority", "label": "", "enabled": True,
          "conditions": [dict(bot), dict(top)]}],
    )
    assert asyncio.run(eng._evaluate_id(p, set())) is True
    bot_false = ConditionEngine(
        _Hass(),
        [{"id": p, "type": "priority", "label": "", "enabled": True,
          "conditions": [dict(bot), {"type": "or", "conditions": []}]}],
    )
    assert asyncio.run(bot_false._evaluate_id(p, set())) is False


def test_priority_terminal_cap_matches_panel_constant() -> None:
    # pairing pin (FUMIHA_DOMAINS precedent): the canvas clamp and the
    # schema cap must stay equal — read the panel constant textually
    import re

    panel = (
        Path(__file__).resolve().parent.parent
        / "custom_components" / "sensor_switch_controller" / "static"
        / "panel.js"
    ).read_text(encoding="utf-8")
    m = re.search(r"const PRIORITY_MAX = (\d+);", panel)
    assert m, "panel.js PRIORITY_MAX constant missing"
    assert int(m.group(1)) == PRIORITY_MEMBER_MAX
