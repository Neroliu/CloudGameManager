"""Transport-agnostic HTTP proxy for game APIs (JSON/binary/SSE) and native WebUI rewriting."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlencode

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.process_manager import ProcessManager, ProcessManagerError
from cloudgame_manager.storage import InstanceStore, SettingsStore

logger = logging.getLogger("cloudgame_manager.proxy")

_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "authorization",
    "x-access-token",
    "accept-encoding",
}


def _envelope(success: bool, message: str, data: Any = None, *, code: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"success": bool(success), "message": message, "data": data}
    if code:
        out["code"] = code
    return out


def _filtered_query(request: Request, drop_keys: set[str] = frozenset({"token", "auto_wake"})) -> str:
    pairs = [(k, v) for k, v in request.query_params.multi_items() if k not in drop_keys]
    return urlencode(pairs)


def _build_ui_rewrite_shim(game_id: str, manager_token: str) -> str:
    """Inject a tiny client-side shim so child WebUIs calling /api/... route through /api/games/{game_id}/api/..."""
    gid_json = json.dumps(game_id)
    tok_json = json.dumps(manager_token)
    return f"""<script data-cgm-shim="1">
(function() {{
  const GAME_ID = {gid_json};
  const PREFIX = '/api/games/' + encodeURIComponent(GAME_ID);
  const injectedToken = {tok_json};
  if (injectedToken) {{
    try {{ sessionStorage.setItem('cgm_proxy_token', injectedToken); }} catch (_) {{}}
  }}
  function getToken() {{
    try {{
      return injectedToken || sessionStorage.getItem('cgm_proxy_token') || localStorage.getItem('cgm_token') || '';
    }} catch (_) {{
      return injectedToken || '';
    }}
  }}
  function rewriteUrl(url, appendToken) {{
    if (typeof url !== 'string') return url;
    let out = url;
    if (out.startsWith('/api/')) {{
      out = PREFIX + out;
    }} else if (out.startsWith('/openapi.json')) {{
      out = PREFIX + out;
    }}
    if (appendToken) {{
      const tok = getToken();
      if (tok && out.startsWith(PREFIX) && !out.includes('token=')) {{
        out += (out.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(tok);
      }}
    }}
    return out;
  }}
  const origFetch = window.fetch.bind(window);
  window.fetch = function(input, init) {{
    const tok = getToken();
    const nextInit = Object.assign({{}}, init || {{}});
    if (typeof input === 'string') {{
      const rewritten = rewriteUrl(input, false);
      if (rewritten.startsWith(PREFIX) && tok) {{
        const headers = new Headers(nextInit.headers || {{}});
        headers.set('Authorization', 'Bearer ' + tok);
        nextInit.headers = headers;
      }}
      return origFetch(rewritten, nextInit);
    }}
    return origFetch(input, nextInit);
  }};
  const OrigEventSource = window.EventSource;
  if (OrigEventSource) {{
    window.EventSource = function(url, config) {{
      return new OrigEventSource(rewriteUrl(String(url), true), config);
    }};
    window.EventSource.prototype = OrigEventSource.prototype;
  }}
  const imgDesc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
  if (imgDesc && imgDesc.set) {{
    Object.defineProperty(HTMLImageElement.prototype, 'src', {{
      get: imgDesc.get,
      set: function(val) {{ return imgDesc.set.call(this, rewriteUrl(String(val), true)); }},
      configurable: true,
    }});
  }}
  const origSetAttr = Element.prototype.setAttribute;
  Element.prototype.setAttribute = function(name, value) {{
    if (name && name.toLowerCase() === 'src' && typeof value === 'string' && value.startsWith('/api/')) {{
      return origSetAttr.call(this, name, rewriteUrl(value, true));
    }}
    return origSetAttr.call(this, name, value);
  }};
}})();
</script>"""


def inject_ui_shim(html: str, game_id: str, manager_token: str) -> str:
    shim = _build_ui_rewrite_shim(game_id, manager_token)
    lower = html.lower()
    head_idx = lower.find("<head>")
    if head_idx != -1:
        pos = head_idx + len("<head>")
        return html[:pos] + "\n" + shim + html[pos:]
    return shim + "\n" + html


class GameProxy:
    """Forwards HTTP / binary / SSE requests and native WebUIs to managed child game backends."""

    def __init__(
        self,
        catalog: GameCatalog,
        settings_store: SettingsStore,
        instance_store: InstanceStore,
        process_manager: ProcessManager,
    ):
        self.catalog = catalog
        self.settings_store = settings_store
        self.instance_store = instance_store
        self.process_manager = process_manager

    async def _resolve_ready_upstream(
        self,
        request: Request,
        game_id: str,
    ) -> tuple[Any, Any, str, str | None] | JSONResponse:
        adapter = self.catalog.get(game_id)
        if adapter is None:
            return JSONResponse(
                _envelope(False, f"不支持的游戏项目: {game_id}", code="GAME_NOT_SUPPORTED"),
                status_code=404,
            )
        instance = self.instance_store.get(game_id)
        if instance is None or not instance.installed:
            return JSONResponse(
                _envelope(False, f"游戏 {game_id} 尚未安装", code="GAME_NOT_INSTALLED"),
                status_code=404,
            )

        if not self.process_manager.is_running(game_id):
            settings = self.settings_store.get()
            wants_wake = settings.auto_wake_on_proxy or request.query_params.get("auto_wake", "").lower() in (
                "1",
                "true",
                "yes",
            )
            if wants_wake and instance.auto_wake:
                try:
                    await self.process_manager.ensure_running(game_id, allow_wake=True)
                except ProcessManagerError as err:
                    return JSONResponse(
                        _envelope(False, str(err), code="GAME_START_FAILED"),
                        status_code=503,
                    )
            else:
                return JSONResponse(
                    _envelope(
                        False,
                        f"游戏 {game_id} 当前未运行，请先启动进程或在设置中启用 auto_wake_on_proxy",
                        code="GAME_NOT_RUNNING",
                    ),
                    status_code=503,
                )

        base_url, uds_path = self.process_manager.get_upstream_endpoint(game_id)
        return adapter, instance, base_url, uds_path

    async def forward_api(self, request: Request, game_id: str, subpath: str) -> Response:
        resolved = await self._resolve_ready_upstream(request, game_id)
        if isinstance(resolved, JSONResponse):
            return resolved
        adapter, instance, base_url, uds_path = resolved

        target_path = "/" + subpath.lstrip("/")
        qs = _filtered_query(request)
        url = f"{base_url}{target_path}" + (f"?{qs}" if qs else "")

        fwd_headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        fwd_headers.update(adapter.auth_headers(instance))
        body = await request.body() if request.method in ("POST", "PUT", "PATCH", "DELETE") else None

        transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
        is_sse_hint = "text/event-stream" in request.headers.get("accept", "").lower() or target_path.endswith("/stream")

        if is_sse_hint:
            return await self._forward_sse(request, url, fwd_headers, transport)

        timeout = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)
        try:
            async with httpx.AsyncClient(transport=transport, timeout=timeout) as client:
                upstream = await client.request(
                    request.method,
                    url,
                    headers=fwd_headers,
                    content=body,
                )
        except httpx.ConnectError:
            return JSONResponse(
                _envelope(False, f"无法连接到游戏子服务 {game_id} ({base_url})", code="UPSTREAM_UNREACHABLE"),
                status_code=502,
            )
        except httpx.TimeoutException:
            return JSONResponse(
                _envelope(False, f"请求游戏子服务 {game_id} 超时", code="UPSTREAM_TIMEOUT"),
                status_code=504,
            )
        except Exception as err:
            logger.exception("Proxy error forwarding %s %s to %s", request.method, target_path, game_id)
            return JSONResponse(
                _envelope(False, f"转发请求失败: {err}", code="PROXY_ERROR"),
                status_code=502,
            )

        resp_headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower() not in {"content-length", "transfer-encoding", "connection", "content-encoding"}
        }
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=upstream.headers.get("content-type"),
        )

    async def _forward_sse(
        self,
        request: Request,
        url: str,
        headers: dict[str, str],
        transport: httpx.AsyncHTTPTransport | None,
    ) -> Response:
        client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0))
        try:
            req = client.build_request("GET", url, headers=headers)
            upstream = await client.send(req, stream=True)
        except Exception as err:
            await client.aclose()
            return JSONResponse(
                _envelope(False, f"SSE 转发连接失败: {err}", code="UPSTREAM_SSE_ERROR"),
                status_code=502,
            )

        if upstream.status_code >= 400:
            content = await upstream.aread()
            ctype = upstream.headers.get("content-type", "application/json")
            status = upstream.status_code
            await upstream.aclose()
            await client.aclose()
            return Response(content=content, status_code=status, media_type=ctype)

        async def event_iter():
            try:
                async for chunk in upstream.aiter_bytes():
                    if await request.is_disconnected():
                        break
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            event_iter(),
            status_code=upstream.status_code,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def forward_ui(self, request: Request, game_id: str, subpath: str, manager_token: str = "") -> Response:
        resolved = await self._resolve_ready_upstream(request, game_id)
        if isinstance(resolved, JSONResponse):
            return resolved
        adapter, instance, base_url, uds_path = resolved

        target_path = "/" + subpath.lstrip("/") if subpath else "/"
        qs = _filtered_query(request)
        url = f"{base_url}{target_path}" + (f"?{qs}" if qs else "")
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        headers.update(adapter.auth_headers(instance))

        transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
        try:
            async with httpx.AsyncClient(transport=transport, timeout=30.0) as client:
                upstream = await client.get(url, headers=headers)
        except Exception as err:
            return HTMLResponse(
                f"<h2>无法连接到 {game_id} 原生控制台</h2><p>{err}</p>",
                status_code=502,
            )

        ctype = upstream.headers.get("content-type", "")
        if "text/html" in ctype.lower():
            rewritten = inject_ui_shim(upstream.text, game_id, manager_token)
            return HTMLResponse(rewritten, status_code=upstream.status_code)

        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=ctype or None,
        )
