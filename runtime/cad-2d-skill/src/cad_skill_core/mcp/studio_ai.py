"""Stateless Studio planning. No drawing access, model tool calls or revision execution."""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
from urllib.parse import urlsplit

from cad_skill_core.revision.ir_engine import StructuredRevisionIR


class StudioAIError(ValueError):
    """Only sanitized messages from this exception may be returned to the user."""


_BASE = {
    "openai": ("https://api.openai.com/v1", "/chat/completions"),
    "responses": ("https://api.openai.com/v1", "/responses"),
    "anthropic": ("https://api.anthropic.com/v1", "/messages"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta", "/models/{model}:generateContent"),
    "ollama": ("http://127.0.0.1:11434/api", "/chat"),
}
_MAX_RESPONSE = 256 * 1024
_INVALID = "改图计划无效。请核对操作、尺寸和所选句柄。"
_OPS = {
    "resize_hole": ({"new_diameter"}, {"match_old_diameter"}),
    "resize_linear": ({"new_length"}, {"axis"}),
    "move_entities": ({"dx", "dy"}, set()),
    "update_text": ({"new_text"}, {"old_text"}),
    "fillet_corner": ({"radius"}, set()),
    "chamfer_corner": ({"distance1"}, {"distance2"}),
}
_RULES = """You propose a CAD revision for local review. Output one JSON object only.
Use {"schema_version":"cad-revision-ir/v2","operations":[...],"rationale_zh":"brief summary"}.
Each operation requires op and handles (nonempty array of selected hexadecimal strings).
Allowed op names and additional fields (? means optional):
resize_hole: new_diameter, match_old_diameter?
resize_linear: new_length, axis? (horizontal, vertical or auto)
move_entities: dx, dy
update_text: new_text, old_text? (plain text only, never overwrite a dimension)
fillet_corner: radius (exactly two lines)
chamfer_corner: distance1, distance2? (exactly two lines)
Use JSON numbers in drawing units. Never infer missing dimensions, convert unknown units, delete,
edit outside the selection, change checks, emit code or claim success. No other fields.
If ambiguous or unsupported, return {"operations":[]}. The following JSON is user input.
"""


def _handles(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 64 or any(
        not isinstance(h, str) or not re.fullmatch(r"[0-9A-Fa-f]{1,16}", h) or not int(h, 16)
        for h in items
    ):
        raise StudioAIError("请先选中 1 至 64 个有效图元。")
    upper = [h.upper() for h in items]
    if len(set(upper)) != len(upper):
        raise StudioAIError("图元句柄重复，请重新选择。")
    return upper


def clean_context(context: dict) -> dict:
    if not isinstance(context, dict) or context.keys() - {"handles", "baseline_sha256", "unit"}:
        raise StudioAIError("只允许提供选区句柄、图纸基线和单位。")
    result = {"handles": _handles(context.get("handles"))}
    if "baseline_sha256" in context:
        sha = context["baseline_sha256"]
        if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", sha):
            raise StudioAIError("请重新获取图纸基线。")
        result["baseline_sha256"] = sha.lower()
    if "unit" in context:
        if context["unit"] not in ("mm", "cm", "m", "in", "ft", "unitless"):
            raise StudioAIError("请核对图纸单位。")
        result["unit"] = context["unit"]
    return result


def prompt(instruction: str, context: dict) -> str:
    if (not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 4000
            or re.search(r"[\ud800-\udfff]", instruction)):
        raise StudioAIError("请输入 1 至 4000 个字符的改图要求。")
    scope = clean_context(context)
    scope.pop("baseline_sha256", None)
    return _RULES + json.dumps({"instruction": instruction, **scope}, ensure_ascii=False)


def _validate_step(step, allowed):
    if not isinstance(step, dict) or not isinstance(step.get("op"), str) or step["op"] not in _OPS:
        raise StudioAIError(_INVALID)
    op = step["op"]
    required, optional = _OPS[op]
    fields = step.keys() - {"op", "handles"}
    if not required <= fields <= required | optional:
        raise StudioAIError(_INVALID)
    handles = _handles(step.get("handles"))
    if not set(handles) <= allowed:
        raise StudioAIError("计划包含未选中的图元，已拦截。")
    if op in ("fillet_corner", "chamfer_corner") and len(handles) != 2:
        raise StudioAIError(_INVALID)
    for name in fields:
        value = step[name]
        if name in ("new_text", "old_text"):
            if (not isinstance(value, str) or not value.strip() or len(value) > 256
                    or not value.isprintable() or any(c in value for c in ("\\", "%<", ">%", "<>", "{", "}"))):
                raise StudioAIError(_INVALID)
        elif name == "axis":
            if value not in ("auto", "vertical", "horizontal"):
                raise StudioAIError(_INVALID)
        elif type(value) not in (float, int) or not -1e7 <= value <= 1e7 or not math.isfinite(value):
            raise StudioAIError(_INVALID)
    if op == "move_entities" and not (step["dx"] or step["dy"]):
        raise StudioAIError(_INVALID)
    return {**step, "handles": handles}


def validate_plan(raw_plan: dict, context: dict) -> dict:
    """The selection and baseline come from Studio; neither is delegated to a model."""
    scope = clean_context(context)
    if (not isinstance(raw_plan, dict)
            or raw_plan.keys() - {"operations", "rationale_zh", "schema_version", "baseline_sha256"}
            or raw_plan.get("schema_version", "cad-revision-ir/v2") != "cad-revision-ir/v2"
            or not isinstance(raw_plan.get("operations"), list) or not 1 <= len(raw_plan["operations"]) <= 16
            or not isinstance(raw_plan.get("rationale_zh", ""), str) or len(raw_plan.get("rationale_zh", "")) > 512
            or re.search(r"[\ud800-\udfff]", raw_plan.get("rationale_zh", ""))):
        raise StudioAIError(_INVALID)
    if "baseline_sha256" in raw_plan and raw_plan["baseline_sha256"] != scope.get("baseline_sha256"):
        raise StudioAIError("改图计划与当前图纸基线不一致。")
    result = {"schema_version": "cad-revision-ir/v2", **raw_plan}
    if "baseline_sha256" in scope:
        result["baseline_sha256"] = scope["baseline_sha256"]
    result["operations"] = [_validate_step(s, set(scope["handles"])) for s in raw_plan["operations"]]
    try:
        StructuredRevisionIR.model_validate(result)
    except ValueError:
        raise StudioAIError(_INVALID) from None
    return result


def _endpoint(provider, base, model):
    default, suffix = _BASE[provider]
    base = base or default
    if len(base) > 512 or not re.fullmatch(r"https?://[a-zA-Z0-9.:\[\]_-]+(?:/[\w./:-]*)?", base, re.ASCII):
        raise StudioAIError("服务地址须为 HTTPS 或本机 HTTP，不能包含凭据、参数或片段。")
    url = urlsplit(base)
    host = url.hostname
    local = host in ("127.0.0.1", "localhost", "::1")
    authority = f"[{host}]" if host and ":" in host else host
    if (not host or url.port == 0 or url.netloc.lower() not in (authority, f"{authority}:{url.port}")
            or (not local and url.scheme != "https")
            or {"..", "."}.intersection(url.path.split("/"))):
        raise StudioAIError("远程模型必须使用 HTTPS。请核对服务地址。")
    path = url.path.rstrip("/")
    suffix = suffix.format(model=model)
    if not path:
        path = urlsplit(default).path
    if not path.endswith(suffix):
        path += suffix
    return url, path, local


def _connect(host, port, local):
    # Validate the entire DNS answer before connecting. Pin the chosen numeric
    # address for this request but retain the original host for SNI and TLS.
    target = "127.0.0.1" if host == "localhost" else host
    addresses = socket.getaddrinfo(target, port, type=socket.SOCK_STREAM)
    for *_, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if local:
            good = ip.is_loopback
        else:
            good = (ip.is_global and not ip.is_multicast and not ip.is_reserved
                    and not getattr(ip, "ipv4_mapped", None) and not getattr(ip, "sixtofour", None))
        if not good:
            raise StudioAIError("不允许连接内网或保留地址。请使用公网 HTTPS 或本机回环地址。")
    for family, kind, proto, _, addr in addresses[:3]:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(5)
            sock.connect(addr)
            sock.settimeout(45)
            return sock
        except OSError:
            sock.close()
    raise StudioAIError("无法连接模型服务，请核对地址和端口。")


def _post(url, path, local, headers, payload):
    # No environment proxies, redirects, cookies, automatic retries or credentials in URLs.
    tls = url.scheme == "https"
    port = url.port or (443 if tls else 80)
    connection = http.client.HTTPSConnection if tls else http.client.HTTPConnection
    conn = connection(url.hostname, port, timeout=45)
    try:
        conn.sock = _connect(url.hostname, port, local)
        if tls:
            conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=url.hostname)
        conn.request("POST", path, body=json.dumps(payload).encode(), headers={
            "Content-Type": "application/json", "Accept": "application/json", **headers,
        })
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise StudioAIError(f"模型服务返回 HTTP {response.status}。请核对接口、模型和密钥。")
            data = response.read(_MAX_RESPONSE + 1)
            if len(data) > _MAX_RESPONSE:
                raise StudioAIError("模型回复过长，请缩小选区。")
            return json.loads(data, object_pairs_hook=_unique)
    finally:
        conn.close()


def _body(provider, key, model, text):
    user = {"role": "user", "content": text}
    if provider == "gemini":
        return ({"x-goog-api-key": key} if key else {}), {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
    if provider == "anthropic":
        headers = {"anthropic-version": "2023-06-01"}
        if key:
            headers["x-api-key"] = key
        return headers, {"model": model, "max_tokens": 2048, "messages": [user]}
    headers = {"Authorization": "Bearer " + key} if key else {}
    if provider == "responses":
        return headers, {"model": model, "input": text, "store": False}
    body = {"model": model, "messages": [user], "stream": False}
    if provider == "ollama":
        body["format"] = "json"
    return headers, body


def _text(provider, response):
    if not isinstance(response, dict) or response.get("error"):
        raise StudioAIError("模型服务未能生成方案。请核对协议和模型标识。")
    if provider == "responses":
        if response.get("status", "completed") != "completed":
            raise StudioAIError(_INVALID)
        return "".join(p["text"] for item in response["output"] if item["type"] == "message"
                       for p in item["content"] if p["type"] == "output_text")
    if provider == "anthropic":
        if response.get("stop_reason", "end_turn") not in ("end_turn", "stop_sequence"):
            raise StudioAIError(_INVALID)
        return "".join(p["text"] for p in response["content"] if p["type"] == "text")
    if provider == "gemini":
        if response["candidates"][0].get("finishReason", "STOP") != "STOP":
            raise StudioAIError(_INVALID)
        return "".join(p["text"] for p in response["candidates"][0]["content"]["parts"] if not p.get("thought"))
    if provider == "ollama":
        if not response.get("done", True) or response.get("done_reason", "stop") != "stop":
            raise StudioAIError(_INVALID)
        return response["message"]["content"]
    if response["choices"][0].get("finish_reason", "stop") != "stop":
        raise StudioAIError(_INVALID)
    return response["choices"][0]["message"]["content"]


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise StudioAIError(_INVALID)
    return dict(pairs)


def plan(request: dict) -> dict:
    """One user-requested planning call. Never echo provider errors, keys or raw model output."""
    try:
        if not isinstance(request, dict) or request.keys() - {
            "provider", "base_url", "model", "api_key", "instruction", "context"
        }:
            raise StudioAIError("请只提交模型设置、改图要求和选区摘要。")
        provider, base, model, key = (request.get(k, "") for k in ("provider", "base_url", "model", "api_key"))
        if not all(isinstance(v, str) for v in (provider, base, model, key)) or provider not in _BASE:
            raise StudioAIError("请选择支持的模型接口协议。")
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._:/-]{0,199}", model) or ".." in model or "//" in model:
            raise StudioAIError("请核对模型标识。")
        if provider == "gemini" and not re.fullmatch(r"[\w.-]+", model, re.ASCII):
            raise StudioAIError("请填写 Gemini 模型名，无需 models/ 前缀。")
        if not re.fullmatch(r"[!-~]{0,4096}", key):
            raise StudioAIError("密钥格式有误。")
        context = clean_context(request.get("context"))
        text = prompt(request.get("instruction"), context)
        url, path, local = _endpoint(provider, base, model)
        headers, payload = _body(provider, key, model, text)
        raw = _text(provider, _post(url, path, local, headers, payload)).strip()
        if raw.startswith("```") and raw.endswith("```"):
            raw = raw[3:-3].strip().removeprefix("json").strip()
        result = validate_plan(json.loads(raw, object_pairs_hook=_unique), context)
        if key and any(key in s for s in [
            result.get("rationale_zh", ""), *(s.get("new_text", "") for s in result["operations"]),
            *(s.get("old_text", "") for s in result["operations"]),
        ]):
            raise StudioAIError(_INVALID)
        return {"provider": provider, "model": model, "plan": result}
    except StudioAIError:
        raise
    except (OSError, http.client.HTTPException):
        raise StudioAIError("模型服务连接失败或超时，请检查网络和证书。") from None
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, OverflowError):
        raise StudioAIError("无法读取接口地址或模型回复。请核对协议和模型标识。") from None
