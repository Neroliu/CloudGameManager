"""Transport-agnostic HTTP proxy for game APIs (JSON/binary/SSE) and native WebUI rewriting."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.websockets import WebSocket, WebSocketDisconnect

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


def _filtered_query(request: Request | WebSocket, drop_keys: set[str] = frozenset({"token", "auto_wake"})) -> str:
    pairs = [(k, v) for k, v in request.query_params.multi_items() if k not in drop_keys]
    return urlencode(pairs)


def _build_ui_rewrite_shim(game_id: str, manager_token: str) -> str:
    """Inject a client-side shim so child WebUIs route /api, /ws, /mcp, /openapi.json through Manager gateway."""
    gid_json = json.dumps(game_id)
    tok_json = json.dumps(manager_token)
    return f"""<script data-cgm-shim="1">
(function() {{
  const GAME_ID = {gid_json};
  const PREFIX = '/api/games/' + encodeURIComponent(GAME_ID);
  const UI_PREFIX = '/ui/' + encodeURIComponent(GAME_ID);
  const injectedToken = {tok_json};
  window.__CGM_PROXIED__ = true;
  window.__CGM_GAME_ID__ = GAME_ID;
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
  function shouldGatewayPath(pathname) {{
    return (
      pathname.startsWith('/api/') ||
      pathname === '/openapi.json' ||
      pathname.startsWith('/ws/') ||
      pathname === '/ws' ||
      pathname === '/mcp' ||
      pathname.startsWith('/mcp/')
    );
  }}
  function rewriteUrl(rawUrl, appendToken, isWs) {{
    if (typeof rawUrl !== 'string' || !rawUrl) return rawUrl;
    let parsed;
    let isAbsolute = false;
    try {{
      isAbsolute = /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(rawUrl);
      parsed = new URL(rawUrl, window.location.origin);
    }} catch (_) {{
      return rawUrl;
    }}
    const sameHost = parsed.host === window.location.host;
    if (!sameHost) return rawUrl;

    let rewritten = false;
    if (!parsed.pathname.startsWith(PREFIX + '/') && parsed.pathname !== PREFIX && shouldGatewayPath(parsed.pathname)) {{
      parsed.pathname = PREFIX + parsed.pathname;
      rewritten = true;
    }} else if (
      !parsed.pathname.startsWith(UI_PREFIX + '/') &&
      !parsed.pathname.startsWith(PREFIX + '/') &&
      (parsed.pathname.startsWith('/assets/') || parsed.pathname.startsWith('/static/'))
    ) {{
      parsed.pathname = UI_PREFIX + parsed.pathname;
      rewritten = true;
    }}

    if (appendToken && parsed.pathname.startsWith(PREFIX)) {{
      const tok = getToken();
      if (tok) {{
        parsed.searchParams.set('token', tok);
      }}
    }}

    if (isWs) {{
      parsed.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      return parsed.toString();
    }}
    if (isAbsolute) {{
      return parsed.toString();
    }}
    return rewritten || (appendToken && parsed.pathname.startsWith(PREFIX))
      ? (parsed.pathname + parsed.search + parsed.hash)
      : rawUrl;
  }}

  function isGatewayUrl(url) {{
    if (typeof url !== 'string' || !url) return false;
    try {{
      const p = new URL(url, window.location.origin);
      return p.host === window.location.host && (p.pathname === PREFIX || p.pathname.startsWith(PREFIX + '/'));
    }} catch (_) {{
      return url.startsWith(PREFIX);
    }}
  }}

  const origFetch = window.fetch.bind(window);
  window.fetch = function(input, init) {{
    const tok = getToken();
    const nextInit = Object.assign({{}}, init || {{}});
    if (typeof input === 'string' || input instanceof URL) {{
      const rewritten = rewriteUrl(String(input), false, false);
      if (isGatewayUrl(rewritten) && tok) {{
        const headers = new Headers(nextInit.headers || {{}});
        headers.set('Authorization', 'Bearer ' + tok);
        nextInit.headers = headers;
      }}
      return origFetch(rewritten, nextInit);
    }}
    if (typeof Request !== 'undefined' && input instanceof Request) {{
      const rewritten = rewriteUrl(input.url, false, false);
      const needsAuth = isGatewayUrl(rewritten) && Boolean(tok);
      if (rewritten !== input.url || needsAuth) {{
        const headers = new Headers(input.headers);
        if (nextInit.headers) {{
          new Headers(nextInit.headers).forEach(function(v, k) {{ headers.set(k, v); }});
        }}
        if (needsAuth) {{
          headers.set('Authorization', 'Bearer ' + tok);
        }}
        nextInit.headers = headers;
        return origFetch(new Request(rewritten, input), nextInit);
      }}
    }}
    return origFetch(input, nextInit);
  }};

  const OrigXHR = window.XMLHttpRequest;
  if (OrigXHR && OrigXHR.prototype) {{
    const origOpen = OrigXHR.prototype.open;
    const origSend = OrigXHR.prototype.send;
    OrigXHR.prototype.open = function(method, url) {{
      const rewritten = rewriteUrl(String(url), false, false);
      this.__cgmProxiedUrl = rewritten;
      const args = Array.prototype.slice.call(arguments);
      args[1] = rewritten;
      return origOpen.apply(this, args);
    }};
    OrigXHR.prototype.send = function() {{
      try {{
        const tok = getToken();
        if (tok && isGatewayUrl(this.__cgmProxiedUrl)) {{
          this.setRequestHeader('Authorization', 'Bearer ' + tok);
        }}
      }} catch (_) {{}}
      return origSend.apply(this, arguments);
    }};
  }}

  const OrigEventSource = window.EventSource;
  if (OrigEventSource) {{
    window.EventSource = function(url, config) {{
      return new OrigEventSource(rewriteUrl(String(url), true, false), config);
    }};
    window.EventSource.prototype = OrigEventSource.prototype;
  }}

  const OrigWebSocket = window.WebSocket;
  if (OrigWebSocket) {{
    window.WebSocket = function(url, protocols) {{
      const target = rewriteUrl(String(url), true, true);
      return protocols !== undefined ? new OrigWebSocket(target, protocols) : new OrigWebSocket(target);
    }};
    window.WebSocket.prototype = OrigWebSocket.prototype;
    window.WebSocket.CONNECTING = OrigWebSocket.CONNECTING;
    window.WebSocket.OPEN = OrigWebSocket.OPEN;
    window.WebSocket.CLOSING = OrigWebSocket.CLOSING;
    window.WebSocket.CLOSED = OrigWebSocket.CLOSED;
  }}

  const imgDesc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
  if (imgDesc && imgDesc.set) {{
    Object.defineProperty(HTMLImageElement.prototype, 'src', {{
      get: imgDesc.get,
      set: function(val) {{ return imgDesc.set.call(this, rewriteUrl(String(val), true, false)); }},
      configurable: true,
    }});
  }}
  const origSetAttr = Element.prototype.setAttribute;
  Element.prototype.setAttribute = function(name, value) {{
    const lower = name ? String(name).toLowerCase() : '';
    if ((lower === 'src' || lower === 'href') && typeof value === 'string') {{
      const rewritten = rewriteUrl(value, lower === 'src', false);
      if (rewritten !== value) {{
        return origSetAttr.call(this, name, rewritten);
      }}
    }}
    return origSetAttr.call(this, name, value);
  }};
}})();
</script>"""


_HEAD_TAG_RE = re.compile(r"<head\b[^>]*>", re.IGNORECASE)
_OPENAPI_HREF_RE = re.compile(r"""(\bhref\s*=\s*)(["'])/openapi\.json\2""", re.IGNORECASE)
_ROOT_ASSET_ATTR_RE = re.compile(r"""(\b(?:src|href)\s*=\s*)(["'])(/(?:assets|static)/[^"']+)\2""", re.IGNORECASE)


def inject_ui_shim(html: str, game_id: str, manager_token: str) -> str:
    encoded_gid = quote(game_id, safe="")
    api_prefix = f"/api/games/{encoded_gid}"
    ui_prefix = f"/ui/{encoded_gid}"

    out = _OPENAPI_HREF_RE.sub(rf"\1\2{api_prefix}/openapi.json\2", html)
    out = _ROOT_ASSET_ATTR_RE.sub(rf"\1\2{ui_prefix}\3\2", out)

    shim = _build_ui_rewrite_shim(game_id, manager_token)
    m = _HEAD_TAG_RE.search(out)
    if m:
        pos = m.end()
        return out[:pos] + "\n" + shim + out[pos:]
    return shim + "\n" + out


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
        request: Request | WebSocket,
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
        client = httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
        )
        try:
            req = client.build_request(request.method, url, headers=fwd_headers, content=body)
            upstream = await asyncio.wait_for(client.send(req, stream=True), timeout=180.0)
        except httpx.ConnectError:
            await client.aclose()
            return JSONResponse(
                _envelope(False, f"无法连接到游戏子服务 {game_id} ({base_url})", code="UPSTREAM_UNREACHABLE"),
                status_code=502,
            )
        except (httpx.TimeoutException, asyncio.TimeoutError):
            await client.aclose()
            return JSONResponse(
                _envelope(False, f"请求游戏子服务 {game_id} 超时", code="UPSTREAM_TIMEOUT"),
                status_code=504,
            )
        except Exception as err:
            await client.aclose()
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
        ctype = upstream.headers.get("content-type", "")
        if "text/event-stream" in ctype.lower():
            resp_headers["Cache-Control"] = "no-cache"
            resp_headers["X-Accel-Buffering"] = "no"
            return self._build_sse_streaming_response(request, client, upstream, resp_headers)

        try:
            content = await asyncio.wait_for(upstream.aread(), timeout=180.0)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return JSONResponse(
                _envelope(False, f"读取游戏子服务 {game_id} 响应超时", code="UPSTREAM_TIMEOUT"),
                status_code=504,
            )
        finally:
            await upstream.aclose()
            await client.aclose()

        return Response(
            content=content,
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=ctype or None,
        )

    def _build_sse_streaming_response(
        self,
        request: Request,
        client: httpx.AsyncClient,
        upstream: httpx.Response,
        resp_headers: dict[str, str],
    ) -> StreamingResponse:
        async def event_iter():
            aiter = upstream.aiter_bytes()
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    next_task = asyncio.create_task(aiter.__anext__())
                    try:
                        while not next_task.done():
                            done, _ = await asyncio.wait({next_task}, timeout=2.0)
                            if done:
                                break
                            if await request.is_disconnected():
                                next_task.cancel()
                                try:
                                    await next_task
                                except (asyncio.CancelledError, StopAsyncIteration, Exception):
                                    pass
                                return
                        chunk = await next_task
                    except StopAsyncIteration:
                        break
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            event_iter(),
            status_code=upstream.status_code,
            media_type="text/event-stream",
            headers=resp_headers,
        )

    async def forward_ws(self, websocket: WebSocket, game_id: str, subpath: str) -> None:
        resolved = await self._resolve_ready_upstream(websocket, game_id)
        if isinstance(resolved, JSONResponse):
            await websocket.close(code=1013)
            return
        adapter, instance, base_url, uds_path = resolved

        target_path = "/" + subpath.lstrip("/")
        qs = _filtered_query(websocket)
        ws_scheme_url = base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        ws_url = f"{ws_scheme_url}{target_path}" + (f"?{qs}" if qs else "")
        extra_headers = adapter.auth_headers(instance)

        import websockets

        try:
            if uds_path:
                upstream_ctx = websockets.unix_connect(
                    path=uds_path,
                    uri=ws_url,
                    additional_headers=extra_headers,
                    max_size=20 * 1024 * 1024,
                )
            else:
                upstream_ctx = websockets.connect(
                    ws_url,
                    additional_headers=extra_headers,
                    max_size=20 * 1024 * 1024,
                )
            async with upstream_ctx as upstream_ws:
                await websocket.accept()

                async def client_to_upstream() -> None:
                    try:
                        while True:
                            msg = await websocket.receive()
                            msg_type = msg.get("type")
                            if msg_type == "websocket.disconnect":
                                break
                            if msg.get("text") is not None:
                                await upstream_ws.send(msg["text"])
                            elif msg.get("bytes") is not None:
                                await upstream_ws.send(msg["bytes"])
                    except WebSocketDisconnect:
                        pass
                    except Exception:
                        pass

                async def upstream_to_client() -> None:
                    try:
                        async for data in upstream_ws:
                            if isinstance(data, bytes):
                                await websocket.send_bytes(data)
                            else:
                                await websocket.send_text(data)
                    except Exception:
                        pass

                t1 = asyncio.create_task(client_to_upstream())
                t2 = asyncio.create_task(upstream_to_client())
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except asyncio.CancelledError:
                        pass
        except Exception as err:
            logger.debug("WebSocket proxy error for %s %s: %s", game_id, target_path, err)
            try:
                await websocket.close(code=1011)
            except Exception:
                pass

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
            async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=30.0) as client:
                upstream = await client.request(request.method, url, headers=headers)
        except Exception as err:
            return HTMLResponse(
                f"<h2>无法连接到 {game_id} 原生控制台</h2><p>{err}</p>",
                status_code=502,
            )

        resp_headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower() not in {"content-length", "transfer-encoding", "connection", "content-encoding"}
        }
        ctype = upstream.headers.get("content-type", "")
        if request.method == "GET" and "text/html" in ctype.lower():
            rewritten = inject_ui_shim(upstream.text, game_id, manager_token)
            return HTMLResponse(rewritten, status_code=upstream.status_code, headers=resp_headers)

        return Response(
            content=b"" if request.method == "HEAD" else upstream.content,
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=ctype or None,
        )
