# -*- coding: utf-8 -*-
"""List-semantics hazard pins: warn-only save-time warnings.

The engine reads every multi-member gate list as a plain OR — the
stateful step's gate_any (rising edge), the NOT group (``not any``,
i.e. NOR), the flag step's set/reset scans (OR, reset wins). A list
written with AND intent silently changes meaning, so the schema warns
at save time without rejecting (the upgrade-compatibility rule shared
by every static hazard face). Each pin holds both halves: the warning
appears AND the config still saves; the silence pin holds the inverse
— single-member lists (the exact equivalent of the AND wrap) stay
warning-free, so no existing legal config gains noise.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # noqa: E402

from tests.conftest import _INSTALL_STUBS  # noqa: E402,F401 — installs HA stubs

from custom_components.sensor_switch_controller.schema import (  # noqa: E402
    validate_controller,
)

_SCHEMA_LOGGER = "custom_components.sensor_switch_controller.schema"


def _leaf(cid: str, entity: str, label: str) -> dict:
    return {
        "id": cid,
        "type": "state",
        "label": label,
        "enabled": True,
        "entity_id": entity,
        "state": "on",
    }


def _controller(
    conditions: list[dict], outputs: list[dict], route_leaves: list[str]
) -> dict:
    trg = "trg_" + "9" * 32
    return {
        "name": "列表语义告警钉",
        "enabled": True,
        "logging_enabled": False,
        "triggers": [
            {
                "id": trg,
                "type": "state",
                "label": "状态触发",
                "enabled": True,
                "entity_id": ["switch.c"],
                "routes": {"conditions": list(route_leaves)},
            },
        ],
        "conditions": conditions,
        "outputs": outputs,
    }


def _switch_out(out_id: str, chain: list[str]) -> dict:
    return {
        "name": "o1",
        "type": "switch",
        "entity_id": out_id,
        "on_conditions": list(chain),
        "off_conditions": [],
    }


def test_multi_member_start_gate_warns_and_saves(caplog):
    """countdown 多成员 start 门：保存成功 + 出现 OR 语义告警（warn-only）。"""
    leaf_a = "cond_" + "a1" * 16
    leaf_b = "cond_" + "b1" * 16
    cd = "cond_" + "c1" * 16
    out1 = "ssc_" + "7" * 32
    cfg = _controller(
        [
            _leaf(leaf_a, "switch.c", "c 开"),
            _leaf(leaf_b, "switch.d", "d 开"),
            {
                "id": cd,
                "type": "countdown",
                "label": "烘干门",
                "enabled": True,
                "seconds": 90,
                "start_conditions": [leaf_a, leaf_b],
                "reset_conditions": [],
            },
        ],
        [_switch_out(out1, [cd])],
        [leaf_a, leaf_b],
    )
    with caplog.at_level(logging.WARNING, logger=_SCHEMA_LOGGER):
        stored = validate_controller(cfg)
    assert stored["conditions"], "多成员 start 门必须照常保存（不拒存）"
    warned = [r.getMessage() for r in caplog.records]
    assert any(
        "烘干门" in m
        and "start_conditions" in m
        and "列表为 OR 语义（任一成员上升沿即触发/复位）" in m
        for m in warned
    ), warned


def test_multi_member_not_group_warns_and_saves(caplog):
    """not 组多成员：保存成功 + 出现 NOR 告警（warn-only）。"""
    leaf_a = "cond_" + "a1" * 16
    leaf_b = "cond_" + "b1" * 16
    grp = "cond_" + "d1" * 16
    out1 = "ssc_" + "7" * 32
    cfg = _controller(
        [
            _leaf(leaf_a, "switch.c", "c 开"),
            _leaf(leaf_b, "switch.d", "d 开"),
            {
                "id": grp,
                "type": "not",
                "label": "非合取门",
                "enabled": True,
                "conditions": [leaf_a, leaf_b],
            },
        ],
        [_switch_out(out1, [grp])],
        [leaf_a, leaf_b],
    )
    with caplog.at_level(logging.WARNING, logger=_SCHEMA_LOGGER):
        stored = validate_controller(cfg)
    assert stored["conditions"], "多成员 not 组必须照常保存（不拒存）"
    warned = [r.getMessage() for r in caplog.records]
    assert any(
        "非合取门" in m and "NOT 组为 NOR（任一成员真即假）" in m for m in warned
    ), warned


def test_multi_member_flag_set_warns_and_saves(caplog):
    """flag 多成员 set：保存成功 + 出现 OR/reset 优先告警（warn-only）。"""
    leaf_a = "cond_" + "a1" * 16
    leaf_b = "cond_" + "b1" * 16
    flg = "cond_" + "e1" * 16
    out1 = "ssc_" + "7" * 32
    cfg = _controller(
        [
            _leaf(leaf_a, "switch.c", "c 开"),
            _leaf(leaf_b, "switch.d", "d 开"),
            {
                "id": flg,
                "type": "flag",
                "label": "出差旗标",
                "enabled": True,
                "set_conditions": [leaf_a, leaf_b],
                "reset_conditions": [],
                "initial": False,
            },
        ],
        [_switch_out(out1, [flg])],
        [leaf_a, leaf_b],
    )
    with caplog.at_level(logging.WARNING, logger=_SCHEMA_LOGGER):
        stored = validate_controller(cfg)
    assert stored["conditions"], "多成员 set 列表必须照常保存（不拒存）"
    warned = [r.getMessage() for r in caplog.records]
    assert any(
        "出差旗标" in m
        and "set_conditions" in m
        and "set/reset 列表为 OR 语义（任一真，reset 优先）" in m
        for m in warned
    ), warned


def test_single_member_gates_stay_silent(caplog):
    """单成员各形态零告警：既无语义歧义也不给存量合法配置添噪音。"""
    leaf_a = "cond_" + "a1" * 16
    leaf_b = "cond_" + "b1" * 16
    cd = "cond_" + "c1" * 16
    grp = "cond_" + "d1" * 16
    flg = "cond_" + "e1" * 16
    out1 = "ssc_" + "7" * 32
    cfg = _controller(
        [
            _leaf(leaf_a, "switch.c", "c 开"),
            _leaf(leaf_b, "switch.d", "d 开"),
            {
                "id": cd,
                "type": "countdown",
                "label": "cd",
                "enabled": True,
                "seconds": 90,
                "start_conditions": [leaf_a],
                "reset_conditions": [leaf_b],
            },
            {
                "id": grp,
                "type": "not",
                "label": "not组",
                "enabled": True,
                "conditions": [leaf_a],
            },
            {
                "id": flg,
                "type": "flag",
                "label": "flg",
                "enabled": True,
                "set_conditions": [leaf_a],
                "reset_conditions": [leaf_b],
                "initial": False,
            },
        ],
        [_switch_out(out1, [cd, grp, flg])],
        [leaf_a, leaf_b],
    )
    with caplog.at_level(logging.WARNING, logger=_SCHEMA_LOGGER):
        stored = validate_controller(cfg)
    assert stored["conditions"]
    assert caplog.records == [], [r.getMessage() for r in caplog.records]
