"""Wave 3C end-to-end security, concurrency, and Studio 2.0 productivity tests:

1. [P1-1] ``cad_live_draw(mode="watched_dxf")`` sandbox isolation & symlink/hardlink defense:
   - Blocks cross-task overwrite (``tasks/<other_id>/output/*.dxf``)
   - Blocks immutable checkpoint overwrite (``.cad-checkpoints/*.dxf``)
   - Blocks preference/regression vault overwrite (``.cad-memory/*``)
   - Blocks uploads overwrite (``uploads/*.dxf``)
   - Blocks symlink escape inside workspace via ``lstat()`` walk BEFORE ``.resolve()``
   - Allows current livedraw ``out_dir`` and dedicated ``workspace_root / "live_sessions"``
2. [P2-5] ``/api/v1/tasks/generate-stream`` async cancellation & slot release:
   - 6 consecutive rapid client disconnects/reconnects never trigger false HTTP 429
   - Immediately releases semaphore slots via ``cancel_event`` + ``slot.abort()``
3. Studio 2.0 Productivity Upgrades:
   - Strict SHA-256 CSP, zero inline event handlers, and ``node --check`` across all Studio JS
   - ``#btnMeasure2D`` (``📏 测量``, ``M`` / ``Esc``): OSNAP ``□ 端点`` / ``△ 中点`` / ``○ 圆心`` / ``◇ 象限点``,
     circle/arc rim-to-center snap, single circle ``R / Ø`` readout, and 2-point ``L / ΔX / ΔY / ∠`` HUD card
   - ``#btnIsolateLayer2D`` (``LAYISO``) & ``#btnUnisolateLayer2D`` (``LAYUNISO``) exact snapshot round-trip
   - Global Command Palette (``Ctrl+K`` / ``⌘K``) fuzzy search + keyboard execution & ``?`` shortcuts card
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.mcp import MCPWorkspaceSandbox, call_mcp_tool, create_mcp_http_app
from cad_skill_core.mcp.studio_ui import render_studio_html


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for Studio JS tests")
    return node


def _run_node(tmp_path: Path, name: str, script: str) -> dict:
    script_path = tmp_path / name
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([_node(), str(script_path)], capture_output=True, encoding="utf-8", check=True)
    return json.loads(proc.stdout.strip().splitlines()[-1])


REPO_ROOT = Path(__file__).resolve().parents[4]
SLD_SPEC = json.loads((REPO_ROOT / "examples" / "electrical_sld_spec.json").read_text(encoding="utf-8"))
PAVEMENT_SPEC = json.loads((REPO_ROOT / "examples" / "pavement_structure_spec.json").read_text(encoding="utf-8"))


def test_p1_1_watched_dxf_blocks_cross_task_checkpoint_memory_upload_and_symlinks(tmp_path: Path) -> None:
    ws = tmp_path / "sec_ws"
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir(parents=True)
    outside_victim = outside_dir / "victim.dxf"
    outside_victim.write_text("OUTSIDE_DO_NOT_TOUCH", encoding="utf-8")

    app = create_mcp_http_app(ws)
    sb: MCPWorkspaceSandbox = app.state.sandbox
    try:
        client = TestClient(app)

        # 1. Create source task A (electrical SLD with multi-stage journal) and protected task B
        gen_a = client.post("/api/v1/tasks/generate", json={"domain": "electrical_sld", "spec": SLD_SPEC})
        assert gen_a.status_code == 200, gen_a.text
        task_a_id = gen_a.json()["task_id"]
        task_a_dxf = next(Path(a["path"]) for a in gen_a.json()["artifacts"] if a["name"].endswith(".dxf"))

        gen_b = client.post("/api/v1/tasks/generate", json={"domain": "pavement", "spec": PAVEMENT_SPEC})
        assert gen_b.status_code == 200, gen_b.text
        task_b_id = gen_b.json()["task_id"]
        task_b_dxf = next(Path(a["path"]) for a in gen_b.json()["artifacts"] if a["name"].endswith(".dxf"))
        task_b_sha = _sha256(task_b_dxf)

        # 2. Create an immutable checkpoint, a .cad-memory artifact, and an uploaded DXF
        cp_res = client.post(
            "/api/v1/checkpoints",
            json={"action": "create", "dxf_path": str(task_b_dxf), "label": "immutable-snap"},
        )
        assert cp_res.status_code == 200, cp_res.text
        cp_files = list(sb.checkpoint_dir.rglob("*.dxf"))
        assert cp_files, "expected checkpoint .dxf file in .cad-checkpoints"
        cp_dxf = cp_files[0]
        cp_rel = cp_dxf.relative_to(sb.workspace_root)
        cp_sha = _sha256(cp_dxf)

        mem_dxf = sb.memory_dir / "regression_gold.dxf"
        mem_dxf.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(task_b_dxf, mem_dxf)
        mem_sha = _sha256(mem_dxf)

        upload_dxf = sb.uploads_root / "customer_upload.dxf"
        shutil.copy2(task_b_dxf, upload_dxf)
        upload_sha = _sha256(upload_dxf)

        before_livedraw_dirs = set(sb.tasks_root.glob("livedraw-*"))

        # 3. Attempt overwrites against tasks/<other_id>, .cad-checkpoints, .cad-memory, uploads, and workspace root
        forbidden_targets = [
            ("other_task", task_b_dxf),
            ("relative_other_task", Path("tasks") / task_b_id / "output" / task_b_dxf.name),
            ("checkpoint_store", cp_dxf),
            ("relative_checkpoint", cp_rel),
            ("memory_store", mem_dxf),
            ("relative_memory", Path(".cad-memory") / mem_dxf.name),
            ("uploads_dir", upload_dxf),
            ("workspace_root_file", sb.workspace_root / "rogue_root.dxf"),
        ]
        for label, bad_target in forbidden_targets:
            mcp_Attempt = call_mcp_tool(
                sb,
                "cad_live_draw",
                {
                    "task_id": task_a_id,
                    "mode": "watched_dxf",
                    "upto_stage": 0,
                    "pace_ms": 0,
                    "live_dxf_path": str(bad_target),
                },
                include_ui_views=False,
            )
            assert mcp_Attempt["isError"] is True, f"expected {label} ({bad_target}) to be blocked"
            assert mcp_Attempt["structuredContent"]["error_type"] == "MCPSandboxError"

            http_attempt = client.post(
                "/api/v1/live-draw",
                json={
                    "task_id": task_a_id,
                    "mode": "watched_dxf",
                    "upto_stage": 0,
                    "pace_ms": 0,
                    "live_dxf_path": str(bad_target),
                },
            )
            assert http_attempt.status_code == 403, f"expected HTTP 403 for {label}, got {http_attempt.status_code}"

        # 4. Attempt symlink directory escape AND symlink file escape inside live_sessions
        sb.live_sessions_root.mkdir(parents=True, exist_ok=True)
        sym_dir = sb.live_sessions_root / "sym_out"
        sym_file = sb.live_sessions_root / "sym_victim.dxf"
        symlink_supported = True
        try:
            sym_dir.symlink_to(outside_dir, target_is_directory=True)
            sym_file.symlink_to(outside_victim)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                symlink_supported = False
            else:
                raise

        if symlink_supported:
            for sym_target in (sym_dir / "escaped.dxf", sym_file):
                sym_resp = call_mcp_tool(
                    sb,
                    "cad_live_draw",
                    {
                        "task_id": task_a_id,
                        "mode": "watched_dxf",
                        "upto_stage": 0,
                        "pace_ms": 0,
                        "live_dxf_path": str(sym_target),
                    },
                    include_ui_views=False,
                )
                assert sym_resp["isError"] is True
                assert sym_resp["structuredContent"]["error_type"] == "MCPSandboxError"
                assert "symlink" in str(sym_resp["structuredContent"]).lower()

        # 5. Attempt hardlink attack inside live_sessions pointing to task B's deliverable DXF
        hardlink_target = sb.live_sessions_root / "hardlinked_b.dxf"
        os.link(task_b_dxf, hardlink_target)
        try:
            hl_resp = call_mcp_tool(
                sb,
                "cad_live_draw",
                {
                    "task_id": task_a_id,
                    "mode": "watched_dxf",
                    "upto_stage": 0,
                    "pace_ms": 0,
                    "live_dxf_path": str(hardlink_target),
                },
                include_ui_views=False,
            )
            assert hl_resp["isError"] is True
            assert hl_resp["structuredContent"]["error_type"] == "MCPSandboxError"
        finally:
            hardlink_target.unlink(missing_ok=True)

        # Verify ALL protected files and outside files are 100% byte-for-byte intact, and no orphan livedraw dirs remain!
        assert _sha256(task_b_dxf) == task_b_sha
        assert _sha256(cp_dxf) == cp_sha
        assert _sha256(mem_dxf) == mem_sha
        assert _sha256(upload_dxf) == upload_sha
        assert outside_victim.read_text(encoding="utf-8") == "OUTSIDE_DO_NOT_TOUCH"
        assert not (outside_dir / "escaped.dxf").exists()
        assert set(sb.tasks_root.glob("livedraw-*")) == before_livedraw_dirs

        # 6. Legitimate watched_dxf targets (default task out_dir & workspace_root / "live_sessions") succeed cleanly
        ok_default = call_mcp_tool(
            sb,
            "cad_live_draw",
            {"dxf_path": str(task_a_dxf), "mode": "watched_dxf", "upto_stage": 1, "pace_ms": 0},
            include_ui_views=False,
        )
        assert not ok_default["isError"]
        assert ok_default["structuredContent"]["status"] == "completed"
        assert Path(ok_default["structuredContent"]["live_dxf_path"]).is_file()

        ok_live_session = client.post(
            "/api/v1/live-draw",
            json={
                "task_id": task_a_id,
                "mode": "watched_dxf",
                "upto_stage": 1,
                "pace_ms": 0,
                "live_dxf_path": str(sb.live_sessions_root / "studio_watch.dxf"),
            },
        )
        assert ok_live_session.status_code == 200, ok_live_session.text
        assert (sb.live_sessions_root / "studio_watch.dxf").is_file()
    finally:
        app.state.job_manager.shutdown()


def test_p2_5_generate_stream_rapid_disconnects_release_slots_without_429(tmp_path: Path) -> None:
    app = create_mcp_http_app(tmp_path / "stream_ws", max_workers=2)

    async def _start_asgi_sse_stream(body_dict: dict) -> dict:
        raw_body = json.dumps(body_dict).encode("utf-8")
        recv_q: asyncio.Queue[dict] = asyncio.Queue()
        await recv_q.put({"type": "http.request", "body": raw_body, "more_body": False})
        status_holder: list[int] = []
        chunks: list[str] = []
        saw_stage = asyncio.Event()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/tasks/generate-stream",
            "raw_path": b"/api/v1/tasks/generate-stream",
            "query_string": b"",
            "headers": [
                (b"host", b"localhost"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw_body)).encode("ascii")),
            ],
            "client": ("127.0.0.1", 54321),
            "server": ("localhost", 80),
        }

        async def _receive() -> dict:
            return await recv_q.get()

        async def _send(message: dict) -> None:
            if message["type"] == "http.response.start":
                status_holder.append(int(message["status"]))
            elif message["type"] == "http.response.body":
                txt = message.get("body", b"").decode("utf-8", errors="replace")
                if txt:
                    chunks.append(txt)
                    if "event: stage" in txt:
                        saw_stage.set()

        task = asyncio.create_task(app(scope, _receive, _send))
        return {
            "task": task,
            "recv_q": recv_q,
            "status": status_holder,
            "chunks": chunks,
            "saw_stage": saw_stage,
        }

    async def _exercise_rapid_reconnects() -> None:
        # 1. Six rapid back-to-back mid-stream client disconnects during pace_ms=1500 replay/live streaming.
        # Without async disconnect wakeup + immediate slot release, each stream would sleep >10s and hit HTTP 429!
        for attempt in range(6):
            payload = (
                {"domain": "electrical_sld", "spec": SLD_SPEC, "pace_ms": 1500}
                if attempt % 2 == 0
                else {"domain": "pavement", "spec": PAVEMENT_SPEC, "pace_ms": 1500}
            )
            handle = await _start_asgi_sse_stream(payload)
            stage_wait_task = asyncio.create_task(handle["saw_stage"].wait())
            try:
                done_set, _ = await asyncio.wait(
                    {stage_wait_task, handle["task"]},
                    timeout=60.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                assert done_set, f"attempt {attempt + 1} timed out waiting for stage; chunks={handle['chunks']}"
                assert handle["saw_stage"].is_set(), (
                    f"attempt {attempt + 1} stream finished before emitting stage: "
                    f"status={handle['status']}, chunks={handle['chunks']}"
                )
            finally:
                if not stage_wait_task.done():
                    stage_wait_task.cancel()
            assert handle["status"] == [200], f"attempt {attempt + 1} expected 200, got {handle['status']}"

            # Simulate browser AbortController.abort() right in the middle of the 1500ms pace sleep!
            t0 = time.monotonic()
            await handle["recv_q"].put({"type": "http.disconnect"})
            await asyncio.wait_for(handle["task"], timeout=1.5)
            abort_elapsed = time.monotonic() - t0
            assert abort_elapsed < 1.5, f"stream took {abort_elapsed:.2f}s to abort after disconnect"

        # 2. Verify a complete uninterrupted stream immediately afterward returns 200 and reaches done(ok=True)
        full = await _start_asgi_sse_stream({"domain": "pavement", "spec": PAVEMENT_SPEC, "pace_ms": 0})
        await asyncio.wait_for(full["task"], timeout=45.0)
        assert full["status"] == [200]
        joined = "".join(full["chunks"])
        assert "event: result" in joined
        assert "event: done" in joined

    try:
        asyncio.run(_exercise_rapid_reconnects())
        # Verify both semaphore slots (max_workers=2) are cleanly available
        sem = app.state.generate_stream_slots
        assert sem.acquire(blocking=False) is True
        assert sem.acquire(blocking=False) is True
        sem.release()
        sem.release()
    finally:
        app.state.job_manager.shutdown()


def test_wave3c_studio_csp_zero_inline_handlers_and_js_syntax(tmp_path: Path) -> None:
    node = _node()
    studio_assets_dir = files("cad_skill_core.web_assets").joinpath("assets/studio")
    js_count = 0
    for entry in studio_assets_dir.iterdir():
        if entry.name.endswith(".js"):
            js_file = tmp_path / entry.name
            js_file.write_text(entry.read_text(encoding="utf-8"), encoding="utf-8")
            subprocess.run([node, "--check", str(js_file)], check=True)
            js_count += 1
    assert js_count >= 10

    app = create_mcp_http_app(tmp_path / "csp_ws")
    try:
        client = TestClient(app)
        resp = client.get("/studio")
        assert resp.status_code == 200
        html = resp.text
        # Zero inline event handler attributes anywhere in HTML or JS template strings
        assert not re.search(r"\bon(?:click|change|input|keydown|keyup|mousedown|mouseup|mousemove|submit|focus|blur)=", html, flags=re.IGNORECASE)
        assert not re.search(r"<[a-zA-Z][^>]*?\bon[a-z]+\s*=", html, flags=re.IGNORECASE)

        for required_id in (
            'id="btnMeasure2D"',
            'id="measureCard2D"',
            'id="btnIsolateLayer2D"',
            'id="btnUnisolateLayer2D"',
            'id="btnCommandPalette"',
            'id="cmdPaletteBackdrop2D"',
            'id="cmdPaletteInput2D"',
            'id="cmdPaletteList2D"',
        ):
            assert required_id in html, f"missing {required_id} in Studio HTML"

        csp = resp.headers.get("content-security-policy", "")
        script_match = re.search(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html)
        assert script_match is not None
        expected_hash = base64.b64encode(hashlib.sha256(script_match.group(1).encode("utf-8")).digest()).decode("ascii")
        assert f"'sha256-{expected_hash}'" in csp
    finally:
        app.state.job_manager.shutdown()


def test_wave3c_studio_osnap_ruler_layiso_and_command_palette_e2e(tmp_path: Path) -> None:
    html = render_studio_html()
    script = html[html.index("<script>") + len("<script>") : html.rindex("</script>")]

    res = _run_node(
        tmp_path,
        "wave3c_studio_e2e.cjs",
        f"""
const vm = require("vm");
const code = {json.dumps(script)};
const lineDashes = [];
const drawnTexts = [];

function makeEl(id, tag = "DIV") {{
  const listeners = new Map();
  const attrs = new Map();
  const el = {{
    id,
    tagName: String(tag || "DIV").toUpperCase(),
    value: "",
    textContent: "",
    _html: "",
    title: "",
    disabled: false,
    checked: true,
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{ this._html = String(v); this.children = []; }},
    width: 960,
    height: 640,
    clientWidth: 960,
    clientHeight: 640,
    style: {{ display: id.includes("Modal") || id.includes("Backdrop") || id.includes("Panel") || id.includes("Card") ? "none" : "block" }},
    dataset: {{}},
    children: [],
    classList: {{
      _s: new Set(),
      add(c) {{ this._s.add(c); }},
      remove(c) {{ this._s.delete(c); }},
      toggle(c, f) {{
        if (f === undefined) {{ this._s.has(c) ? this._s.delete(c) : this._s.add(c); }}
        else if (f) this._s.add(c);
        else this._s.delete(c);
      }},
      contains(c) {{ return this._s.has(c); }}
    }},
    setAttribute(k, v) {{ attrs.set(k, String(v)); }},
    getAttribute(k) {{ return attrs.has(k) ? attrs.get(k) : null; }},
    addEventListener(type, fn) {{
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    }},
    dispatch(type, ev = {{}}) {{
      const eventObj = {{
        type,
        target: el,
        currentTarget: el,
        preventDefault() {{ this.defaultPrevented = true; }},
        stopPropagation() {{ this.stopped = true; }},
        ...ev,
      }};
      for (const fn of (listeners.get(type) || [])) fn(eventObj);
      return eventObj;
    }},
    click() {{
      if (typeof this.onclick === "function") this.onclick({{ target: this, currentTarget: this, preventDefault(){{}}, stopPropagation(){{}} }});
      this.dispatch("click");
    }},
    focus() {{ sandbox.document.activeElement = el; }},
    setSelectionRange() {{}},
    getBoundingClientRect: () => ({{ left: 0, top: 0, width: 960, height: 640 }}),
    getContext: () => ({{
      _strokeStyle: "",
      set strokeStyle(v) {{ this._strokeStyle = v; }},
      get strokeStyle() {{ return this._strokeStyle; }},
      save() {{}}, restore() {{}}, scale() {{}}, fillRect() {{}}, strokeRect() {{}},
      beginPath() {{}}, moveTo() {{}}, lineTo() {{}}, arc() {{}}, closePath() {{}}, fill() {{}},
      stroke() {{}},
      setLineDash(d) {{ if (Array.isArray(d) && d.length) lineDashes.push(d.join(",")); }},
      fillText(t) {{ drawnTexts.push(String(t)); }},
      measureText: t => ({{ width: String(t || "").length * 8 }}),
      createLinearGradient: () => ({{ addColorStop() {{}} }}),
      translate() {{}}, rotate() {{}},
    }}),
    appendChild(ch) {{ this.children.push(ch); return ch; }},
    append(...chs) {{ this.children.push(...chs); }},
    replaceChildren(...chs) {{ this.children = [...chs]; }},
    _qMap: new Map(),
    querySelector(sel) {{
      if (!this._qMap.has(sel)) this._qMap.set(sel, makeEl(id + ":" + sel));
      return this._qMap.get(sel);
    }},
    querySelectorAll: () => [],
  }};
  if (id === "measureOverlay2D") {{
    const poly = makeEl("measurePoly", "POLYLINE");
    const c1 = makeEl("mc1", "CIRCLE");
    const c2 = makeEl("mc2", "CIRCLE");
    const c3 = makeEl("mc3", "CIRCLE");
    el.firstElementChild = poly;
    el.children = [poly, c1, c2, c3];
  }}
  return el;
}}

const els = new Map();
const getEl = id => {{
  if (!els.has(id)) {{
    const tag = id.includes("Input") ? "INPUT" : (id.startsWith("sel") ? "SELECT" : "DIV");
    const e = makeEl(id, tag);
    e.parentElement = makeEl(id + "_parent");
    els.set(id, e);
  }}
  return els.get(id);
}};

const winListeners = new Map();
const docListeners = new Map();
const fetched = [];
const storage = {{
  _m: new Map(),
  getItem(k) {{ return this._m.has(k) ? this._m.get(k) : null; }},
  setItem(k, v) {{ this._m.set(k, String(v)); }},
  removeItem(k) {{ this._m.delete(k); }}
}};

const bodyEl = makeEl("body", "BODY");
const sandbox = {{
  console,
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  setInterval: () => 1,
  clearInterval: () => {{}},
  URLSearchParams,
  ArrayBuffer,
  Uint8Array,
  DataView,
  TextDecoder,
  TextEncoder,
  localStorage: storage,
  sessionStorage: storage,
  navigator: {{ clipboard: {{ writeText: async () => {{}} }} }},
  window: {{
    location: {{ search: "", pathname: "/studio" }},
    devicePixelRatio: 1,
    addEventListener(type, fn) {{
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    }},
    dispatchKey(ev) {{
      const eventObj = {{
        key: "",
        code: "",
        ctrlKey: false,
        metaKey: false,
        altKey: false,
        shiftKey: false,
        target: bodyEl,
        preventDefault() {{ this.defaultPrevented = true; }},
        stopPropagation() {{ this.stopped = true; }},
        ...ev,
      }};
      for (const fn of (winListeners.get("keydown") || [])) fn(eventObj);
      return eventObj;
    }}
  }},
  fetch: async (url, opts) => {{
    const parsedBody = opts?.body ? JSON.parse(opts.body) : null;
    fetched.push({{ url, method: opts?.method || "GET", body: parsedBody }});
    if (url === "/api/v1/cad-scene") {{
      const lyt = parsedBody?.layout_name || "Model";
      return {{
        ok: true,
        status: 200,
        text: async () => JSON.stringify({{
          dxf_path: "/ws/flange.dxf",
          sha256: "sha_flange",
          units: 4,
          bounds_mm: [0, 0, 240, 120],
          active_layout: lyt,
          available_layouts: ["Model", "布局1"],
          layouts: [{{ name: "Model" }}, {{ name: "布局1", viewport_count: 1 }}],
          layers: [
            {{ name: "OUTLINE", count: 2, hex_light: "#111827", hex_dark: "#f8fafc" }},
            {{ name: "HOLES", count: 1, hex_light: "#0284c7", hex_dark: "#38bdf8" }},
            {{ name: "DIM", count: 1, hex_light: "#059669", hex_dark: "#34d399" }},
            {{ name: "HATCH", count: 1, hex_light: "#64748b", hex_dark: "#94a3b8" }}
          ],
          primitive_count: 4,
          primitives: [
            {{ k: "seg", h: "L1", l: "OUTLINE", d: [0, 0, 30, 40] }},
            {{ k: "poly", h: "P1", l: "DIM", pts: [[0, 60], [40, 60], [40, 90]], c: false }},
            {{ k: "circle", h: "C1", l: "HOLES", d: [120, 50, 25] }},
            {{ k: "seg", h: "H1", l: "HATCH", d: [10, 10, 20, 20] }}
          ],
          entities_meta: {{
            L1: {{ t: "LINE", l: "OUTLINE", desc: "LINE" }},
            P1: {{ t: "LWPOLYLINE", l: "DIM", desc: "LWPOLYLINE" }},
            C1: {{ t: "CIRCLE", l: "HOLES", desc: "CIRCLE Ø50" }},
            H1: {{ t: "HATCH", l: "HATCH", desc: "HATCH" }}
          }}
        }})
      }};
    }}
    return {{ ok: true, status: 200, text: async () => JSON.stringify({{ ready: true, jobs: [], standards: [] }}) }};
  }},
  document: {{
    body: bodyEl,
    activeElement: bodyEl,
    getElementById: id => getEl(id),
    createElement: tag => makeEl("dyn_" + tag, tag),
    addEventListener(type, fn) {{
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    }},
    querySelectorAll: () => [],
  }},
}};

vm.createContext(sandbox);
vm.runInContext(code, sandbox);

(async () => {{
  const out = await vm.runInContext(`(async () => {{
    // Initialize scene & active version binding
    revState.dxfPath = "/ws/flange.dxf";
    await switchLayout2D("Model");
    camScale = 2.0;
    camPanX = 40.0;
    camPanY = 300.0;
    const toScreen = (wx, wy) => [camPanX + wx * camScale, camPanY - wy * camScale];

    // ---- 1. OSNAP + Quick-Measure (#btnMeasure2D, M, Esc) ----
    window.dispatchKey({{ key: "m" }});
    const measureOnViaM = measure2D.mode === "distance" && document.getElementById("btnMeasure2D").getAttribute("aria-pressed") === "true";

    // Check OSNAP snaps: endpoint (□ 端点), midpoint (△ 中点), circle center via 45-deg rim (○ 圆心), quadrant (◇ 象限点)
    const cam = measureCamera2D();
    const snapEnd = measure2D.nearest(...toScreen(0.5, 0.5), cam);
    const snapMid = measure2D.nearest(...toScreen(15.5, 20.0), cam);
    const rim45x = 120 + 25 * Math.SQRT1_2;
    const rim45y = 50 + 25 * Math.SQRT1_2;
    const snapCircleRimCenter = measure2D.nearest(...toScreen(rim45x, rim45y), cam);
    const snapQuad = measure2D.nearest(...toScreen(145 - 0.5, 50), cam);

    // Click single circle rim -> immediate R / Ø readout on floating #measureCard2D
    const cv = document.getElementById("canvas2d");
    const [rimSx, rimSy] = toScreen(rim45x, rim45y);
    cv.dispatch("mousedown", {{ button: 0, clientX: rimSx, clientY: rimSy }});
    const singleCircleCardHtml = document.getElementById("measureCard2D").innerHTML;

    // Reset and pick 2 points: (0, 0) -> (30, 40) => L = 50.00 mm | ΔX = 30.00 mm | ΔY = 40.00 mm | ∠ = 53.1°
    setMeasureMode2D("distance");
    const [p1Sx, p1Sy] = toScreen(0, 0);
    const [p2Sx, p2Sy] = toScreen(30, 40);
    cv.dispatch("mousedown", {{ button: 0, clientX: p1Sx, clientY: p1Sy }});
    cv.dispatch("mousemove", {{ clientX: p2Sx, clientY: p2Sy }});
    cv.dispatch("mousedown", {{ button: 0, clientX: p2Sx, clientY: p2Sy }});
    draw2DScene();
    const twoPointCardHtml = document.getElementById("measureCard2D").innerHTML;
    const measureCardVisible = document.getElementById("measureCard2D").style.display === "block";

    // Esc exits measurement mode and hides floating card
    window.dispatchKey({{ key: "Escape" }});
    const measureExitedOnEsc = measure2D.mode === null && document.getElementById("measureCard2D").style.display === "none";

    // ---- 2. Layer Isolation (LAYISO / LAYUNISO) Round-Trip ----
    hiddenLayers.clear();
    hiddenLayers.add("HATCH"); // Pre-existing hidden layer before LAYISO
    highlightedHandleSet = new Set(["C1"]); // Select circle C1 on layer HOLES
    document.getElementById("btnIsolateLayer2D").click();
    const hiddenDuringIso = Array.from(hiddenLayers).sort();
    const selectableDuringIso = getMarqueeEntityBounds2D().map(e => e.h);
    const unisoEnabledDuringIso = !document.getElementById("btnUnisolateLayer2D").disabled;

    document.getElementById("btnUnisolateLayer2D").click();
    const hiddenAfterUniso = Array.from(hiddenLayers).sort();
    const unisoDisabledAfterRestore = document.getElementById("btnUnisolateLayer2D").disabled;

    // ---- 3. Global Command Palette (Ctrl+K / ⌘K) & ? Shortcuts Card ----
    window.dispatchKey({{ key: "k", ctrlKey: true }});
    const paletteOpenedCtrlK = cmdPaletteOpen2D && document.getElementById("cmdPaletteBackdrop2D").style.display === "flex";
    const palInp = document.getElementById("cmdPaletteInput2D");

    // Fuzzy search "打印预检" + Enter -> toggles plotPreviewMode2D
    palInp.value = "打印预检";
    palInp.dispatch("input");
    palInp.dispatch("keydown", {{ key: "Enter" }});
    const plotToggledViaPalette = plotPreviewMode2D === true && !cmdPaletteOpen2D;

    // Open via ⌘K, subsequence fuzzy search "lyiso" -> executes LAYISO!
    window.dispatchKey({{ key: "k", metaKey: true }});
    palInp.value = "lyiso";
    palInp.dispatch("input");
    const topFuzzyId = cmdPaletteFiltered2D[0]?.id || "";
    palInp.dispatch("keydown", {{ key: "Enter" }});
    const isoTriggeredViaFuzzyPalette = hiddenLayers.has("OUTLINE") && !hiddenLayers.has("HOLES");
    unisolateLayers2D();

    // Open via header button #btnCommandPalette -> search "布局1" -> switch layout
    document.getElementById("btnCommandPalette").click();
    palInp.value = "布局1";
    palInp.dispatch("input");
    palInp.dispatch("keydown", {{ key: "Enter" }});
    await new Promise(r => r()); // microtask tick for async switchLayout2D

    // Switch tab via Command Palette ("局部精改")
    openCommandPalette2D("局部精改");
    palInp.dispatch("keydown", {{ key: "Enter" }});
    const switchedTabViaPalette = activeTab;

    // '?' outside input opens shortcuts card; '?' inside input does NOT toggle it
    const textInputEl = document.getElementById("apiKeyInput");
    window.dispatchKey({{ key: "?", shiftKey: true, target: textInputEl }});
    const stayedClosedOnInput = document.getElementById("shortcutsModal2D").style.display !== "block";
    window.dispatchKey({{ key: "?", shiftKey: true, target: document.body }});
    const shortcutsOpenedOutsideInput = document.getElementById("shortcutsModal2D").style.display === "block";
    const shortcutsHtml = document.getElementById("shortcutsModal2D").innerHTML;

    return {{
      measureOnViaM,
      snapEnd: [StudioMeasurement.osnapBadge(snapEnd.kind), snapEnd.x, snapEnd.y],
      snapMid: [StudioMeasurement.osnapBadge(snapMid.kind), snapMid.x, snapMid.y],
      snapCircleRimCenter: [StudioMeasurement.osnapBadge(snapCircleRimCenter.kind), snapCircleRimCenter.x, snapCircleRimCenter.y],
      snapQuad: [StudioMeasurement.osnapBadge(snapQuad.kind), snapQuad.x, snapQuad.y],
      singleCircleCardHtml,
      twoPointCardHtml,
      measureCardVisible,
      measureExitedOnEsc,
      hiddenDuringIso,
      selectableDuringIso,
      unisoEnabledDuringIso,
      hiddenAfterUniso,
      unisoDisabledAfterRestore,
      paletteOpenedCtrlK,
      plotToggledViaPalette,
      topFuzzyId,
      isoTriggeredViaFuzzyPalette,
      switchedTabViaPalette,
      stayedClosedOnInput,
      shortcutsOpenedOutsideInput,
      shortcutsHtml,
    }};
  }})()`, sandbox);

  console.log(JSON.stringify({{
    ...out,
    lineDashes,
    drawnTexts,
    layoutCalls: fetched.filter(f => f.url === "/api/v1/cad-scene").map(f => f.body?.layout_name),
  }}));
}})();
""",
    )

    # 1. OSNAP & Quick-Measure assertions
    assert res["measureOnViaM"] is True
    assert res["snapEnd"] == ["□ 端点", 0, 0]
    assert res["snapMid"] == ["△ 中点", 15, 20]
    assert res["snapCircleRimCenter"] == ["○ 圆心", 120, 50]
    assert res["snapQuad"] == ["◇ 象限点", 145, 50]
    assert "R = 25.00 mm | Ø = 50.00 mm" in res["singleCircleCardHtml"]
    assert "L = 50.00 mm | ΔX = 30.00 mm | ΔY = 40.00 mm | ∠ = 53.1°" in res["twoPointCardHtml"]
    assert res["measureCardVisible"] is True
    assert "7,4" in res["lineDashes"]
    assert any(b in res["drawnTexts"] for b in ("□ 端点", "○ 圆心"))
    assert res["measureExitedOnEsc"] is True

    # 2. LAYISO / LAYUNISO assertions
    assert res["hiddenDuringIso"] == ["DIM", "HATCH", "OUTLINE"]
    assert res["selectableDuringIso"] == ["C1"]
    assert res["unisoEnabledDuringIso"] is True
    assert res["hiddenAfterUniso"] == ["HATCH"]
    assert res["unisoDisabledAfterRestore"] is True

    # 3. Command Palette & '?' Shortcuts Card assertions
    assert res["paletteOpenedCtrlK"] is True
    assert res["plotToggledViaPalette"] is True
    assert res["topFuzzyId"] == "isolate-layer"
    assert res["isoTriggeredViaFuzzyPalette"] is True
    assert "布局1" in res["layoutCalls"]
    assert res["switchedTabViaPalette"] == "revise"
    assert res["stayedClosedOnInput"] is True
    assert res["shortcutsOpenedOutsideInput"] is True
    assert "Ctrl/⌘ + K" in res["shortcutsHtml"]
    assert "OSNAP" in res["shortcutsHtml"]
