"""Offline feature tree editor. The optional desktop action is confined to our local Windows launcher."""
from __future__ import annotations

from functools import lru_cache
import json
import threading

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from ..modeling3d.sw_delivery import FORMATS, as_project, export_exchange, export_native, installed_bridge, save_json
from ..modeling3d.sw_features import (
    MAX_BYTES, SCHEMA, LegacyPairConflict, ModelError, examples, read_json, rebuild, require,
)
from ..path_guard import MCPSandboxError
from ..web_assets import PACKAGE_WEB_ASSETS_ROOT
from .sandbox import MCPWorkspaceSandbox
from .studio_ui import build_studio_csp_header


@lru_cache(maxsize=1)
def editor_html() -> str:
    path = PACKAGE_WEB_ASSETS_ROOT / "assets" / "solidworks"
    page = (path / "sw.html").read_text("utf-8")
    for extension in ("css", "js"):
        token = "/*__" + extension.upper() + "__*/"
        if page.count(token) != 1:
            raise RuntimeError("Invalid editor template")
        page = page.replace(token, (path / ("sw." + extension)).read_text("utf-8"))
    return page


def _error(message, status=422, feature=None):
    return JSONResponse({"detail": message, "feature_id": feature}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def _loopback(request: Request) -> bool:
    port = getattr(request.app.state, "solidworks_local_port", None)
    if not (type(port) is int and request.client and request.client.host == "127.0.0.1"):
        return False
    host = f"127.0.0.1:{port}"
    if request.headers.getlist("host") != [host] or request.url.scheme != "http":
        return False
    if request.method != "GET" and request.headers.getlist("origin") != ["http://" + host]:
        return False
    return True


async def _body(request: Request) -> dict:
    data = bytearray()
    async for chunk in request.stream():
        require(len(data) + len(chunk) <= MAX_BYTES, "请求内容不得超过 256 KiB。")
        data.extend(chunk)
    return read_json(bytes(data))


def register_solidworks(app: FastAPI, sandbox: MCPWorkspaceSandbox, headers: dict) -> None:
    slots = threading.BoundedSemaphore(2)
    desktop_slot = threading.Lock()

    @app.get("/solidworks", response_class=HTMLResponse)
    def editor():
        html = editor_html()
        return HTMLResponse(html, headers={**headers, "Content-Security-Policy": build_studio_csp_header(html)})

    @app.get("/api/v1/solidworks/examples")
    def sample_parts(request: Request):
        try:
            sandbox.enforce_http_policy("cad_generate_3d")
        except MCPSandboxError:
            return _error("此工作台没有三维建模权限。", 403)
        return {"examples": list(examples().values()),
                "native_enabled": _loopback(request) and installed_bridge() is not None}

    def execute(mode: str, data: dict, local: bool, conflict: str):
        if mode == "import":
            # The browser posts the original bytes. Parsing them with JSON.parse
            # first would silently discard duplicate dimensions and escaped keys.
            project = as_project(data, conflict=conflict)
            part = rebuild(project)
            return JSONResponse({"model": part.model, "converted": data.get("schema") != SCHEMA,
                                 "upgraded": data.get("schema") == SCHEMA and part.model != data})
        fmt = data.get("format")
        model = data.get("model")
        fields = {"preview": {"model", "upto"}, "convert": {"model"}, "export": {"model", "format"}}
        require(set(data) <= fields[mode] and isinstance(model, dict), "请提交完整的工作树。")
        if mode == "export":
            require(fmt in (*FORMATS, "sldprt"), "不支持此零件格式。")
            if fmt == "sldprt" and not (local and installed_bridge() is not None):
                return _error("仅本机 Windows 整合包中的工作台可连接 SOLIDWORKS。", 403)
        if mode == "convert":
            model = as_project(model)
        part = rebuild(model, upto=data.get("upto"))
        if mode == "preview":
            return JSONResponse(part.preview())
        if mode == "convert":
            return JSONResponse({"model": model})
        task_id, task_dir = sandbox.allocate_task_dir("sw")
        folder = task_dir / "output"
        folder.mkdir(exist_ok=False)
        save_json(folder / "part.swmodel.json", part.model)
        response_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if fmt == "sldprt":
            result, file = export_native(part, folder, confirm=True)
            if not file:
                return _error(result["message"], {"cancelled": 409, "unavailable": 503}.get(result["status"], 422))
            response_headers["X-CAD-Readback"] = json.dumps(
                dict(task=task_id, filename=file.name, features=result["features"],
                     dimensions=result["driving_dimensions"], centers=result["fixed_centers"],
                     paired_centers=result["paired_centers"],
                     warnings=len(result["warnings"])), ensure_ascii=True, separators=(",", ":"))
        else:
            file = export_exchange(part, folder, fmt)
        return FileResponse(file, filename=file.name, media_type="application/octet-stream",
                            headers=response_headers)

    @app.post("/api/v1/solidworks/{mode}")
    async def operate(request: Request, mode: str):
        if mode not in ("preview", "convert", "export", "import"):
            return _error("未知工作树操作。", 404)
        if request.headers.getlist("x-cad-skill") != ["solidworks"]:
            return _error("请在工作树页面发起操作。", 403)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return _error("请提交 JSON 文件。", 415)
        try:
            sandbox.enforce_http_policy("cad_generate_3d", mutating=mode == "export")
            data = await _body(request)
            gate = desktop_slot if mode == "export" and data.get("format") == "sldprt" else slots
            if not gate.acquire(blocking=False):
                return _error("正在重建其他零件，请稍后重试。", 429)
            try:
                return await run_in_threadpool(execute, mode, data, _loopback(request),
                                               request.query_params.get("sw1", "reject"))
            finally:
                gate.release()
        except MCPSandboxError:
            return _error("当前工作台权限不允许这项操作。", 403)
        except LegacyPairConflict as exc:
            return JSONResponse({"detail": str(exc), "feature_id": exc.feature_id, "sw1_conflict": True},
                                status_code=409, headers={"Cache-Control": "no-store"})
        except ModelError as exc:
            return _error(str(exc), feature=exc.feature_id)
        except (ValueError, TypeError, RecursionError, OverflowError):
            return _error("工作树参数或文件格式错误。")
        except OSError:
            return _error("无法写出文件，请检查工作目录与可用空间。", 500)
