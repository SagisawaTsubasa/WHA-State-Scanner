# -*- coding: utf-8 -*-
"""Priority merge node canvas verification (0.19.0, DOM truth, headless).

Loads the REAL panel module with a REAL controller config carrying a
priority node (3 terminals, 3 wired members), enters the editor and pins:
  1. dynamic terminals: one visible input dot per terminal, rank grips 1..n;
  2. load wiring: member wire i lands on input_(i+1) (SVG classes + data);
  3. ＋/－ buttons: add/remove dots and keep the model terminals in step,
     clamped to 2..8 (vendor removeNodeInput drops the popped wire);
  4. drag re-rank: a REAL pointer drag of a grip re-orders the terminals,
     the wires FOLLOW the terminals (same source→target pairs, renumbered
     SVG input classes) and no stray wire is created by the gesture
     (mousedown fencing) — the model member order follows the new ranks;
  5. save→reload round-trip: PUT via the stubbed fetchWithAuth, re-enter
     the editor — terminal count and wire topology identical.

Follows dev/test_ports.py: in-process HTTP server (daemon thread), hass
stub with fetchWithAuth, Playwright chromium headless.

Usage: python dev/test_priority.py  → exit 0 = all checks passed
"""

import http.server
import json
import os
import sys
import threading

from playwright.sync_api import sync_playwright

DEV_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(DEV_DIR)
PORT = 8787

_HEX = "a" * 32
_P, _A, _B, _C = "cond_p" + "0" * 26, "cond_a" + "1" * 25, "cond_b" + "2" * 25, "cond_c" + "3" * 25

# 3 terminals, members [B(lit true), A(lit true), C(empty group)] — the
# wired members share the source output_1 → priority input_N shape every
# gate wire uses.
_CONTROLLER = {
    "name": "priority-canvas",
    "enabled": True,
    "logging_enabled": False,
    "triggers": [],
    "conditions": [
        {"id": _A, "type": "literal", "label": "A", "enabled": True,
         "value_type": "number", "value": 1},
        {"id": _B, "type": "literal", "label": "B", "enabled": True,
         "value_type": "number", "value": 2},
        {"id": _C, "type": "or", "label": "C", "enabled": True,
         "conditions": []},
        {"id": _P, "type": "priority", "label": "优先级", "enabled": True,
         "conditions": [_B, _A, _C], "terminals": 3},
    ],
    "outputs": [
        {"name": "o", "type": "switch", "entity_id": "ssc_" + _HEX,
         "on_conditions": [_P], "off_conditions": []},
    ],
}

_DB = {"ctrl_pri01": json.loads(json.dumps(_CONTROLLER))}


_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>wha priority test</title></head>
<body>
  <div id="standalone-host"></div>
  <script type="module">
    const db = %DB%;
    window.__db = db;
    const json = (data, status = 200) =>
      new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
    const hassStub = {
      language: "zh-Hans",
      states: {},
      async fetchWithAuth(url, opts = {}) {
        if (url.endsWith("/config"))
          return json({ ok: true, controllers: db });
        const m = url.match(/\\/controllers\\/([^/]+)$/);
        if (m && opts.method === "PUT") {
          const body = opts.body ? JSON.parse(await opts.body) : {};
          db[m[1]] = body;
          return json({ ok: true, id: m[1] });
        }
        return json({ ok: true });
      },
    };
    window.hassStub = hassStub;

    await import("/sensor_switch_controller/panel.js");
    const a = document.createElement("sensor-switch-controller-panel");
    a.hass = hassStub;
    document.getElementById("standalone-host").appendChild(a);
    a._nav("#/editor/ctrl_pri01");
    window.__panel = a;
  </script>
</body></html>
""".replace("%DB%", json.dumps({_k: json.loads(json.dumps(_v)) for _k, _v in _DB.items()}))


class Handler(http.server.SimpleHTTPRequestHandler):
    def translate_path(self, path):
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean.startswith("/sensor_switch_controller/"):
            rel = clean[len("/sensor_switch_controller/"):]
            return os.path.join(
                REPO_ROOT, "custom_components", "sensor_switch_controller", "static", *rel.split("/")
            )
        if clean in ("/", "/priority.html"):
            return os.path.join(DEV_DIR, "_priority_page.html")
        return super().translate_path(clean)

    def log_message(self, fmt, *args):  # keep test output clean
        pass


def _canvas(panel="window.__panel"):
    return f"{panel}.shadowRoot"


def main():
    page_path = os.path.join(DEV_DIR, "_priority_page.html")
    with open(page_path, "w", encoding="utf-8") as f:
        f.write(_PAGE)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{PORT}/")
            page.wait_for_timeout(1500)  # vendor drawflow + canvas import

            canvas = _canvas()
            prio_node = (
                f"{canvas}.querySelector('.drawflow .cond-priority')"
            )

            # ---- 1. dynamic terminals: 3 dots, rank grips 1..3
            dots = page.evaluate(
                f"() => {prio_node}.querySelectorAll('.inputs .input').length"
            )
            assert dots == 3, f"priority node must start with 3 terminals, got {dots}"
            print("[terminals] fresh node renders 3 input dots")
            ranks = page.evaluate(
                f"() => [...{prio_node}.querySelectorAll('.wha-prio-grip')]"
                ".map((g) => g.textContent)"
            )
            assert ranks == ["1", "2", "3"], f"rank grips wrong: {ranks}"
            print(f"[terminals] rank grips 1..3 visible: {ranks}")

            # ---- 2. load wiring: members [B, A, C] land on input_1..3
            def _wire_map():
                return page.evaluate(
                    """() => {
                      const p = window.__panel;
                      const df = p._editor.df;
                      const nid = [...p._editor.condToNode.entries()]
                        .find(([cid]) => cid.startsWith('cond_p'))[1];
                      const node = df.drawflow.drawflow[df.module].data[String(nid)];
                      const out = {};
                      for (const [port, def] of Object.entries(node.inputs))
                        out[port] = def.connections.map((c) => c.node);
                      const svg = {};
                      for (const g of df.container.querySelectorAll(
                        '.connection.node_in_node-' + nid)) {
                        const cls = [...g.classList];
                        const src = cls.find((c) => c.startsWith('node_out_node-'));
                        const inp = cls.find((c) => /^input_\\d+$/.test(c));
                        svg[src + '|' + inp] = true;
                      }
                      return { data: out, svg: Object.keys(svg),
                               conds: p._editor.controller.conditions
                                 .find((c) => c.id.startsWith('cond_p')).conditions };
                    }"""
                )

            wm = _wire_map()
            assert set(wm["data"]) == {"input_1", "input_2", "input_3"}, wm["data"]
            assert wm["conds"] == [_B, _A, _C], (
                f"load wiring order wrong: {wm['conds']}"
            )
            assert len(wm["svg"]) == 3, f"expected 3 wires, svg={wm['svg']}"
            print(f"[load] members land in port order: {wm['conds']}")

            # ---- 3. ＋/－ buttons
            page.evaluate(
                f"() => {prio_node}.querySelector('[data-prio=\"add\"]').click()"
            )
            page.wait_for_timeout(150)
            dots = page.evaluate(
                f"() => {prio_node}.querySelectorAll('.inputs .input').length"
            )
            assert dots == 4, f"＋ must add a terminal: {dots}"
            terms = page.evaluate(
                "() => window.__panel._editor.controller.conditions"
                ".find((c) => c.id.startsWith('cond_p')).terminals"
            )
            assert terms == 4, f"model terminals not updated: {terms}"
            print("[add] ＋ → 4 dots, model terminals=4")

            page.evaluate(
                f"() => {prio_node}.querySelector('[data-prio=\"sub\"]').click()"
            )
            page.wait_for_timeout(150)
            dots = page.evaluate(
                f"() => {prio_node}.querySelectorAll('.inputs .input').length"
            )
            assert dots == 3, f"－ must remove a terminal: {dots}"
            # the popped terminal (input_4) was unwired — no member lost
            conds = page.evaluate(
                "() => window.__panel._editor.controller.conditions"
                ".find((c) => c.id.startsWith('cond_p')).conditions"
            )
            assert conds == [_B, _A, _C], f"unwired pop must keep members: {conds}"
            print("[sub] － → 3 dots, members unchanged (popped port was unwired)")

            # ---- 4. REAL pointer drag of grip 3 (C) onto position 1
            # (plain CSS — Playwright's engine pierces open shadow roots)
            grip = page.locator(
                ".drawflow .cond-priority .inputs .input:nth-child(3) .wha-prio-grip"
            )
            target = page.locator(
                ".drawflow .cond-priority .inputs .input:nth-child(1)"
            )
            gbox = grip.bounding_box()
            tbox = target.bounding_box()
            assert gbox and tbox, f"grip/target boxes missing: {gbox} {tbox}"
            wires_before = page.evaluate(
                "() => window.__panel._editor.df.container"
                ".querySelectorAll('.connection').length"
            )
            # 3 member wires + 1 priority→output chain wire = 4 total
            assert wires_before == 4, (
                f"expected 4 connections before drag: {wires_before}"
            )
            page.mouse.move(gbox["x"] + gbox["width"] / 2, gbox["y"] + gbox["height"] / 2)
            page.mouse.down()
            page.mouse.move(tbox["x"] + tbox["width"] / 2, tbox["y"] + tbox["height"] / 2, steps=8)
            page.mouse.up()
            page.wait_for_timeout(250)

            wm = _wire_map()
            assert wm["conds"] == [_C, _B, _A], (
                f"drag must move C (old port 3) to rank 1: {wm['conds']}"
            )
            # wires FOLLOW the terminals: still 3 member wires, same pairs
            assert len(wm["svg"]) == 3, f"drag must not drop wires: {wm['svg']}"
            wires_after = page.evaluate(
                "() => window.__panel._editor.df.container"
                ".querySelectorAll('.connection').length"
            )
            assert wires_before == wires_after, (
                f"drag must not create stray wires (fencing): {wires_before}→{wires_after}"
            )
            ranks = page.evaluate(
                f"() => [...{prio_node}.querySelectorAll('.wha-prio-grip')]"
                ".map((g) => g.textContent)"
            )
            assert ranks == ["1", "2", "3"], f"grips must renumber: {ranks}"
            # SVG input classes renumbered: every wire lands on input_1..3
            for entry in wm["svg"]:
                assert "input_4" not in entry, f"stale input class: {entry}"
            print(f"[drag] C→rank1: model order {wm['conds']}, wires intact")

            # ---- 5. save → reload round-trip (PUT stub + re-enter editor)
            page.evaluate("() => window.__panel._saveEditor()")
            page.wait_for_timeout(400)
            stored = page.evaluate(
                "() => window.__db['ctrl_pri01'].conditions"
                ".find((c) => c.id.startsWith('cond_p'))"
            )
            assert stored["terminals"] == 3, f"saved terminals wrong: {stored}"
            assert stored["conditions"] == [_C, _B, _A], f"saved order wrong: {stored}"
            page.evaluate("() => window.__panel._nav('#/overview')")
            page.wait_for_timeout(200)
            page.evaluate("() => window.__panel._nav('#/editor/ctrl_pri01')")
            page.wait_for_timeout(1500)
            wm = _wire_map()
            assert wm["conds"] == [_C, _B, _A], f"reload order wrong: {wm['conds']}"
            dots = page.evaluate(
                f"() => {prio_node}.querySelectorAll('.inputs .input').length"
            )
            assert dots == 3, f"reload terminals wrong: {dots}"
            assert len(wm["svg"]) == 3, f"reload wires wrong: {wm['svg']}"
            print(f"[roundtrip] save→reload: 3 terminals, order {wm['conds']}, 3 wires")

            assert not errors, f"page errors: {errors}"
            print("[PASS] all priority canvas checks passed")
    finally:
        server.shutdown()
        try:
            os.remove(page_path)
        except OSError:
            pass


if __name__ == "__main__":
    main()
