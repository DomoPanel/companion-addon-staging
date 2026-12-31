"""Cliente de túnel saliente TLS WebSocket para DomoPanel Connect (HA Local).

Se conecta automáticamente por HTTPS/WSS saliente (`wss://<domopanel>/api/companion/connect-tunnel`)
cuando el módulo `tunnel_private` (DomoPanel Connect) está activado en DomoPanel:
- 0 puertos abiertos en el router del cliente (funciona tras CGNAT / 4G / doble NAT).
- Soporta HTTP completo y WebSocket (`/api/websocket` de Home Assistant).
- Autodetecta el host/puerto/esquema local de Home Assistant (8123 o 80, HTTP o HTTPS/DuckDNS).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import ssl
from typing import Any, Optional

import httpx
import websockets

from .config import load_options, load_state, save_state

logger = logging.getLogger("companion.connect")

_STRIP_REQ_HEADERS = {
    "host",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "accept-encoding",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "cf-connecting-ip",
    "cf-ipcountry",
    "cf-ray",
    "cf-visitor",
}


async def _detect_local_ha_base() -> tuple[str, str]:
    """Devuelve (http_base, ws_base) del Home Assistant local (autodetecta 8123/80 y HTTP/HTTPS)."""
    is_sup = bool(os.environ.get("SUPERVISOR_TOKEN", "").strip())
    hosts = [os.environ.get("HA_LOCAL_HOST", "").strip()] if os.environ.get("HA_LOCAL_HOST") else []
    if is_sup:
        hosts.extend(["homeassistant", "172.30.32.1", "127.0.0.1"])
    else:
        hosts.extend(["127.0.0.1", "homeassistant"])
    ports = [int(os.environ.get("HA_LOCAL_PORT", "8123")), 8123, 80]
    seen: set[tuple[str, str, int]] = set()

    async with httpx.AsyncClient(timeout=2.5, verify=False, follow_redirects=False) as client:
        for h in hosts:
            if not h:
                continue
            for p in ports:
                for scheme in ("http", "https"):
                    key = (scheme, h, p)
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        r = await client.get(f"{scheme}://{h}:{p}/manifest.json")
                        if r.status_code < 400:
                            ws_scheme = "wss" if scheme == "https" else "ws"
                            return f"{scheme}://{h}:{p}", f"{ws_scheme}://{h}:{p}"
                    except Exception:
                        continue
    return "http://homeassistant:8123", "ws://homeassistant:8123"


async def _handle_http_req(
    tunnel_ws,
    send_lock: asyncio.Lock,
    local_target: dict[str, str],
    http_client: httpx.AsyncClient,
    msg: dict[str, Any],
) -> None:
    req_id = str(msg.get("id") or "")
    method = str(msg.get("method") or "GET").upper()
    path = str(msg.get("path") or "/")
    if not path.startswith("/"):
        path = "/" + path
    in_hdrs = msg.get("headers") or {}
    fwd_hdrs = {k: v for k, v in in_hdrs.items() if k.lower() not in _STRIP_REQ_HEADERS}
    fwd_hdrs["Accept-Encoding"] = "identity"
    body = base64.b64decode(msg.get("body_b64") or "") if msg.get("body_b64") else None

    try:
        try:
            r = await http_client.request(
                method,
                f"{local_target['http']}{path}",
                headers=fwd_hdrs,
                content=body,
            )
        except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
            new_http, new_ws = await _detect_local_ha_base()
            local_target["http"] = new_http
            local_target["ws"] = new_ws
            r = await http_client.request(
                method,
                f"{local_target['http']}{path}",
                headers=fwd_hdrs,
                content=body,
            )
        out_hdrs = [[k, v] for k, v in r.headers.multi_items()]
        payload = {
            "type": "http_res",
            "id": req_id,
            "status": r.status_code,
            "headers": out_hdrs,
            "body_b64": base64.b64encode(r.content).decode("ascii") if r.content else "",
        }
    except Exception as exc:
        payload = {
            "type": "http_res",
            "id": req_id,
            "status": 502,
            "headers": [["content-type", "text/plain; charset=utf-8"]],
            "body_b64": base64.b64encode(f"Error conectando con HA local: {exc}".encode("utf-8")).decode("ascii"),
        }
    try:
        async with send_lock:
            await tunnel_ws.send(json.dumps(payload))
    except Exception:
        pass


async def _bridge_local_ws(
    tunnel_ws,
    send_lock: asyncio.Lock,
    local_ws_base: str,
    wid: str,
    path: str,
    ws_in_queues: dict[str, asyncio.Queue],
) -> None:
    if not path.startswith("/"):
        path = "/" + path
    ssl_ctx = None
    if local_ws_base.startswith("wss://"):
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
    q = ws_in_queues[wid]
    try:
        async with websockets.connect(
            f"{local_ws_base}{path}",
            ssl=ssl_ctx,
            max_size=8 * 1024 * 1024,
            open_timeout=10,
        ) as local_ws:
            async with send_lock:
                await tunnel_ws.send(json.dumps({"type": "ws_open_ok", "id": wid}))

            async def _t2l():
                while True:
                    m = await q.get()
                    if m.get("type") == "ws_close":
                        break
                    if m.get("kind") == "bytes":
                        await local_ws.send(base64.b64decode(m.get("data") or ""))
                    else:
                        await local_ws.send(str(m.get("data") or ""))

            async def _l2t():
                async for raw in local_ws:
                    if isinstance(raw, bytes):
                        out = {
                            "type": "ws_msg",
                            "id": wid,
                            "kind": "bytes",
                            "data": base64.b64encode(raw).decode("ascii"),
                        }
                    else:
                        out = {"type": "ws_msg", "id": wid, "kind": "text", "data": str(raw)}
                    async with send_lock:
                        await tunnel_ws.send(json.dumps(out))

            t1 = asyncio.create_task(_t2l())
            t2 = asyncio.create_task(_l2t())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
    except Exception as exc:
        logger.debug("Local WS bridge %s ended: %s", wid, exc)
    finally:
        ws_in_queues.pop(wid, None)
        try:
            async with send_lock:
                await tunnel_ws.send(json.dumps({"type": "ws_close", "id": wid}))
        except Exception:
            pass


async def _should_connect_tunnel(fast_boot: bool = False) -> tuple[bool, str, str]:
    state = load_state()
    opts = load_options()
    token = (state.get("companion_token") or "").strip()
    control_url = (state.get("control_url") or opts.get("control_url") or "").rstrip("/")
    if not state.get("paired") or not token or not control_url:
        return False, "", ""
    # En el arranque inicial, si el estado local ya tenía el túnel activo, conectar al instante
    # sin esperar una petición HTTP previa (el propio handshake WSS valida token y módulo).
    if fast_boot and bool((state.get("modules") or {}).get("tunnel_private")):
        return True, control_url, token
    # Consultar estado real de módulos en DomoPanel para conectar rápido al activar el interruptor
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(
                f"{control_url}/api/companion/verify-token",
                headers={"Authorization": f"Bearer {token}"},
            )
            if r.status_code == 401:
                state["paired"] = False
                state["companion_token"] = ""
                save_state(state)
                return False, "", ""
            if r.status_code == 200:
                mods = (r.json() or {}).get("modules") or {}
                if isinstance(mods, dict):
                    state["modules"] = mods
                    save_state(state)
                return bool(mods.get("tunnel_private")), control_url, token
    except Exception:
        pass
    return bool((state.get("modules") or {}).get("tunnel_private")), control_url, token


async def connect_tunnel_background_loop() -> None:
    """Mantiene el túnel saliente DomoPanel Connect activo mientras el módulo esté habilitado."""
    retry_delay = 1
    first_boot = True
    while True:
        try:
            want, control_url, token = await _should_connect_tunnel(fast_boot=first_boot)
            first_boot = False
            if not want:
                retry_delay = 1
                await asyncio.sleep(5)
                continue

            state = load_state()
            cached_http = str(state.get("last_local_http") or "").strip()
            cached_ws = str(state.get("last_local_ws") or "").strip()
            if cached_http and cached_ws:
                local_http, local_ws_base = cached_http, cached_ws
            else:
                local_http, local_ws_base = await _detect_local_ha_base()
                state["last_local_http"] = local_http
                state["last_local_ws"] = local_ws_base
                try:
                    save_state(state)
                except Exception:
                    pass

            local_target = {"http": local_http, "ws": local_ws_base}
            ws_url = control_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/companion/connect-tunnel"
            send_lock = asyncio.Lock()
            ws_in_queues: dict[str, asyncio.Queue] = {}

            async with httpx.AsyncClient(timeout=35.0, verify=False, follow_redirects=False) as http_client:
                async with websockets.connect(
                    ws_url,
                    additional_headers={"Authorization": f"Bearer {token}"},
                    max_size=24 * 1024 * 1024,
                    ping_interval=10,
                    ping_timeout=8,
                    open_timeout=10,
                ) as tunnel_ws:
                    retry_delay = 1
                    print(f"[DomoPanel Connect] Túnel conectado: {ws_url} -> {local_target['http']}", flush=True)

                    async def _keepalive():
                        while True:
                            await asyncio.sleep(15)
                            async with send_lock:
                                await tunnel_ws.send(json.dumps({"type": "ping"}))

                    ka = asyncio.create_task(_keepalive())
                    try:
                        async for raw in tunnel_ws:
                            msg = json.loads(raw)
                            mtype = str(msg.get("type") or "")
                            if mtype == "http_req":
                                asyncio.create_task(
                                    _handle_http_req(tunnel_ws, send_lock, local_target, http_client, msg)
                                )
                            elif mtype == "ws_open":
                                wid = str(msg.get("id") or "")
                                if wid:
                                    ws_in_queues[wid] = asyncio.Queue(maxsize=256)
                                    asyncio.create_task(
                                        _bridge_local_ws(
                                            tunnel_ws,
                                            send_lock,
                                            local_target["ws"],
                                            wid,
                                            str(msg.get("path") or "/api/websocket"),
                                            ws_in_queues,
                                        )
                                    )
                            elif mtype in ("ws_msg", "ws_close"):
                                wid = str(msg.get("id") or "")
                                q = ws_in_queues.get(wid)
                                if q:
                                    await q.put(msg)
                    finally:
                        ka.cancel()
                        for q in list(ws_in_queues.values()):
                            try:
                                q.put_nowait({"type": "ws_close"})
                            except Exception:
                                pass
                        ws_in_queues.clear()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[DomoPanel Connect] Reconectando en {retry_delay}s ({exc})", flush=True)
        await asyncio.sleep(retry_delay)
        retry_delay = min(6, retry_delay + 1)
