"""Controller manager – orchestrates triggers, conditions, outputs.

Since 0.5.0 evaluation is trigger-driven: the controller's TriggerManager
fires on configured events (state changes / time / sun / HA start), the
controller debounces bursts, runs one level-based evaluation and —
whenever a timer is running — schedules a precise wakeup at the exact
moment a gate can flip on its own.

Since 0.6.0 evaluation is *directed*; since 0.7.0 triggers carry only
``routes.conditions`` (the gates their canvas wires cover) and wake the
outputs those chains reach — outputs are driven purely by condition
chains. Timed wakeups (FOR/duration expiry, debounce quiet points,
cooldown ends, time-range/sun edges) are directed too, via a precomputed
condition→outputs reverse index. Since 0.10.0 the routes-optional legacy
full sweep is config-level deprecated (schema requires routes; the
in-code legacy branch only remains as a defensive path for unknown
trigger ids), and every logged record carries the firing trigger's
entity/change description plus the per-condition verdicts of the
evaluated chains (``record["conditions"]``).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from homeassistant.const import CONF_ENTITY_ID
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
)
from homeassistant.util import dt as dt_util

from .condition_engine import ConditionEngine
from .const import (
    CONF_ABORT,
    CONF_CAPTURE,
    CONF_CLEAR,
    CONF_CONDITIONS,
    CONF_CONSUME_CONDITIONS,
    CONF_COUNT_CONDITIONS,
    CONF_INPUT_A,
    CONF_INPUT_B,
    CONF_LOGGING,
    CONF_OUTPUTS,
    CONF_RESET_CONDITIONS,
    CONF_ROUTES,
    CONF_SET_CONDITIONS,
    CONF_START,
    CONF_START_CONDITIONS,
    CONF_TRIGGERS,
    COND_COMPARE,
    COND_SNAPSHOT,
    DOMAIN,
    EVAL_DEBOUNCE_SECONDS,
    OUTPUT_FUMIHA_SERVICE,
    OUTPUT_SWITCH,
    TRG_STATE,
)
from .decision_log import DecisionLogger
from .triggers import TriggerManager

_LOGGER = logging.getLogger(__name__)


class ControllerManager:
    """Manages one controller instance."""

    def __init__(
        self, hass: HomeAssistant, controller_id: str, config: dict
    ) -> None:
        """Initialize."""
        self.hass = hass
        self.controller_id = controller_id
        self.config = config

        self.name = config.get("name", controller_id)
        self.enabled = config.get("enabled", True)
        self.triggers = config.get(CONF_TRIGGERS, [])
        self.conditions = config.get(CONF_CONDITIONS, [])
        self.outputs = config.get(CONF_OUTPUTS, [])
        self.logging_enabled = config.get(CONF_LOGGING, False)

        hub = hass.data.get(DOMAIN)
        saved_flags = (
            hub.flag_states.get(controller_id, {}) if hub is not None else {}
        )
        # Seed the cooldown flip history from the hub store (F-322): the
        # previous in-memory-only dict reset to empty on every manager
        # rebuild (panel save, entry reload, HA restart), fail-open for
        # cooldown gates. Stored as ISO strings — parse defensively, a
        # malformed entry is dropped loudly instead of poisoning the gate.
        saved_last_flip: dict[str, Any] = {}
        if hub is not None:
            for out_id, raw in (hub.last_flips.get(controller_id) or {}).items():
                try:
                    parsed = dt_util.parse_datetime(raw)
                except (TypeError, ValueError):
                    parsed = None
                if parsed is None:
                    _LOGGER.warning(
                        "Controller %s: dropping malformed last-flip entry "
                        "for output %s (%r)",
                        controller_id,
                        out_id,
                        raw,
                    )
                    continue
                if parsed.tzinfo is None:
                    # R1#5: an offset-less ISO (hand-edited/external store)
                    # seeds a naive value the cooldown comparison
                    # (utcnow − last) would TypeError on every cycle and
                    # permanently fail-close the gate — normalize to UTC
                    # right here, same shape as the stateful deadline
                    # seeding above (R2#1).
                    parsed = dt_util.as_utc(parsed)
                saved_last_flip[out_id] = parsed
        # Snapshot latch seeding (R2-6): persisted entries carry their
        # source entity; a latch captured from a DIFFERENT entity than the
        # config now names is dropped loudly (the old value would keep
        # driving compare chains invisibly). Legacy bare scalars (pre-R2
        # payloads) carry no origin and are kept once. A dropped latch also
        # re-arms its edge detector (R5-1): the stale gate seed (True from
        # the OLD source's tenure) would swallow the first rising edge, so
        # it is forced to False — the new source re-captures on the very
        # next true cycle while the gate is high — and both hub tables are
        # cleaned so no gate-only write resurrects the stale entry.
        saved_snapshots: dict[str, Any] = {}
        saved_gates: dict[str, bool] = dict(
            hub.snapshot_gates.get(controller_id, {}) if hub is not None else {}
        )
        if hub is not None:
            for sid, entry in list(
                (hub.snapshot_states.get(controller_id) or {}).items()
            ):
                cfg_src = next(
                    (
                        c.get(CONF_ENTITY_ID)
                        for c in self.conditions
                        if isinstance(c, dict) and c.get("id") == sid
                    ),
                    None,
                )
                if isinstance(entry, dict):
                    src = entry.get("entity_id")
                    if isinstance(src, str) and src != cfg_src:
                        _LOGGER.warning(
                            "Controller %s: dropping snapshot latch for %s "
                            "(captured from %r, config now reads %r) — "
                            "re-capture to re-arm",
                            controller_id,
                            sid,
                            src,
                            cfg_src,
                        )
                        saved_gates[sid] = False  # re-arm the edge (R5-1)
                        hub.snapshot_states.setdefault(controller_id, {}).pop(
                            sid, None
                        )
                        hub.snapshot_gates.setdefault(controller_id, {})[
                            sid
                        ] = False
                        continue
                    value = entry.get("value")
                else:
                    value = entry  # legacy bare scalar: origin unknown
                saved_snapshots[sid] = value
        # Stateful node seeding (0.14.0): the stored value dicts carry the
        # countdown deadline as an ISO string — the manager converts it to
        # a datetime for the engine, so a restart continues by wall-clock
        # difference (倒计时按 wall-clock 差值继续走到零). A malformed
        # deadline nulls itself loudly and KEEPS the rest of the entry (a
        # hand-edited field must not unlatch the node); the hub load ladder
        # already dropped wrong-typed fields, this pass handles str→datetime
        # (an offset-less naive ISO is ACCEPTED and normalized to UTC here —
        # the single tz gate for this field, R2#1 / 教训 R7: naive is
        # salvageable data, not a bad value).
        saved_stateful: dict[str, dict] = {}
        deadline_healed = False
        if hub is not None:
            for nid, entry in (
                hub.stateful_states.get(controller_id) or {}
            ).items():
                if not isinstance(entry, dict):
                    continue  # hub ladder already dropped non-objects
                clean = dict(entry)
                if clean.get("deadline") is not None:
                    try:
                        parsed = dt_util.parse_datetime(clean["deadline"])
                    except (TypeError, ValueError):
                        parsed = None
                    if parsed is None:
                        _LOGGER.warning(
                            "Controller %s: nulling malformed stateful "
                            "deadline for node %s (%r) — the countdown "
                            "restarts idle; the other fields are kept",
                            controller_id,
                            nid,
                            clean["deadline"],
                        )
                        clean["deadline"] = None
                        # F-473: the null used to live in the seeded copy
                        # only — the hub table and disk kept the bad string,
                        # so every restart repeated the warning. Track the
                        # heal; async_setup writes the cleaned table back.
                        deadline_healed = True
                    elif parsed.tzinfo is None:
                        # R2#1: normalize the naive form right here — the
                        # engine compares against aware utcnow and a naive
                        # deadline would TypeError every cycle
                        clean["deadline"] = dt_util.as_utc(parsed)
                    else:
                        clean["deadline"] = parsed
                saved_stateful[nid] = clean
        self.engine = ConditionEngine(
            hass,
            self.conditions,
            manager=self,
            flag_states=saved_flags,
            # snapshot latches ride the same hub store (0.13.0): seeded
            # here, written back on capture/clear (_persist_snapshots).
            # The previous-cycle capture-gate verdicts ride along (R1-3):
            # without them a rebuild (every panel save reloads the entry)
            # would treat a still-high gate as a fresh rising edge and
            # overwrite the latched value with the CURRENT reading.
            snapshot_values=saved_snapshots,
            snapshot_gates=saved_gates,
            # stateful node values ride the fifth runtime table (0.14.0):
            # seeded here (deadlines converted), written back on actions
            # (_persist_stateful) and on prev-gate movements
            # (_persist_stateful_if_changed).
            stateful_values=saved_stateful,
        )
        # F-473 self-heal write-back: the engine now holds the cleaned seed
        # (deadline=None where the store carried an unparseable string).
        # async_save_stateful_moved is sync (in-memory table + debounced
        # disk write through Store.async_delay_save, F-339) — safe inside
        # __init__; the debounced window merges the burst and Store's
        # final-write listener flushes on shutdown.
        if deadline_healed and hub is not None:
            hub.async_save_stateful_moved(
                controller_id, self._stateful_payload()
            )
        # trigger-logic groups: groups named by any trigger's signal coverage.
        # Coverage is topological (0.7.3 F-151 resolution, superseding the
        # F-120 enabled filter): a disabled trigger never fires, so keeping
        # its group pass-through harms nothing while enabling keeps anchors
        # valid across disable/enable round-trips.
        # mirrors the engine's GROUP_TYPES (priority joins in 0.19.0: a
        # signal-covered priority is a pass-through merger like the other
        # groups — the canvas offers no signal port on it, hand/API-built
        # configs may)
        gate_types = {"and", "or", "not", "priority"}
        self.engine.signal_group_ids = {
            cid
            for trg in self.triggers
            if isinstance(trg, dict)
            for cid in (trg.get(CONF_ROUTES) or {}).get("conditions") or []
            if isinstance(cid, str)
            and next(
                (
                    c
                    for c in self.conditions
                    if isinstance(c, dict) and c.get("id") == cid
                ),
                {},
            ).get("type") in gate_types
        }
        self.logger = DecisionLogger(
            hass, self.name, controller_id, enabled=self.logging_enabled
        )
        self.trigger_manager = TriggerManager(
            hass, self.triggers, self._on_trigger_fire
        )

        # Registered output entities, keyed by the stable internal output id
        # (out_cfg["entity_id"], e.g. "ssc_<hex>") — the same key used for
        # lookups during evaluation.
        self._entities: dict[str, Any] = {}
        # The first-eval gate waits for ENTITY outputs only (0.16.0): a
        # 文羽服务 output registers no entity, so counting it would block
        # the first evaluation until the 30s fallback. Entity outputs still
        # gate it exactly as before.
        self._expected_out_ids = {
            out["entity_id"]
            for out in self.outputs
            if isinstance(out, dict)
            and out.get("entity_id")
            and out.get("type", OUTPUT_SWITCH) != OUTPUT_FUMIHA_SERVICE
        }
        self._added_out_ids: set[str] = set()
        self._first_eval_pending = True
        # Rising-edge ledger of the 文羽服务 outputs (0.16.0):
        # {out_id: bool} — True = last cycle's on-gate held AND the call
        # went through. Runtime-only (reset on rebuild): a service demand
        # that survives a restart re-fires once, visible in the decision
        # log (shortcut: persisting edge state would need a runtime-store
        # format change for marginal benefit).
        self._service_prev: dict[str, bool] = {}

        # Decision-log folding ledger (0.17.0): {out_id: (decision, folded)}
        # — the decision of this output's last WRITTEN log record and the
        # count of unchanged evaluations folded away since it. Manager
        # memory only (no Store field, no config option): a rebuild or a
        # restart starts empty, so the first evaluation finds the last
        # logged decision unknown and always logs — and so does the cycle
        # after a FAILED write (log_cycle → False clears the ledger
        # wholesale, F-654: rows the disk never received must re-log on
        # the next cycle, not fold away). Deliberately NOT merged
        # into last_results — that dict is rewritten by the evaluate pass
        # before _apply_log_fold runs, so the previous decision must live
        # where the rewrite cannot clobber it (state pairing: initialized
        # here, consulted/mutated only in _apply_log_fold).
        self._log_fold: dict[str, tuple[str, int]] = {}

        # Debounced trigger firings (trigger ids + log descriptions).
        self._debounce_unsub = None
        self._pending_triggers: set[str | None] = set()
        self._pending_descs: set[str] = set()

        # Routing index (rebuilt once per manager; config is immutable here):
        # cond id → outputs whose chains contain it; trigger id → outputs it
        # may wake; ``_legacy_routing`` when any trigger lacks routes.
        self._cond_to_outs: dict[str, set[str]] = {}
        self._trg_targets: dict[str, set[str]] = {}
        self._legacy_routing = False
        self._build_route_index()

        # Serialized evaluation guard (see _async_evaluate).
        self._evaluating = False
        self._rerun_pending = False
        self._rerun_sources: set[str] = set()
        # Backlog of evaluation scope swallowed mid-run. None vs set is a
        # real distinction: ``_rerun_full`` marks a swallowed full sweep
        # (legacy trigger / wakeup without targets), ``_rerun_targets``
        # accumulates directed sets. An empty set is a valid backlog
        # (wired-to-nothing → evaluate nothing).
        self._rerun_full = False
        self._rerun_targets: set[str] = set()
        # Shared by every evaluation entry point (trigger ticks, web trial
        # runs, force_evaluate) so engine state is never mutated concurrently.
        self._eval_lock = asyncio.Lock()

        # Unload guard (set by async_unload, never reset): an evaluation
        # already in flight must not re-arm wakeups, evaluate a backlog or
        # persist flags after teardown — time/sun edges would otherwise
        # re-arm forever on the dead manager (time/sun next_wakeup always
        # offers a future edge), and a deleted controller could write its
        # flag states back into the hub store (审查 R5-5).
        self._stopped = False

        # Precise FOR-expiry wakeup (cancelled/re-armed after every cycle).
        self._for_wakeup_unsub = None
        # One-shot fallback for the init gate (see async_setup).
        self._init_fallback_unsub = None

        # Last applied flip (utc) per output id — feeds cooldown conditions.
        # Seeded from the hub store (see __init__, F-322); applied flips are
        # persisted back via _persist_last_flip.
        self._last_flip: dict[str, Any] = saved_last_flip

        # Latest evaluation result per output, served to the web panel.
        self.last_results: dict[str, dict] = {}
        self.last_cycle: str | None = None

    async def async_setup(self) -> None:
        """Register triggers and schedule a one-off old-log cleanup.

        The first evaluation is deferred until the platform entities have
        been registered (see ``async_entity_added``) so it does not idle.
        """
        # 0.10.0: triggers declare their entities explicitly (the sensor
        # pool is no longer a listening fallback), so nothing is passed in.
        self.trigger_manager.async_setup()
        self.hass.async_create_task(self.logger.async_cleanup())
        if self.outputs and not self._expected_out_ids:
            # 0.16.0: entity-less controllers (文羽服务 outputs only) have
            # no registration events to wait for — run the first evaluation
            # now instead of idling to the 30s fallback. Zero-output
            # controllers keep idling (nothing to evaluate).
            self._first_eval_pending = False
            self.hass.async_create_background_task(
                self._async_evaluate(None, ["init"]),
                f"{self.controller_id}-init",
            )
        else:
            # Fallback for the init gate: async_entity_added fires per
            # output, but HA swallows per-entity add failures — one broken
            # output would otherwise hold the first evaluation forever.
            # Force it after 30s.
            self._init_fallback_unsub = async_call_later(
                self.hass, 30, self._async_init_fallback
            )

    @callback
    def _async_init_fallback(self, _now) -> None:
        """Force the first evaluation even if some outputs never added."""
        self._init_fallback_unsub = None
        if not self._first_eval_pending:
            return
        missing = self._expected_out_ids - self._added_out_ids
        if missing:
            _LOGGER.warning(
                "Controller %s: outputs %s never registered; forcing the "
                "first evaluation without them",
                self.controller_id,
                sorted(missing),
            )
        self._first_eval_pending = False
        self.hass.async_create_background_task(
            self._async_evaluate(None, ["init-fallback"]), f"{self.controller_id}-init"
        )

    def async_unload(self) -> None:
        """Stop all triggers, timers and entity references."""
        # Set BEFORE cancelling anything: an evaluation already in flight
        # must see the guard and give up instead of re-arming or persisting
        # after teardown (审查 R5-5).
        self._stopped = True
        self.trigger_manager.async_unload()
        if self._debounce_unsub:
            self._debounce_unsub()
            self._debounce_unsub = None
        if self._init_fallback_unsub:
            self._init_fallback_unsub()
            self._init_fallback_unsub = None
        self._cancel_for_wakeup()
        self._entities.clear()
        self._added_out_ids.clear()
        self._first_eval_pending = False

    def last_flip_at(self, out_id: str):
        """UTC datetime of the last controller-applied flip, or None."""
        return self._last_flip.get(out_id)

    # ------------------------------------------------------------------
    # Entity registration
    # ------------------------------------------------------------------

    def register_entity(self, out_id: str, entity) -> None:
        """Register an output entity under its stable internal id."""
        self._entities[out_id] = entity

    def unregister_entity(self, out_id: str) -> None:
        """Drop an entity reference (called on entity removal)."""
        self._entities.pop(out_id, None)
        self._added_out_ids.discard(out_id)

    def async_entity_added(self, out_id: str) -> None:
        """Notify the manager that an output entity finished adding to hass.

        Once every expected output entity is present, the first evaluation
        is triggered instead of idling for up to one scan interval.
        """
        self._added_out_ids.add(out_id)
        if (
            self._first_eval_pending
            and self._expected_out_ids
            and self._expected_out_ids <= self._added_out_ids
        ):
            self._first_eval_pending = False
            self.hass.async_create_background_task(
                self._async_evaluate(None, ["init"]), f"{self.controller_id}-init"
            )

    @property
    def entities(self) -> dict[str, Any]:
        """Expose registered output entities (read-only view)."""
        return self._entities

    # ------------------------------------------------------------------
    # Routing index
    # ------------------------------------------------------------------

    def _build_route_index(self) -> None:
        """Precompute condition→outputs reachability and trigger targets.

        Reachability follows the graph the wires describe: output chains
        (on/off), group members, and duration start/abort inputs. A trigger
        with ``routes`` wakes the outputs its covered conditions can reach
        (routes carry conditions only — triggers never wire outputs
        directly); a trigger without ``routes`` (legacy config) flips the
        whole controller into evaluate-everything mode.
        """
        cond_by_id = {
            c["id"]: c
            for c in self.conditions
            if isinstance(c, dict) and c.get("id")
        }
        cond_to_outs: dict[str, set[str]] = {}

        def add_chain(out_id: str, cond_ids: list[str]) -> None:
            stack = list(cond_ids)
            seen: set[str] = set()
            while stack:
                cid = stack.pop()
                if cid in seen:
                    continue
                seen.add(cid)
                cond_to_outs.setdefault(cid, set()).add(out_id)
                cond = cond_by_id.get(cid)
                if not cond:
                    continue
                stack.extend(cond.get("conditions") or [])
                if cond.get(CONF_START):
                    stack.append(cond[CONF_START])
                if cond.get(CONF_ABORT):
                    stack.append(cond[CONF_ABORT])
                for key in (
                    CONF_SET_CONDITIONS,
                    CONF_RESET_CONDITIONS,
                    CONF_CAPTURE,
                    CONF_CLEAR,
                    # stateful gate edges (0.14.0): same story as the flag/
                    # snapshot edges — without them a stateful-driven chain's
                    # gate leaves drop out of the routing index
                    CONF_START_CONDITIONS,
                    CONF_CONSUME_CONDITIONS,
                    CONF_COUNT_CONDITIONS,
                ):
                    for member in cond.get(key) or []:
                        if isinstance(member, str):
                            stack.append(member)
                # compare reads its a/b ends (snapshot/literal node values)
                # during evaluation, so those nodes belong to the chain too
                for side_key in (CONF_INPUT_A, CONF_INPUT_B):
                    side = cond.get(side_key)
                    if isinstance(side, dict) and isinstance(side.get("cond"), str):
                        stack.append(side["cond"])

        for out in self.outputs:
            if not isinstance(out, dict) or not out.get("entity_id"):
                continue
            out_id = out["entity_id"]
            add_chain(out_id, out.get("on_conditions") or [])
            add_chain(out_id, out.get("off_conditions") or [])
        self._cond_to_outs = cond_to_outs

        # R3-1 entity coverage index: a compare reading an ENTITY end has
        # no legal signal wire (data nodes carry no signal port and are not
        # route targets), so its dependency is covered by the triggers
        # LISTENING to that entity — entity_id → outputs for every compare
        # entity end, consulted when the trigger targets are built below.
        # Purely static (the trigger's declared entity list is the listen
        # set), zero runtime dispatch changes.
        entity_outs: dict[str, set[str]] = {}
        for cond in cond_by_id.values():
            if not isinstance(cond, dict) or cond.get("type") != COND_COMPARE:
                continue
            outs = cond_to_outs.get(cond.get("id")) or set()
            if not outs:
                continue
            for side_key in (CONF_INPUT_A, CONF_INPUT_B):
                side = cond.get(side_key)
                if (
                    isinstance(side, dict)
                    and side.get("kind") == "entity"
                    and isinstance(side.get(CONF_ENTITY_ID), str)
                ):
                    entity_outs.setdefault(side[CONF_ENTITY_ID], set()).update(outs)

        legacy = False
        targets_by_trg: dict[str, set[str]] = {}
        for trg in self.triggers:
            if not isinstance(trg, dict):
                continue
            trg_id = trg.get("id")
            routes = trg.get(CONF_ROUTES)
            if routes is None:
                if trg.get("enabled", True):
                    # a DISABLED route-less trigger never fires; it must not
                    # degrade the enabled ones to full sweeps (WHA-F-137)
                    legacy = True
                continue
            # 0.7.0: signals flow through the condition graph only — a
            # trigger's targets are the outputs its covered conditions can
            # reach (direct output wiring was removed with v4 storage).
            targets = set()
            for cid in routes.get("conditions") or []:
                targets |= cond_to_outs.get(cid) or set()
            # R3-1: a state trigger listening to an entity a compare READS
            # re-evaluates the outputs that compare can reach — without
            # this join the "compare(entity) → literal" chain (the UI
            # default shape) has no legal wakeup path at all and the output
            # freezes after the startup evaluation. DISABLED triggers are
            # skipped (R4-5): they never register a listener, so the join
            # must not lend them targets.
            if (
                trg.get("type") == TRG_STATE
                and trg.get("enabled", True) is not False
            ):
                listen = trg.get(CONF_ENTITY_ID)
                if isinstance(listen, str):
                    listen = [listen]
                for eid in listen or []:
                    targets |= entity_outs.get(eid) or set()
            if trg_id:
                targets_by_trg[trg_id] = targets
        self._trg_targets = targets_by_trg
        self._legacy_routing = legacy

    # ------------------------------------------------------------------
    # Trigger plumbing
    # ------------------------------------------------------------------

    @callback
    def _on_trigger_fire(self, trg_id: str | None, description: str | None) -> None:
        """A trigger fired: open (or join) a debounced evaluation window.

        The window is opened once and never reset — a chatty pool delays
        evaluation by at most EVAL_DEBOUNCE_SECONDS, never indefinitely.
        """
        self._pending_triggers.add(trg_id)
        if description:
            self._pending_descs.add(description)
        if self._debounce_unsub is None:
            self._debounce_unsub = async_call_later(
                self.hass, EVAL_DEBOUNCE_SECONDS, self._async_debounced_evaluate
            )

    @callback
    def _async_debounced_evaluate(self, _now) -> None:
        self._debounce_unsub = None
        trg_ids = self._pending_triggers
        self._pending_triggers = set()
        sources = sorted(self._pending_descs) or ["unknown"]
        self._pending_descs = set()

        if self._legacy_routing or None in trg_ids:
            targets: set[str] | None = None  # legacy / unknown → full sweep
        else:
            targets = set()
            for tid in trg_ids:
                targets |= self._trg_targets.get(tid, set())
            # empty targets = wired to nothing → wakes nothing (by design)
        self.hass.async_create_background_task(
            self._async_evaluate(None, sources, targets),
            f"{self.controller_id}-evaluate",
        )

    @callback
    def _cancel_for_wakeup(self) -> None:
        if self._for_wakeup_unsub:
            self._for_wakeup_unsub()
            self._for_wakeup_unsub = None

    @callback
    def _rearm_for_wakeup(self) -> None:
        """Wake up at the earliest instant some gate may flip on its own
        (FOR/duration expiry, debounce quiet point, cooldown end, time/sun
        range edge) — and re-evaluate only the outputs it can reach."""
        if self._stopped:
            # Unload won: re-arming here would let the dead manager live on
            # forever (time/sun edges always offer a future wakeup) (R5-5).
            return
        self._cancel_for_wakeup()
        pending = self.engine.next_wakeup(self._cond_to_outs)
        if pending is None:
            return
        expiry, out_ids = pending

        @callback
        def _woken(_now) -> None:
            self._for_wakeup_unsub = None
            if self._stopped:
                return
            self.hass.async_create_task(
                self._async_evaluate(None, ["wakeup"], set(out_ids))
            )

        self._for_wakeup_unsub = async_track_point_in_time(
            self.hass, _woken, expiry
        )

    # ------------------------------------------------------------------
    # Evaluation
    # ------------------------------------------------------------------

    def _stack_targets(self, targets: set[str] | None) -> None:
        """Accumulate a swallowed run's scope. ``None`` = full sweep and
        absorbs any directed set already stacked; directed sets union."""
        if targets is None:
            self._rerun_full = True
        else:
            self._rerun_targets |= targets

    def _pop_backlog(self) -> tuple[list[str], set[str] | None]:
        """Take the swallowed sources+scope out of the backlog."""
        sources = sorted(self._rerun_sources)
        self._rerun_sources.clear()
        targets = None if self._rerun_full else set(self._rerun_targets)
        self._rerun_full = False
        self._rerun_targets = set()
        return sources, targets

    async def _async_evaluate(
        self,
        _now: Any,
        sources: list[str] | None = None,
        targets: set[str] | None = None,
    ) -> None:
        """Evaluate the outputs in ``targets`` (None = all of them); one
        output failing never blocks the rest.

        Serialized: a trigger arriving mid-run stacks its sources+targets as
        backlog and a drain pass happens afterwards, so overlapping runs
        never interleave their engine state and the backlog keeps exactly
        the scope of the runs that were swallowed (a directed swallow never
        widens into a full sweep — WHA-F-012).
        """
        if self._stopped:
            return
        if sources:
            self._rerun_sources.update(sources)
        self._stack_targets(targets)
        if self._evaluating:
            self._rerun_pending = True
            return
        await self._async_drain()

    async def _async_drain(self) -> None:
        """Run stacked evaluations until no backlog is left."""
        while True:
            if self._stopped:
                # Unload won the race mid-drain: the backlog dies with the
                # manager. _evaluating is already False here (finally ran).
                return
            self._evaluating = True
            try:
                async with self._eval_lock:
                    sources, targets = self._pop_backlog()
                    await self._async_evaluate_locked(sources, targets)
            finally:
                self._evaluating = False
                self._rearm_for_wakeup()
            if not self._rerun_pending:
                return
            self._rerun_pending = False

    async def _async_evaluate_locked(
        self,
        sources: list[str] | None = None,
        targets: set[str] | None = None,
    ) -> None:
        # Only a FULL evaluation with every expected output registered
        # retires the first-eval gate: directed or empty-coverage ticks
        # during platform load must not steal it, or late-registering
        # outputs would never receive their guaranteed first sweep — the
        # 30s fallback would pass them by too, since the gate already
        # looked retired (审查 R5-2).
        if targets is None and self._expected_out_ids <= self._added_out_ids:
            self._first_eval_pending = False
        flipped = await self.engine.step_flags()
        if flipped:
            await self._persist_flag_states()
            # A flag flip can reach outputs outside this trigger's coverage
            # (flags are global latches): widen the directed scope so their
            # chains are re-evaluated this same cycle, or they would sit
            # stale until some unrelated trigger happens to fire (审查 R1-2).
            if targets is not None:
                for fid in flipped:
                    targets |= self._cond_to_outs.get(fid) or set()
        gates_before = self.engine.snapshot_gates()
        snap_events = await self.engine.step_snapshots()
        if snap_events:
            await self._persist_snapshots()
            # same widening story as flag flips: a capture/clear flips the
            # snapshot node's verdict and every compare chain reading it
            if targets is not None:
                for sid in snap_events:
                    targets |= self._cond_to_outs.get(sid) or set()
            # R1-2: flags stepped BEFORE snapshots, so a flag whose
            # set/reset gate reads a snapshot latched on the OLD verdict.
            # Re-step the flags once — the level-latch step is idempotent
            # (members are level-evaluated, timers only continue,
            # _empty_branch_warned is deduped) — or a "capture → flag.set →
            # output" chain would wait forever for a second cycle that
            # never comes (capture gates carry no timer of their own).
            reflipped = await self.engine.step_flags()
            if reflipped:
                await self._persist_flag_states()
                if targets is not None:
                    for fid in reflipped:
                        targets |= self._cond_to_outs.get(fid) or set()
        else:
            # R2-1: eventless gate transitions (e.g. the gate DROPPED — no
            # capture/clear fires) still move the edge-detection table; a
            # stale stored verdict would swallow the next rising edge after
            # a rebuild
            self._persist_gates_if_changed(gates_before)
        restep_snaps = await self._step_stateful_and_persist(targets)
        source_desc = ", ".join(sources or ["unknown"])

        records: list[dict] = []
        for out_cfg in self.outputs:
            if not isinstance(out_cfg, dict):
                continue
            out_id = out_cfg.get("entity_id")
            if targets is not None and out_id not in targets:
                continue
            try:
                record, _details = await self._async_evaluate_output(out_cfg)
            except Exception:
                _LOGGER.exception(
                    "Error evaluating output '%s'", out_cfg.get("name", "<unknown>")
                )
                continue
            if not record:
                # Output entity not registered yet — nothing evaluated.
                continue
            record["triggered_by"] = source_desc
            # 0.17.0 tiering: applied flips and decision changes log (with
            # the accumulated folded count); unchanged repeats fold away.
            logged = self._apply_log_fold(out_id, record)
            if logged is not None:
                records.append(logged)

        if self.logging_enabled:
            # R2#3: merge the convergence re-step's snapshot events into
            # the same cycle's log rows — a capture fired by a stateful
            # flip in the re-step used to be persisted but never logged
            # F-472: concatenate the two passes instead of dict-merging —
            # a same-id capture+clear inside one cycle (main pass capture,
            # convergence re-step clear) lost one record under {**a, **b}
            # and the decision log showed only the pass that merged last.
            # Pass order is preserved (main pass first, re-step second).
            snap_records = self._snapshot_log_records(
                snap_events
            ) + self._snapshot_log_records(restep_snaps)
            if records or snap_records:
                if not await self.logger.log_cycle(records + snap_records):
                    # F-654: the rows never reached disk — clear the ledger
                    # so the next cycle re-logs them (the same
                    # unknown-last-decision contract as a rebuild) instead
                    # of folding the retry away; decision_log keeps
                    # ERROR-logging on every attempt until the disk heals.
                    self._log_fold.clear()

    async def _persist_flag_states(self) -> None:
        """Persist flag verdicts via the hub (survives reloads/restarts)."""
        if self._stopped:
            # Unload/delete won the race: the verdict is torn down with the
            # manager, and writing it back would resurrect a deleted
            # controller's flags in the hub store (审查 R5-5, R1-11). A
            # reload re-steps the gates on its first evaluation anyway.
            return
        hub = self.hass.data.get(DOMAIN)
        if hub is None:
            return
        try:
            await hub.async_save_flag_states(
                self.controller_id, self.engine.flag_states()
            )
        except Exception:
            # a failed flag save must never break the evaluation cycle; the
            # in-memory verdict is already applied and stays authoritative
            # until the next flip retries the write
            _LOGGER.exception(
                "Failed persisting flag states for %s", self.controller_id
            )

    async def _persist_snapshots(self) -> None:
        """Persist snapshot latches via the hub (survives reloads/restarts).

        The persisted shape carries each latch's source entity (R2-6) so a
        rebuilt manager can tell a stale-origin latch from a live one. Same
        teardown guard and failure contract as _persist_flag_states: a dead
        manager must not write back into the hub store, and a failed save
        never breaks the evaluation cycle — the in-memory values stay
        authoritative and the next capture/clear retries the write."""
        if self._stopped:
            return
        hub = self.hass.data.get(DOMAIN)
        if hub is None:
            return
        src_by_id = {
            c["id"]: c.get(CONF_ENTITY_ID)
            for c in self.conditions
            if isinstance(c, dict) and c.get("type") == COND_SNAPSHOT
        }
        payload = {
            sid: {"entity_id": src_by_id.get(sid), "value": value}
            for sid, value in self.engine.snapshots().items()
        }
        try:
            await hub.async_save_snapshots(
                self.controller_id,
                payload,
                self.engine.snapshot_gates(),
            )
        except Exception:
            _LOGGER.exception(
                "Failed persisting snapshot states for %s", self.controller_id
            )

    def _persist_gates_if_changed(self, gates_before: dict) -> None:
        """Sync the capture-gate table to the hub whenever it moved (R2-1).

        The engine advances the gate verdicts EVERY cycle, but capture/clear
        events only fire on value changes — persisting only on events left
        the stored table stuck at the last event's verdict (e.g. True while
        the gate has since dropped), and a rebuild seeded from that stale
        table would swallow the next rising edge inside the startup window.
        This sync path covers the eventless transitions; it updates the
        hub's in-memory table immediately (that IS the rebuild seed source)
        and defers the disk write through Store's debounce (F-339
        discipline — gate edges can flip every cycle, an immediate
        whole-table write per edge would serialize inside the eval lock).
        The event path (_persist_snapshots) already writes the fresh table
        in the same payload."""
        if self._stopped:
            return
        after = self.engine.snapshot_gates()
        if after == gates_before:
            return
        hub = self.hass.data.get(DOMAIN)
        if hub is None:
            return
        try:
            hub.async_save_snapshot_gates(self.controller_id, after)
        except Exception:
            # same contract as the other persist helpers: the in-engine
            # verdicts stay authoritative; the next moving cycle retries
            _LOGGER.exception(
                "Failed persisting snapshot gates for %s", self.controller_id
            )

    async def _step_stateful_and_persist(
        self, targets: set[str] | None
    ) -> dict[str, dict]:
        """Run the stateful step (0.14.0) with its persistence and the
        same-cycle convergence re-steps — shared by every evaluation entry
        point so engine state is never stepped differently per path.
        Returns the re-step's snapshot events ({} when none) so callers can
        merge them into their decision-log records (R2#3: a convergence
        capture/clear used to be persisted but never logged).

        Call AFTER the flag/snapshot pass. Action events (verdict flips,
        countdown start/reset/zero, consumes, counts) persist immediately
        and widen ``targets`` with the flipped nodes' outputs (same story
        as flag flips); prev-gate-only movements sync via the debounced
        if-changed compare (the snapshot-gates split, F-434/R2-1). The
        stateful verdicts moved in this pass are read by flag/snapshot
        gates one pass LATE, so the readers re-step here (the F-427/R1-2
        mirror, bounded like the main pass): flags first, then snapshots —
        which may fire new events and earn ONE more flag pass. The residual
        depth-2 staleness (a stateful gate reading a snapshot that captured
        in the re-step) is the same accepted shortcut class as the
        snapshot-vs-snapshot config-order read (step_snapshots docstring).
        """
        st_before = self._stateful_payload()
        st_events = await self.engine.step_stateful()
        if not st_events:
            self._persist_stateful_if_changed(st_before)
            return {}
        await self._persist_stateful()
        if targets is not None:
            for nid, ev in st_events.items():
                if ev.get("flipped"):
                    targets |= self._cond_to_outs.get(nid) or set()
        reflipped = await self.engine.step_flags()
        if reflipped:
            await self._persist_flag_states()
            if targets is not None:
                for fid in reflipped:
                    targets |= self._cond_to_outs.get(fid) or set()
        gates_before = self.engine.snapshot_gates()
        snap_events = await self.engine.step_snapshots()
        if snap_events:
            await self._persist_snapshots()
            if targets is not None:
                for sid in snap_events:
                    targets |= self._cond_to_outs.get(sid) or set()
            reflipped = await self.engine.step_flags()
            if reflipped:
                await self._persist_flag_states()
                if targets is not None:
                    for fid in reflipped:
                        targets |= self._cond_to_outs.get(fid) or set()
        else:
            self._persist_gates_if_changed(gates_before)
        return snap_events

    def _stateful_payload(self) -> dict:
        """Engine stateful values → the JSON-safe store shape: the countdown
        deadline datetime serializes to ISO (the load side parses it back —
        wall-clock 续走 reads the ABSOLUTE instant, so the serialized form
        never freezes the remaining time)."""
        payload: dict[str, dict] = {}
        for nid, entry in self.engine.stateful_values().items():
            clean = dict(entry)
            if isinstance(clean.get("deadline"), datetime):
                clean["deadline"] = clean["deadline"].isoformat()
            payload[nid] = clean
        return payload

    async def _persist_stateful(self) -> None:
        """Persist stateful node values via the hub (survive reloads and
        restarts). Same teardown guard and failure contract as
        _persist_flag_states: a dead manager must not write back into the
        hub store, and a failed save never breaks the evaluation cycle —
        the in-memory values stay authoritative and the next action retries
        the write."""
        if self._stopped:
            return
        hub = self.hass.data.get(DOMAIN)
        if hub is None:
            return
        try:
            await hub.async_save_stateful(
                self.controller_id, self._stateful_payload()
            )
        except Exception:
            _LOGGER.exception(
                "Failed persisting stateful states for %s", self.controller_id
            )

    def _persist_stateful_if_changed(self, before: dict) -> None:
        """Sync the stateful table to the hub whenever it moved without an
        action event (prev-gate transitions — a stale stored verdict would
        swallow the next rising edge after a rebuild, the F-434 lesson).
        Debounced like the snapshot gate table (R2-1/F-339): gate levels
        can flip every cycle and an immediate whole-table write per edge
        would serialize inside the eval lock; the in-memory table updates
        immediately (that IS the rebuild seed source)."""
        if self._stopped:
            return
        after = self._stateful_payload()
        if after == before:
            return
        hub = self.hass.data.get(DOMAIN)
        if hub is None:
            return
        try:
            hub.async_save_stateful_moved(self.controller_id, after)
        except Exception:
            # same contract as the other persist helpers: the in-engine
            # values stay authoritative; the next moving cycle retries
            _LOGGER.exception(
                "Failed persisting stateful gates for %s", self.controller_id
            )

    def _snapshot_log_records(self, snap_events: dict[str, dict]) -> list[dict]:
        """Decision-log event lines for captures/clears (0.13.0). Purely
        structural — the value rides the ``value`` key and the panel
        localizes the display from ``decision`` (capture/clear); the record
        itself carries no user-facing copy (R1-6, F-338 family)."""
        records: list[dict] = []
        for sid, ev in snap_events.items():
            cond = next(
                (
                    c
                    for c in self.conditions
                    if isinstance(c, dict) and c.get("id") == sid
                ),
                None,
            )
            label = (cond or {}).get("label") or sid
            if ev["event"] == "capture":
                records.append(
                    {"output": label, "decision": "capture", "value": ev.get("value")}
                )
            else:
                records.append({"output": label, "decision": "clear"})
        return records

    def _apply_log_fold(self, out_id: str, record: dict) -> dict | None:
        """Decision-log tiering (0.17.0): fold unchanged evaluations out.

        applied=True (the entity was really written) and a decision CHANGE
        (off→hold 摇摆, entity untouched) always log; a repeated decision
        with nothing applied only bumps the in-memory counter. Returns the
        record to log — carrying the accumulated ``folded`` count (0
        included, uniform shape) — or ``None`` when it is folded away.
        capture/clear event lines never pass through here (they log as
        events, not per-output decisions), and records of managers with
        logging disabled pass through untouched (nothing is written to
        disk, so the last-logged decision stays unknown by contract).

        Ledger contract (see ``__init__``): ControllerManager memory only,
        keyed by out_id; unknown last decision (first cycle after a
        rebuild/restart) always logs; the counter rides until the next
        logged record flushes it. A missing decision/applied key raises
        loudly instead of silently folding.
        """
        if not self.logging_enabled:
            return record
        decision = record["decision"]
        prev = self._log_fold.get(out_id)
        if prev is not None and prev[0] == decision and not record["applied"]:
            self._log_fold[out_id] = (decision, prev[1] + 1)
            return None
        self._log_fold[out_id] = (decision, 0)
        record["folded"] = prev[1] if prev is not None else 0
        return record

    async def _persist_last_flip(self, out_id: str) -> None:
        """Persist one applied flip via the hub (cooldown history, F-322).

        Same teardown guard as _persist_flag_states: a dead manager must
        not write its flip back into the hub store (审查 R5-5). A failed
        save never breaks the evaluation cycle — the in-memory value stays
        authoritative and the next applied flip retries the write."""
        if self._stopped:
            return
        hub = self.hass.data.get(DOMAIN)
        if hub is None:
            return
        try:
            await hub.async_save_last_flip(
                self.controller_id, out_id, self._last_flip[out_id]
            )
        except Exception:
            _LOGGER.exception(
                "Failed persisting last-flip for %s/%s",
                self.controller_id,
                out_id,
            )

    async def _async_evaluate_output(
        self, out_cfg: dict, detailed: bool = False
    ) -> tuple[dict, dict | None]:
        """Evaluate one output and apply its action.

        Returns ``(record, details)``; ``details`` is populated only when
        ``detailed`` is set (web trial-run) and carries per-condition results.
        """
        out_id = out_cfg.get("entity_id")
        if not out_id:
            _LOGGER.warning(
                "Output without entity_id is skipped: %r", out_cfg.get("name")
            )
            return {}, None

        if out_cfg.get("type", OUTPUT_SWITCH) == OUTPUT_FUMIHA_SERVICE:
            return await self._async_evaluate_service_output(out_cfg, detailed)

        entity = self._entities.get(out_id)
        if entity is None:
            return {}, None
        if getattr(entity, "entity_id", None) is None:
            # Entity object exists but has not been added to hass yet.
            return {}, None

        on_ids = out_cfg.get("on_conditions", [])
        off_ids = out_cfg.get("off_conditions", [])

        on_met, on_details = await self.engine.evaluate_detailed(on_ids, out_id)
        off_met, off_details = await self.engine.evaluate_detailed(off_ids, out_id)

        decision = "hold"
        applied = False
        overridden = False
        if off_met:
            decision = "off"
            if entity.is_on:
                if await entity.async_controller_turn_off():
                    applied = True
                else:
                    overridden = True
        elif on_met:
            decision = "on"
            if not entity.is_on:
                if await entity.async_controller_turn_on():
                    applied = True
                else:
                    overridden = True

        if applied:
            self._last_flip[out_id] = dt_util.utcnow()
            await self._persist_last_flip(out_id)

        record = {
            "output": out_cfg.get("name"),
            "decision": decision,
            "on_met": on_met,
            "off_met": off_met,
            "applied": applied,
            "override": overridden,
            # 0.10.0 causal detail: per-condition verdicts of the evaluated
            # chains (same code path as before — evaluate_detailed only adds
            # the trace dict), so the decision log answers "why" per cycle.
            # 0.12.0: the full-pool "readings" snapshot is retired with the
            # sensor-pool mechanism itself (old log files keep theirs).
            "conditions": {**on_details, **off_details},
        }

        self.last_results[out_id] = {
            "entity_id": entity.entity_id,
            "state": "on" if entity.is_on else "off",
            "decision": decision,
            "on_met": on_met,
            "off_met": off_met,
            "applied": applied,
            "override": overridden,
            "evaluated_at": dt_util.now().isoformat(),
        }
        self.last_cycle = dt_util.now().isoformat()

        if not detailed:
            return record, None
        return record, {
            "decision": decision,
            "on_met": on_met,
            "off_met": off_met,
            "on_conditions": on_details or {},
            "off_conditions": off_details or {},
            # applied/override feed the trial-run badge suffixes (✓ / ✋) —
            # without them the panel could never show a manual-override
            # interception (WHA-F-266; mirrors last_results above).
            "applied": applied,
            "override": overridden,
        }

    async def _async_evaluate_service_output(
        self, out_cfg: dict, detailed: bool = False
    ) -> tuple[dict, dict | None]:
        """Evaluate one 文羽服务 output (0.16.0) and apply its action.

        RISING-EDGE service bus call: the on chain (off wins, the same
        precedence as flips) must go False→True before ``{domain, service}``
        is called once — a level-held gate must not re-fire every cycle.
        The edge ledger (``_service_prev``) is runtime-only: after a reload/
        restart a still-true gate re-fires once, visible in the decision
        log. A missing service (integration uninstalled — 决策 4) or a
        failed call raises the UNAVAILABLE face LOUDLY: an ERROR log line
        every attempt, the edge stays alive so the next cycle retries, and
        the record carries applied=False — never a silent drop."""
        out_id = out_cfg["entity_id"]
        on_ids = out_cfg.get("on_conditions", [])
        off_ids = out_cfg.get("off_conditions", [])
        on_met, on_details = await self.engine.evaluate_detailed(on_ids, out_id)
        off_met, off_details = await self.engine.evaluate_detailed(off_ids, out_id)

        gate = on_met and not off_met
        applied = False
        decision = "hold"
        if gate and not self._service_prev.get(out_id, False):
            decision = "call"
            domain = out_cfg.get("domain") or ""
            service = out_cfg.get("service") or ""
            if self.hass.services.has_service(domain, service):
                try:
                    await self.hass.services.async_call(
                        domain, service, blocking=True
                    )
                except Exception:  # noqa: BLE001 — 服务实现可抛任意异常
                    _LOGGER.exception(
                        "服务输出「%s」调用 %s.%s 失败：本拍不生效，门保持"
                        "期间下一评估周期重试",
                        out_cfg.get("name") or out_id,
                        domain,
                        service,
                    )
                else:
                    applied = True
                    self._last_flip[out_id] = dt_util.utcnow()
                    await self._persist_last_flip(out_id)
            else:
                _LOGGER.error(
                    "服务输出「%s」的 %s.%s 未注册（集成缺装或服务不存在）："
                    "节点显式不可用，本拍不执行，门保持期间每周期重试",
                    out_cfg.get("name") or out_id,
                    domain,
                    service,
                )
        # Edge bookkeeping: consume on a successful call and KEEP the
        # consumption while the gate holds (R2#1: the old
        # ``bool(gate and applied)`` recomputed the ledger every cycle, so
        # the cycle AFTER a successful call wrote False — a level-held gate
        # re-fired every SECOND cycle. 门真∧(本拍成功或上拍已记账)=保持；
        # a failed/missing call keeps the edge alive (retry next cycle); a
        # dropped gate re-arms naturally.
        prev_held = self._service_prev.get(out_id, False)
        self._service_prev[out_id] = bool(gate and (prev_held or applied))

        record = {
            "output": out_cfg.get("name"),
            "decision": decision,
            "on_met": on_met,
            "off_met": off_met,
            "applied": applied,
            "override": False,
            "conditions": {**on_details, **off_details},
        }
        self.last_results[out_id] = {
            "entity_id": None,
            "state": "call" if applied else "hold",
            "decision": decision,
            "on_met": on_met,
            "off_met": off_met,
            "applied": applied,
            "override": False,
            "evaluated_at": dt_util.now().isoformat(),
        }
        self.last_cycle = dt_util.now().isoformat()

        if not detailed:
            return record, None
        return record, {
            "decision": decision,
            "on_met": on_met,
            "off_met": off_met,
            "on_conditions": on_details or {},
            "off_conditions": off_details or {},
            "applied": applied,
            "override": False,
        }

    def runtime_snapshot(self) -> dict:
        """Live view of this controller for the web panel."""
        return {
            "outputs": dict(self.last_results),
            "last_cycle": self.last_cycle,
            "triggers": len(self.triggers),
            "trigger_errors": self.trigger_manager.register_errors,
            # R2#9 + F-461 minimal read faces: the fifth-table runtime
            # mirror (deadline ISO via _stateful_payload, everything else
            # verbatim) and the snapshot latch values — tally counts, quota
            # remaining, countdown deadlines and latched snapshot values
            # have no other read surface (the panel renders none of them
            # yet; scripts / future views read them from /config runtime).
            "stateful": self._stateful_payload(),
            "snapshots": dict(self.engine.snapshots()),
        }

    async def async_evaluate_with_details(self) -> dict:
        """Run one evaluation cycle now and return per-condition results.

        Semantically identical to a trigger-driven tick (writes are applied,
        the cycle is logged); the extra detail powers the editor trial-run.
        Shares the evaluation lock with trigger ticks so engine state is
        never mutated concurrently.
        """
        async with self._eval_lock:
            return await self._async_evaluate_with_details_locked()

    async def _async_evaluate_with_details_locked(self) -> dict:
        flipped = await self.engine.step_flags()
        if flipped:
            await self._persist_flag_states()
        gates_before = self.engine.snapshot_gates()
        snap_events = await self.engine.step_snapshots()
        if snap_events:
            await self._persist_snapshots()
            # R1-2: same-cycle flag convergence as _async_evaluate_locked
            reflipped = await self.engine.step_flags()
            if reflipped:
                await self._persist_flag_states()
        else:
            self._persist_gates_if_changed(gates_before)  # R2-1
        restep_snaps = await self._step_stateful_and_persist(None)
        outputs: dict[str, dict] = {}
        conditions: dict[str, bool] = {}
        records: list[dict] = []
        for out_cfg in self.outputs:
            if not isinstance(out_cfg, dict):
                continue
            try:
                record, details = await self._async_evaluate_output(
                    out_cfg, detailed=True
                )
            except Exception:
                _LOGGER.exception(
                    "Error evaluating output '%s'", out_cfg.get("name", "<unknown>")
                )
                continue
            if not record:
                continue
            outputs[out_cfg["entity_id"]] = details or {}
            # 0.17.0 tiering, same gate as _async_evaluate_locked: the trial
            # cycle logs through the fold (its unchanged repeats fold away);
            # the panel display rides ``details`` untouched.
            logged = self._apply_log_fold(out_cfg["entity_id"], record)
            if logged is not None:
                records.append(logged)
            for key in ("on_conditions", "off_conditions"):
                conditions.update((details or {}).get(key) or {})

        if self.logging_enabled:
            # R2#3: same merge as _async_evaluate_locked
            # F-472: concatenate the two passes instead of dict-merging —
            # a same-id capture+clear inside one cycle (main pass capture,
            # convergence re-step clear) lost one record under {**a, **b}
            # and the decision log showed only the pass that merged last.
            # Pass order is preserved (main pass first, re-step second).
            snap_records = self._snapshot_log_records(
                snap_events
            ) + self._snapshot_log_records(restep_snaps)
            if records or snap_records:
                if not await self.logger.log_cycle(records + snap_records):
                    # F-654: same ledger reset as the trigger cycle — the
                    # trial run only folds like every other entrance while
                    # its rows actually land on disk.
                    self._log_fold.clear()

        self._rearm_for_wakeup()
        return {"outputs": outputs, "conditions": conditions}

    async def async_observe_conditions(self) -> dict:
        """Read-only evaluation for the panel's live status display.

        Evaluates every condition reachable from the output chains (sharing
        the eval lock and timer ledgers with real cycles — a duration stays
        consistent), but applies nothing: no flips, no log, no last_flip.
        """
        async with self._eval_lock:
            all_ids: list[str] = []
            seen: set[str] = set()
            stack: list[str] = []
            for out in self.outputs:
                if not isinstance(out, dict):
                    continue
                stack.extend(out.get("on_conditions") or [])
                stack.extend(out.get("off_conditions") or [])
            gate_keys = (
                "conditions",
                CONF_START,
                CONF_ABORT,
                CONF_SET_CONDITIONS,
                CONF_RESET_CONDITIONS,
                # snapshot capture/clear members and compare a/b cond
                # references join the walk (a/b are dicts — the loop below
                # takes their "cond" key)
                CONF_CAPTURE,
                CONF_CLEAR,
                # stateful gate members (0.14.0) join the same walk
                CONF_START_CONDITIONS,
                CONF_CONSUME_CONDITIONS,
                CONF_COUNT_CONDITIONS,
                CONF_INPUT_A,
                CONF_INPUT_B,
            )
            by_id = {
                c["id"]: c
                for c in self.conditions
                if isinstance(c, dict) and c.get("id")
            }
            while stack:
                cid = stack.pop()
                if cid in seen:
                    continue
                seen.add(cid)
                all_ids.append(cid)
                cond = by_id.get(cid)
                if not cond:
                    continue
                for key in gate_keys:
                    val = cond.get(key)
                    if isinstance(val, list):
                        stack.extend(val)
                    elif isinstance(val, str):
                        stack.append(val)
                    elif isinstance(val, dict) and isinstance(val.get("cond"), str):
                        stack.append(val["cond"])
            # cooldown needs the evaluating output's context; evaluate each
            # condition once per output whose chain contains it and keep the
            # best verdict (any output seeing it satisfied → satisfied)
            results: dict[str, bool] = {}
            for cid in all_ids:
                verdict = False
                outs = self._cond_to_outs.get(cid) or ()
                try:
                    if outs:
                        for out_id in outs:
                            _, det = await self.engine.evaluate_detailed([cid], out_id)
                            if det.get(cid, False):
                                verdict = True
                                break
                    else:
                        # defensive: validated stores always carry entity_id
                        # on outputs, so outs is never empty in practice
                        _, det = await self.engine.evaluate_detailed([cid], None)
                        verdict = det.get(cid, False)
                except Exception:
                    _LOGGER.exception(
                        "Observe: error evaluating condition '%s'", cid
                    )
                results[cid] = verdict
            # Deliberately NO _rearm_for_wakeup here: observe is read-only
            # (WHA-F-130) — re-arming from a GET would let merely opening
            # the editor derive a real evaluation (and actuation). Any
            # trigger/real cycle re-arms anyway.
            return {"conditions": results}

    async def async_evaluate_output(self, out_id: str) -> None:
        """Evaluate only the output identified by its internal id (service API)."""
        out_cfg = next(
            (
                out
                for out in self.outputs
                if isinstance(out, dict) and out.get("entity_id") == out_id
            ),
            None,
        )
        if out_cfg is None:
            _LOGGER.warning("Unknown output id '%s'; nothing to evaluate", out_id)
            return
        async with self._eval_lock:
            flipped = await self.engine.step_flags()
            if flipped:
                await self._persist_flag_states()
            gates_before = self.engine.snapshot_gates()
            snap_events = await self.engine.step_snapshots()
            if snap_events:
                await self._persist_snapshots()
                # R1-2: same-cycle flag convergence as _async_evaluate_locked
                reflipped = await self.engine.step_flags()
                if reflipped:
                    await self._persist_flag_states()
            else:
                self._persist_gates_if_changed(gates_before)  # R2-1
            restep_snaps = await self._step_stateful_and_persist(None)
            try:
                record, _details = await self._async_evaluate_output(out_cfg)
            except Exception:
                _LOGGER.exception(
                    "Error evaluating output '%s'", out_cfg.get("name", out_id)
                )
                return
            # 0.17.0 tiering: the service-API single-output record folds
            # like every other entrance; capture/clear rows stay unconditional
            logged = self._apply_log_fold(out_id, record) if record else None
            if self.logging_enabled:
                # R2#3: same merge as _async_evaluate_locked
                # F-472: same two-pass concat as the full-cycle entrances
                snap_records = self._snapshot_log_records(
                    snap_events
                ) + self._snapshot_log_records(restep_snaps)
                if logged or snap_records:
                    if not await self.logger.log_cycle(
                        ([logged] if logged else []) + snap_records
                    ):
                        # F-654: same ledger reset as the other entrances
                        self._log_fold.clear()
            # F-660: unconditional re-arm like the other two entrances (the
            # trigger cycle's drain finally and the trial run) — R1-fix had
            # moved this inside the logging gate, so a default logging-off
            # controller that started a duration/`for` timer through this
            # service entrance never woke itself at expiry (the engine owns
            # no timers of its own; next_wakeup is the only self-wake
            # channel).
            self._rearm_for_wakeup()
