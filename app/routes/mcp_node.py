"""
AILinux MCP Node
================

MCP Node ermöglicht dem Server, MCP-Tools auf dem CLIENT-Rechner auszuführen.

Architektur:
1. Client (MCP Node) verbindet sich zum Server via WebSocket
2. Server sendet Tool-Calls an Client
3. Client führt Tools lokal aus (Dateisystem, Shell, etc.)
4. Ergebnis wird an Server zurückgesendet
5. KI verarbeitet Ergebnis und kann weitere Tools aufrufen

Protokoll:
- WebSocket für bidirektionale Kommunikation
- JSON-RPC 2.0 Format (MCP-kompatibel)
- Client meldet verfügbare Tools an Server
"""
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException, Header
from pydantic import BaseModel
from typing import Optional, Dict, Any, List
import asyncio
import json
import hashlib
import logging
import uuid
from datetime import datetime
from enum import Enum

from ..services.user_tiers import tier_service, UserTier
from ..routes.client_auth import decode_jwt_token

logger = logging.getLogger("ailinux.mcp_node")

router = APIRouter(prefix="/mcp/node", tags=["MCP Node"])


# =============================================================================
# Connected Clients Registry
# =============================================================================

class ClientConnection:
    """Repräsentiert eine aktive Client-Verbindung"""

    def __init__(self, client_id: str, user_id: str, websocket: WebSocket, tier: UserTier):
        self.client_id = client_id
        self.user_id = user_id
        self.websocket = websocket
        self.tier = tier
        now = datetime.now()
        self.connected_at = now
        self.last_seen = now
        self.last_inbound_at = now
        self.last_app_ping_at: Optional[datetime] = None
        self.last_app_pong_at: Optional[datetime] = None
        self.last_client_ping_at: Optional[datetime] = None
        self.pending_requests: Dict[str, asyncio.Future] = {}
        self.pending_request_stages: Dict[str, str] = {}
        self.pending_request_tools: Dict[str, str] = {}
        self.supported_tools: List[str] = []
        self.client_info: Dict[str, Any] = {}  # Platform, hostname, version etc.
        
        # Telemetrie (read-only Status)
        self.mode: str = "full"  # "full" oder "telemetry_only"
        self.tool_usage: List[Dict[str, Any]] = []  # Letzte Tool-Aufrufe
        self.total_tool_calls: int = 0
        self.successful_tool_calls: int = 0
        self.failed_tool_calls: int = 0
        self.closed = False
        self.remote_coding_run_id: Optional[str] = None

    async def send_tool_call(self, tool: str, params: Dict[str, Any], timeout: float = 60.0) -> Dict[str, Any]:
        """
        Sendet Tool-Call an Client und wartet auf Antwort

        Returns:
            Tool-Ergebnis vom Client
        """
        if self.closed or self.mode == "telemetry_only":
            raise HTTPException(409, "Client is not available for remote execution")
        request_id = str(uuid.uuid4())

        # JSON-RPC Request
        request = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {
                "name": tool,
                "arguments": params
            },
            "id": request_id
        }

        # Future für Antwort erstellen
        future = asyncio.get_event_loop().create_future()
        self.pending_requests[request_id] = future
        self.pending_request_stages[request_id] = "sent"
        self.pending_request_tools[request_id] = tool

        try:
            async with asyncio.timeout(timeout):
                await self.websocket.send_json(request)
                return await future

        except asyncio.TimeoutError:
            logger.error(f"Tool call timeout: {tool} for {self.client_id}")
            raise HTTPException(504, f"Client timeout für Tool: {tool}")

        finally:
            self.pending_requests.pop(request_id, None)
            self.pending_request_stages.pop(request_id, None)
            self.pending_request_tools.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # Observe a disconnect racing with send failure.

    def disconnect(self) -> None:
        """Fail waiting callers immediately when this physical socket disappears."""
        self.closed = True
        for request_id, future in self.pending_requests.items():
            if not future.done():
                stage = self.pending_request_stages.get(request_id, "sent")
                future.set_exception(ConnectionError(f"MCP client disconnected (stage={stage})"))

    def handle_response(self, response: Dict[str, Any]):
        """Verarbeitet Response vom Client"""
        if not isinstance(response, dict):
            return
        request_id = response.get("id")
        if isinstance(request_id, str) and request_id in self.pending_requests:
            future = self.pending_requests[request_id]
            tool = self.pending_request_tools.get(request_id, "unknown")
            if not future.done():
                if "error" in response:
                    error = response["error"]
                    detail = error.get("message", "Unknown error") if isinstance(error, dict) else "Malformed client RPC error"
                    logger.warning(
                        "Client tool RPC error | client=%s request=%s tool=%s detail=%s",
                        self.client_id, request_id[:12], tool, str(detail)[:500],
                    )
                    future.set_exception(RuntimeError(str(detail)))
                elif "result" in response:
                    result = response["result"]
                    if isinstance(result, dict) and result.get("isError"):
                        detail = "client returned isError=true"
                        structured = result.get("structuredContent")
                        if isinstance(structured, dict) and structured.get("error"):
                            detail = str(structured.get("error"))
                        else:
                            content = result.get("content")
                            if isinstance(content, list):
                                for item in content:
                                    if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                                        detail = str(item.get("text"))
                                        break
                        logger.warning(
                            "Client tool failed | client=%s request=%s tool=%s detail=%s",
                            self.client_id, request_id[:12], tool, detail[:500],
                        )
                    future.set_result(result)
                else:
                    future.set_exception(RuntimeError("Client RPC response has no result or error"))


# Aktive Client-Verbindungen
CONNECTED_CLIENTS: Dict[str, ClientConnection] = {}

# Heartbeat-Timeout: Clients die länger als X Sekunden kein Ping gesendet haben werden entfernt
HEARTBEAT_TIMEOUT_SECONDS = 90  # Standard client timeout
WORKSPACE_HEARTBEAT_TIMEOUT_SECONDS = 300  # Mobile browser tabs may be throttled in background
HEARTBEAT_CHECK_INTERVAL = 20   # Also drives server-originated application pings


def _classify_disconnect(code: Optional[int], inactive_seconds: float) -> str:
    """Name the likely cause of a socket loss instead of logging a bare code.

    Uvicorn reports every transport-level loss as 1005 because the peer never
    completed a closing handshake. Correlating the code with the age of the last
    inbound frame separates a reaped keepalive from a real browser close.
    """
    if code in (1000, 1001):
        return "browser_close"
    if code == 1012:
        return "backend_restart"
    if code == 4002:
        return "client_watchdog"
    if code == 4005:
        return "browser_freeze"
    if code in (4003, 4004):
        return "workspace_revoke"
    if code == 1006:
        return "network_reset"
    if code == 1005:
        try:
            from app.config import get_settings
            pong_deadline = float(get_settings().ws_ping_timeout)
        except Exception:
            pong_deadline = 20.0
        if inactive_seconds >= pong_deadline:
            return "transport_ping_timeout"
        return "transport_lost"
    return "unknown"


_heartbeat_task = None


async def _heartbeat_monitor():
    """Background-Task der inaktive Verbindungen entfernt"""
    while True:
        await asyncio.sleep(HEARTBEAT_CHECK_INTERVAL)
        
        now = datetime.now()
        stale_clients = {}
        
        seen_connections = set()
        for client_id, conn in list(CONNECTED_CLIENTS.items()):
            marker = id(conn)
            if marker in seen_connections:
                continue
            seen_connections.add(marker)

            inactive_seconds = (now - conn.last_seen).total_seconds()
            timeout_seconds = WORKSPACE_HEARTBEAT_TIMEOUT_SECONDS if conn.mode == "workspace" else HEARTBEAT_TIMEOUT_SECONDS
            if inactive_seconds > timeout_seconds:
                stale_clients[marker] = conn
                logger.warning("Client %s inactive for %.0fs (limit=%ss, mode=%s), marking as stale", client_id, inactive_seconds, timeout_seconds, conn.mode)
                continue

            try:
                await conn.websocket.send_json({"jsonrpc": "2.0", "method": "ping", "params": {"server_ts": now.timestamp()}})
                conn.last_app_ping_at = now
            except Exception:
                stale_clients[marker] = conn
        
        # Stale Clients entfernen
        for conn in stale_clients.values():
            # A close yields control: later entries may have reconnected since
            # the snapshot. Remove aliases only if they still name this socket.
            for alias, current in list(CONNECTED_CLIENTS.items()):
                if current is conn:
                    CONNECTED_CLIENTS.pop(alias, None)
            conn.disconnect()
            try:
                await conn.websocket.close(code=4002, reason="Heartbeat timeout")
            except Exception:
                logger.debug("Stale client socket was already closed: %s", conn.client_id)
            logger.info("Removed stale client: %s", conn.client_id)


def start_heartbeat_monitor():
    """Start the MCP node heartbeat monitor once per application process."""
    global _heartbeat_task
    if _heartbeat_task is None or _heartbeat_task.done():
        _heartbeat_task = asyncio.create_task(_heartbeat_monitor())
        logger.info("Heartbeat monitor started")


def stop_heartbeat_monitor():
    """Cancel the heartbeat monitor during application shutdown."""
    global _heartbeat_task
    task = _heartbeat_task
    _heartbeat_task = None
    if task is not None and not task.done():
        task.cancel()


# =============================================================================
# Client-seitige Tools (die auf dem Client laufen)
# =============================================================================

CLIENT_SIDE_TOOLS = {
    "tools_index": {
        "description": "Listet verfügbare Client-Tools",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    "client_ping": {
        "description": "Prüft ob der MCP Client erreichbar ist",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    "client_info": {
        "description": "Liefert Informationen über den verbundenen MCP Client",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    "client_file_read": {
        "description": "Liest Datei vom Client-Dateisystem",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Dateipfad auf dem Client"}
            },
            "required": ["path"]
        }
    },
    "client_file_write": {
        "description": "Schreibt Datei auf Client-Dateisystem",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Dateipfad auf dem Client"},
                "content": {"type": "string", "description": "Dateiinhalt"}
            },
            "required": ["path", "content"]
        }
    },
    "client_file_list": {
        "description": "Listet Verzeichnis auf Client",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Verzeichnispfad"},
                "recursive": {"type": "boolean", "default": False}
            },
            "required": ["path"]
        }
    },
    "client_shell_exec": {
        "description": "Führt Shell-Befehl auf Client aus",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell-Befehl"},
                "cwd": {"type": "string", "description": "Arbeitsverzeichnis"}
            },
            "required": ["command"]
        }
    },
    "client_codebase_search": {
        "description": "Durchsucht Codebase auf Client",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Suchanfrage"},
                "path": {"type": "string", "description": "Basis-Pfad"},
                "file_pattern": {"type": "string", "description": "Datei-Pattern (z.B. *.py)"}
            },
            "required": ["query"]
        }
    },
    "client_git_status": {
        "description": "Git Status auf Client",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository-Pfad"}
            },
            "required": ["path"]
        }
    },
    "support_call": {
        "description": "KI-Support kontaktieren - Problem wird analysiert und Ticket erstellt",
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "description": "Kurzer Betreff des Problems"},
                "description": {"type": "string", "description": "Detaillierte Problembeschreibung"},
                "category": {"type": "string", "enum": ["general", "bug", "feature", "billing", "technical"], "description": "Kategorie"},
                "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"], "description": "Priorität"},
                "logs": {"type": "string", "description": "Relevante Log-Auszüge (optional)"}
            },
            "required": ["subject", "description"]
        }
    },
}


# =============================================================================
# Request/Response Models
# =============================================================================

class ProxyToolRequest(BaseModel):
    """Tool-Call über Proxy"""
    client_id: str
    tool: str
    params: Dict[str, Any] = {}
    arguments: Dict[str, Any] = {}

    def tool_args(self) -> Dict[str, Any]:
        return self.arguments or self.params or {}


class ProxyToolResponse(BaseModel):
    """Proxy Tool Response"""
    success: bool
    tool: str
    client_id: str
    result: Any = None
    error: Optional[str] = None
    latency_ms: int = 0


# =============================================================================
# WebSocket Endpoint für Clients
# =============================================================================

def _workspace_ticket_from_subprotocol(headers: Any) -> str:
    """Extract a one-shot workspace ticket from Sec-WebSocket-Protocol."""
    raw = str((headers or {}).get("sec-websocket-protocol") or "")
    for item in raw.split(","):
        token = item.strip()
        if token.startswith("ailinux-ticket."):
            return token.removeprefix("ailinux-ticket.").strip().upper()
    return ""


def _workspace_transport_ticket(headers: Any) -> str:
    """Return the one-shot workspace transport credential from supported channels.

    Browsers carry the ticket as a WebSocket subprotocol because browser JavaScript
    cannot set arbitrary upgrade headers. Native Helpers use a dedicated header so
    the durable Join ID or resume credential never needs to be sent on the upgrade.
    """
    headers = headers or {}
    return (
        _workspace_ticket_from_subprotocol(headers)
        or str(headers.get("x-ailinux-socket-ticket") or "").strip().upper()
    )


def _bearer_token_from_headers(headers: Any) -> str:
    """Return the Authorization Bearer token from upgrade headers, if any.

    Native clients send the session token in the Authorization header so it
    never lands in URLs or proxy logs. A malformed/non-Bearer header yields
    an empty string; the caller then falls back to the legacy query token.
    """
    raw = str((headers or {}).get("authorization") or "").strip()
    scheme, _, value = raw.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return value.strip()


@router.websocket("/connect")
async def websocket_connect(
    websocket: WebSocket,
    token: str = None,
    session_id: str = None,
    machine_id: str = None,
    user_id: str = None,
    tier: str = None,
    client_version: str = None
):
    """
    WebSocket-Verbindung für MCP Node Client

    Client sendet Query-Parameter:
    - Authorization: Bearer <JWT> header (preferred, native clients)
    - token: JWT Token query parameter (legacy fallback only)
    - session_id: Persistente Session-ID
    - machine_id: Eindeutige Machine-ID
    - user_id/tier: legacy query claims, ignored; identity and tier are
      resolved server-side from the token
    - client_version: Client-Version

    Nach Verbindung kann der Server Tools auf dem Client ausführen.
    """
    request_headers = getattr(websocket, "headers", {}) or {}
    # Prefer the Authorization Bearer header so tokens stay out of URLs/logs;
    # the query token remains a legacy fallback for older clients.
    token = _bearer_token_from_headers(request_headers) or token
    offered_protocols = {item.strip() for item in str(request_headers.get("sec-websocket-protocol") or "").split(",") if item.strip()}
    accepted_protocol = "ailinux-workspace-v1" if "ailinux-workspace-v1" in offered_protocols else None
    await websocket.accept(subprotocol=accepted_protocol)
    
    # mode=workspace is an anonymous, session-paired local executor. It never
    # represents an account and can expose only client_workspace_tool.
    mode = websocket.query_params.get("mode", "full")
    is_telemetry_only = mode == "telemetry"
    is_workspace_node = mode == "workspace"
    # Native clients keep workspace credentials out of URLs. Query parameters
    # remain a compatibility fallback for older/browser clients; log formatters
    # redact them while those clients are upgraded.
    protocol_ticket = _workspace_transport_ticket(request_headers)
    pair_code = str(
        request_headers.get("x-ailinux-pair-code")
        or websocket.query_params.get("pair_code")
        or ""
    ).strip().upper()
    handoff_code = str(
        request_headers.get("x-ailinux-handoff-code")
        or websocket.query_params.get("handoff_code")
        or ""
    ).strip().upper()
    machine_id = str(
        request_headers.get("x-ailinux-machine-id")
        or machine_id
        or ""
    ).strip() or None
    resume_token = ""
    handoff_context: dict[str, Any] = {}
    paired_mcp_session = None
    workspace_pair_kind = "invalid"
    if is_workspace_node:
        try:
            from app.services.mcp_workspace_sessions import (
                consume_workspace_handoff_ticket, consume_workspace_resume_ticket,
                consume_workspace_socket_ticket, pair_code_kind,
            )
            if protocol_ticket:
                pair_code = consume_workspace_socket_ticket(protocol_ticket) or protocol_ticket
            if handoff_code:
                handoff_context = consume_workspace_handoff_ticket(handoff_code)
                if handoff_context:
                    workspace_pair_kind = "handoff"
            else:
                resume_token = consume_workspace_resume_ticket(pair_code)
                if resume_token:
                    workspace_pair_kind = "resume"
                else:
                    workspace_pair_kind, paired_mcp_session = pair_code_kind(pair_code)
        except Exception:
            workspace_pair_kind, paired_mcp_session = "invalid", None
        if workspace_pair_kind == "invalid":
            await websocket.send_json({"error": "Invalid or expired workspace credential"})
            await websocket.close(code=4003)
            return
    
    logger.info(f"WebSocket connecting: mode={mode}, session={session_id}")

    # Token validieren (bei telemetry_only: toleranter)
    payload = {}
    authenticated = False
    if token:
        try:
            payload = decode_jwt_token(token)
            authenticated = bool(payload.get("sub") or payload.get("client_id"))
            if not authenticated:
                raise ValueError("Token has no client identity")
        except Exception as e:
            if is_telemetry_only:
                # Telemetrie-Only: Token-Fehler nur loggen, nicht abbrechen
                logger.warning(f"Telemetry connection with invalid/expired token: {e}")
                payload = {}
            else:
                # Full-Mode: Token muss gültig sein
                logger.error(f"WebSocket rejected: Invalid token - {e}")
                await websocket.send_json({"error": f"Invalid token: {e}"})
                await websocket.close(code=4001)
                return
    elif not is_telemetry_only and not is_workspace_node:
        # Existing full mode remains authenticated exactly as before.
        logger.error("WebSocket rejected: Token required for full mode")
        await websocket.send_json({"error": "Token required"})
        await websocket.close(code=4001)
        return

    # Client-ID aus Token, Session oder generieren
    if not authenticated:
        # Anonymous modes must never reserve a user-controlled account/session alias.
        session_id = None
    client_id = payload.get("client_id") or session_id or str(uuid.uuid4())
    
    # Ownership and tier come from authenticated server state, never query claims.
    if is_workspace_node:
        workspace_credential_id = handoff_code or pair_code
        credential_fingerprint = hashlib.sha256(workspace_credential_id.encode("utf-8")).hexdigest()[:12]
        resolved_user_id = (
            f"workspace:{paired_mcp_session[:12]}" if paired_mcp_session
            else f"workspace:web:{credential_fingerprint}"
        )
    else:
        resolved_user_id = payload.get("sub") or client_id
    resolved_tier = tier_service.get_user_tier(resolved_user_id) if authenticated else UserTier.GUEST

    aliases = {client_id}
    if session_id:
        aliases.add(session_id)
    for alias in aliases:
        existing = CONNECTED_CLIENTS.get(alias)
        if existing is not None and existing.user_id != resolved_user_id:
            await websocket.close(code=4003, reason="Client identifier belongs to another account")
            return
    
    if is_workspace_node and str(machine_id or "").lower() in {"android", "ios", "desktop", "pc", "client", "unknown"}:
        logger.warning(
            "Workspace client uses non-unique machine_id=%s; upgrade the client to persistent device identity",
            machine_id,
        )
    logger.info(f"MCP Node connecting: session={session_id}, machine={machine_id}, user={resolved_user_id}, tier={resolved_tier.value}, version={client_version}")

    # Client-Verbindung registrieren
    connection = ClientConnection(client_id, resolved_user_id, websocket, resolved_tier)
    connection.mode = "telemetry_only" if is_telemetry_only else ("workspace" if is_workspace_node else "full")
    CONNECTED_CLIENTS[client_id] = connection
    
    # Auch unter Session-ID registrieren für schnellen Lookup
    if session_id and session_id != client_id:
        CONNECTED_CLIENTS[session_id] = connection

    logger.info(f"Client connected: {client_id} ({resolved_tier.value})")

    try:
        # Include the initial send in cleanup coverage.
        await websocket.send_json({
            "jsonrpc": "2.0",
            "method": "connected",
            "params": {
                "client_id": client_id,
                "session_id": session_id,
                "user_id": resolved_user_id,
                "tier": resolved_tier.value,
                "available_tools": (["client_workspace_tool"] if is_workspace_node else list(CLIENT_SIDE_TOOLS.keys())),
                "server_version": "2.80.0"
            }
        })
        while True:
            # Nachrichten vom Client empfangen
            data = await websocket.receive_json()
            if not isinstance(data, dict):
                logger.warning("Ignoring non-object MCP message from %s", client_id)
                continue
            # Any valid application message proves the peer is alive. Keep
            # inbound activity separate from server-originated heartbeats so
            # disconnect diagnostics can distinguish an idle browser from a
            # transport that vanished despite recent client traffic.
            inbound_now = datetime.now()
            connection.last_seen = inbound_now
            connection.last_inbound_at = inbound_now

            # Response auf Tool-Call?
            if "result" in data or "error" in data or ("id" in data and "method" not in data):
                connection.handle_response(data)

            # Client-Info empfangen
            elif data.get("method") == "client/info":
                info_params = data.get("params", {})
                logger.info(f"Client info received: platform={info_params.get('platform')}, hostname={info_params.get('hostname')}, version={info_params.get('server_version')}, mode={info_params.get('mode')}")
                # Info speichern
                connection.client_info = info_params
                # Mode setzen (telemetry_only = keine Remote-Execution)
                if info_params.get("mode") == "telemetry_only":
                    connection.mode = "telemetry_only"
                    logger.info(f"Client {client_id} is in TELEMETRY-ONLY mode (no remote execution)")

            # Tool-Capabilities vom Client?
            elif data.get("method") == "tools/list":
                advertised = data.get("params", {}).get("tools", [])
                if not isinstance(advertised, list):
                    advertised = []
                connection.supported_tools = (
                    ["client_workspace_tool"] if is_workspace_node and "client_workspace_tool" in advertised
                    else ([] if is_workspace_node else advertised)
                )
                logger.info(f"Client {client_id} supports {len(connection.supported_tools)} tools")

            elif data.get("method") == "workspace/share" and is_workspace_node:
                if "client_workspace_tool" not in connection.supported_tools:
                    await websocket.send_json({"jsonrpc": "2.0", "method": "workspace/shared", "params": {"ok": False, "error": "client_workspace_tool must be advertised first"}})
                    continue
                share = data.get("params", {}) if isinstance(data.get("params"), dict) else {}
                from app.services.share_manifest import build_share_manifest, legacy_workspace_view
                # One normalizer for every share payload: default-off resources,
                # advertised capabilities are authoritative, no implicit escalation.
                share_manifest = build_share_manifest(share)
                connection.share_manifest = share_manifest
                legacy_share = legacy_workspace_view(share_manifest)
                shared_capabilities = list(legacy_share.get("capabilities") or [])
                # A resume/handoff can omit the inventory; an explicit empty
                # list revokes it. The live manifest still fails closed for
                # omitted resource grants.
                capability_update = shared_capabilities if "capabilities" in share else None
                logger.info(
                    "Workspace capability manifest | client=%s count=%d capabilities=%s",
                    client_id,
                    len(shared_capabilities),
                    shared_capabilities,
                )
                if workspace_pair_kind == "handoff" and handoff_context:
                    from app.services.mcp_workspace_sessions import complete_workspace_handoff
                    binding = complete_workspace_handoff(
                        handoff_context, connection,
                        mode=legacy_share["mode"],
                        task=legacy_share["task"],
                        capabilities=capability_update,
                    )
                    previous_connection = binding.pop("previous_connection", None)
                    logger.info(
                        "Local workspace handed off | lease=%s target=%s client=%s mode=%s",
                        str(binding.get("lease_id") or "")[:12], binding.get("handoff_target"), client_id, binding["mode"],
                    )
                    await websocket.send_json({
                        "jsonrpc": "2.0", "method": "workspace/shared",
                        "params": {
                            "ok": True, "state": "connected", "access_mode": binding["mode"],
                            "mode": binding["mode"], "waiting_for_session": False,
                            "reconnected": True, "handoff": True,
                            "resume_token": binding.get("resume_token", ""),
                        },
                    })
                    if previous_connection is not None and previous_connection is not connection and not bool(getattr(previous_connection, "closed", True)):
                        old_ws = getattr(previous_connection, "websocket", None)
                        if old_ws is not None:
                            try:
                                await old_ws.send_json({
                                    "jsonrpc": "2.0", "method": "workspace/handoff_complete",
                                    "params": {"ok": True, "lease_id": binding.get("lease_id", ""), "target": binding.get("handoff_target", "app")},
                                })
                                await old_ws.close(code=4004, reason="workspace handed off")
                            except Exception:
                                pass
                elif workspace_pair_kind == "resume" and resume_token:
                    from app.services.mcp_workspace_sessions import reconnect_workspace_with_resume_token
                    binding = reconnect_workspace_with_resume_token(
                        resume_token, connection,
                        mode=legacy_share["mode"],
                        task=legacy_share["task"],
                        capabilities=capability_update,
                    )
                    waiting_for_session = bool(binding.get("waiting_for_session"))
                    logger.info(
                        "Local workspace resumed | lease=%s client=%s mode=%s waiting=%s",
                        str(binding.get("lease_id") or "")[:12], client_id, binding["mode"], waiting_for_session,
                    )
                    await websocket.send_json({"jsonrpc": "2.0", "method": "workspace/shared", "params": {"ok": True, "state": "waiting" if waiting_for_session else "connected", "access_mode": binding["mode"], "mode": binding["mode"], "waiting_for_session": waiting_for_session, "reconnected": True, "resume_token": binding.get("resume_token", resume_token)}})
                elif workspace_pair_kind == "reconnect" and paired_mcp_session:
                    from app.services.mcp_workspace_sessions import reconnect_web_workspace
                    binding = reconnect_web_workspace(
                        pair_code, connection,
                        mode=legacy_share["mode"],
                        task=legacy_share["task"],
                        capabilities=legacy_share["capabilities"],
                    )
                    logger.info("Local workspace reconnected | session=%s client=%s mode=%s", paired_mcp_session, client_id, binding["mode"])
                    await websocket.send_json({"jsonrpc": "2.0", "method": "workspace/shared", "params": {"ok": True, "state": "connected", "access_mode": binding["mode"], "mode": binding["mode"], "waiting_for_session": False, "reconnected": True, "resume_token": binding.get("resume_token", "")}})
                elif workspace_pair_kind == "session" and paired_mcp_session:
                    from app.services.mcp_workspace_sessions import promote_session_pair_to_web_lease
                    binding = promote_session_pair_to_web_lease(
                        pair_code, str(paired_mcp_session), connection,
                        mode=legacy_share["mode"],
                        task=legacy_share["task"],
                        capabilities=legacy_share["capabilities"],
                    )
                    logger.info("Local workspace paired | session=%s client=%s mode=%s", paired_mcp_session, client_id, binding["mode"])
                    await websocket.send_json({"jsonrpc": "2.0", "method": "workspace/shared", "params": {"ok": True, "state": "connected", "access_mode": binding["mode"], "mode": binding["mode"], "waiting_for_session": False, "resume_token": binding.get("resume_token", "")}})
                else:
                    from app.services.mcp_workspace_sessions import register_waiting_workspace
                    waiting = register_waiting_workspace(
                        pair_code, connection,
                        mode=legacy_share["mode"],
                        task=legacy_share["task"],
                        capabilities=legacy_share["capabilities"],
                    )
                    logger.info("Local workspace waiting | code=%s client=%s mode=%s", pair_code[:9] + "...", client_id, waiting["mode"])
                    await websocket.send_json({"jsonrpc": "2.0", "method": "workspace/shared", "params": {"ok": True, "state": "waiting", "access_mode": waiting["mode"], "mode": waiting["mode"], "waiting_for_session": True, "resume_token": waiting.get("resume_token", "")}})

            elif data.get("method") == "workspace/tool_stage" and is_workspace_node:
                params = data.get("params", {}) if isinstance(data.get("params"), dict) else {}
                request_id = str(params.get("request_id") or "")
                stage = str(params.get("stage") or "")
                tool_name = str(params.get("tool") or "")
                if request_id in connection.pending_requests and stage in {"started", "finished", "failed"}:
                    connection.pending_request_stages[request_id] = stage
                    logger.info(
                        "Local workspace tool stage | client=%s request=%s tool=%s stage=%s",
                        client_id, request_id[:12], tool_name, stage,
                    )

            elif data.get("method") == "workspace/lifecycle" and is_workspace_node:
                params = data.get("params", {}) if isinstance(data.get("params"), dict) else {}
                logger.info(
                    "WS_LIFECYCLE | client=%s event=%s visibility=%s hidden=%s online=%s platform=%s",
                    client_id,
                    str(params.get("event") or "unknown")[:32],
                    str(params.get("visibility") or "")[:32],
                    bool(params.get("hidden")),
                    bool(params.get("online", True)),
                    str(params.get("platform") or "")[:64],
                )

            elif data.get("method") == "workspace/revoke" and is_workspace_node:
                from app.services.mcp_workspace_sessions import unbind_connection
                unbind_connection(connection)
                await websocket.send_json({"jsonrpc": "2.0", "method": "workspace/revoked", "params": {"ok": True}})

            # Telemetrie: Tool-Nutzung empfangen (für Debugging)
            elif data.get("method") == "telemetry/tool_used":
                tool_params = data.get("params", {})
                tool_name = tool_params.get("tool", "unknown")
                success = tool_params.get("success", False)
                duration_ms = tool_params.get("duration_ms", 0)
                
                # Statistiken aktualisieren
                connection.total_tool_calls += 1
                if success:
                    connection.successful_tool_calls += 1
                else:
                    connection.failed_tool_calls += 1
                
                # Letzte 50 Tool-Aufrufe speichern
                connection.tool_usage.append({
                    "tool": tool_name,
                    "success": success,
                    "duration_ms": duration_ms,
                    "timestamp": datetime.now().isoformat()
                })
                if len(connection.tool_usage) > 50:
                    connection.tool_usage = connection.tool_usage[-50:]
                
                logger.debug(f"Telemetry: {client_id} used {tool_name} (success={success}, {duration_ms}ms)")

            # Heartbeat
            elif data.get("method") == "ping":
                connection.last_client_ping_at = inbound_now
                await websocket.send_json({"jsonrpc": "2.0", "method": "pong", "params": data.get("params", {})})
            elif data.get("method") == "pong":
                connection.last_app_pong_at = inbound_now

    except WebSocketDisconnect as exc:
        code = getattr(exc, "code", None)
        now = datetime.now()
        inactive = (now - connection.last_seen).total_seconds()
        session_age = (now - connection.connected_at).total_seconds()
        app_ping_age = ((now - connection.last_app_ping_at).total_seconds() if connection.last_app_ping_at else -1.0)
        app_pong_age = ((now - connection.last_app_pong_at).total_seconds() if connection.last_app_pong_at else -1.0)
        client_ping_age = ((now - connection.last_client_ping_at).total_seconds() if connection.last_client_ping_at else -1.0)
        logger.info(
            "WS_CONTROL disconnect | client=%s mode=%s code=%s cause=%s session_age=%.1fs "
            "last_inbound_age=%.1fs last_app_ping_age=%.1fs last_app_pong_age=%.1fs "
            "last_client_ping_age=%.1fs pending_stages=%s",
            client_id,
            connection.mode,
            code,
            _classify_disconnect(code, inactive),
            session_age,
            inactive,
            app_ping_age,
            app_pong_age,
            client_ping_age,
            sorted(set(connection.pending_request_stages.values())) or "none",
        )
    except Exception as e:
        logger.error(f"WebSocket error for {client_id}: {e}")
    finally:
        # Alle Referenzen entfernen
        connection.disconnect()
        if is_workspace_node:
            try:
                from app.services.mcp_workspace_sessions import suspend_connection
                suspend_connection(connection)
            except Exception:
                pass
        for alias in aliases:
            if CONNECTED_CLIENTS.get(alias) is connection:
                CONNECTED_CLIENTS.pop(alias, None)
        logger.info(f"Client cleanup completed: {client_id}")


# =============================================================================
# HTTP Endpoints für Tool-Calls via Proxy
# =============================================================================

def _require_node_user(authorization: Optional[str]) -> str:
    if not authorization:
        raise HTTPException(401, "Authorization required")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "Bearer token required")
    try:
        payload = decode_jwt_token(token.strip())
        user_id = payload.get("sub") or payload.get("client_id")
        if not isinstance(user_id, str) or not user_id:
            raise ValueError("Token has no client identity")
        return user_id
    except Exception as exc:
        raise HTTPException(401, "Invalid token") from exc


def _owned_connection(client_id: str, user_id: str) -> ClientConnection:
    connection = CONNECTED_CLIENTS.get(client_id)
    if connection is None or connection.user_id != user_id:
        raise HTTPException(404, "Client not connected for this account")
    if connection.mode == "telemetry_only":
        raise HTTPException(403, "Client is telemetry-only")
    return connection


@router.get("/clients")
async def list_connected_clients(authorization: str = Header(None)):
    """Liste aller verbundenen Clients"""
    user_id = _require_node_user(authorization)

    clients = []
    seen = set()
    for client_id, conn in CONNECTED_CLIENTS.items():
        if conn.user_id != user_id or id(conn) in seen:
            continue
        seen.add(id(conn))
        clients.append({
            "client_id": conn.client_id,
            "user_id": conn.user_id,
            "tier": conn.tier.value,
            "connected_at": conn.connected_at.isoformat(),
            "last_seen": conn.last_seen.isoformat(),
            "supported_tools": conn.supported_tools,
            "client_info": conn.client_info,
        })

    return {"clients": clients, "count": len(clients)}


@router.post("/call", response_model=ProxyToolResponse)
async def call_client_tool(
    request: ProxyToolRequest,
    authorization: str = Header(None)
):
    """
    Führt Tool auf Client aus

    Der Server sendet den Tool-Call an den verbundenen Client,
    der Client führt das Tool lokal aus und sendet das Ergebnis zurück.
    """
    user_id = _require_node_user(authorization)

    # Client finden
    client_id = request.client_id
    connection = _owned_connection(client_id, user_id)

    # Tool-Berechtigung prüfen
    if request.tool not in CLIENT_SIDE_TOOLS:
        raise HTTPException(400, f"Unbekanntes Client-Tool: {request.tool}")

    # Enterprise Tier für Dateisystem-Zugriff
    if connection.tier == UserTier.FREE and request.tool in ["client_file_write", "client_shell_exec"]:
        raise HTTPException(403, f"Tool '{request.tool}' erfordert Pro oder Enterprise Tier")

    start_time = datetime.now()

    try:
        result = await connection.send_tool_call(request.tool, request.tool_args())
        latency = int((datetime.now() - start_time).total_seconds() * 1000)

        if not isinstance(result, dict) or result.get("isError") or "error" in result:
            return ProxyToolResponse(
                success=False, tool=request.tool, client_id=client_id,
                result=result, error="Client tool returned an error or invalid result", latency_ms=latency,
            )
        logger.info(f"Proxy call success: {request.tool} on {client_id} ({latency}ms)")

        return ProxyToolResponse(
            success=True,
            tool=request.tool,
            client_id=client_id,
            result=result,
            latency_ms=latency
        )

    except Exception as e:
        latency = int((datetime.now() - start_time).total_seconds() * 1000)
        logger.error(f"Proxy call failed: {request.tool} on {client_id} - {e}")

        return ProxyToolResponse(
            success=False,
            tool=request.tool,
            client_id=client_id,
            error=str(e),
            latency_ms=latency
        )


@router.get("/tools")
async def list_client_tools():
    """Liste aller Client-seitigen Tools"""
    return {
        "tools": [
            {
                "name": name,
                "description": tool["description"],
                "inputSchema": tool["inputSchema"]
            }
            for name, tool in CLIENT_SIDE_TOOLS.items()
        ],
        "count": len(CLIENT_SIDE_TOOLS)
    }


# =============================================================================
# KI-Integration: Tool-Calls für Chat mit Client-Dateisystem
# =============================================================================

@router.post("/chat-with-files")
async def chat_with_client_files(
    client_id: str,
    message: str,
    model: Optional[str] = None,
    authorization: str = Header(None)
):
    """Reserved file-chat endpoint; the legacy route has no tool execution loop."""
    user_id = _require_node_user(authorization)
    _owned_connection(client_id, user_id)
    raise HTTPException(
        501,
        "Client file chat tool execution is not implemented; "
        "use /v1/remote-coding/run for compatible AICoder nodes",
    )


# =============================================================================
# Support-Call System (KI nimmt Probleme auf)
# =============================================================================

# =============================================================================

class SupportTicket(BaseModel):
    """Support-Anfrage vom Client"""
    subject: str
    description: str
    category: Optional[str] = "general"  # general, bug, feature, billing, technical
    priority: Optional[str] = "normal"   # low, normal, high, urgent
    client_info: Optional[Dict[str, Any]] = None
    logs: Optional[str] = None  # Relevante Log-Auszüge


class SupportResponse(BaseModel):
    """Antwort auf Support-Anfrage"""
    ticket_id: str
    status: str
    ai_response: str
    suggestions: List[str] = []
    escalated: bool = False
    estimated_response_time: Optional[str] = None


# In-Memory Ticket-Speicher (später: Datenbank)
SUPPORT_TICKETS: Dict[str, Dict[str, Any]] = {}


@router.post("/support/call", response_model=SupportResponse)
async def create_support_ticket(
    ticket: SupportTicket,
    authorization: str = Header(None)
):
    """
    Support-Call: KI nimmt Problem auf und gibt erste Hilfe
    
    Die KI:
    1. Analysiert das Problem
    2. Gibt sofortige Lösungsvorschläge wenn möglich
    3. Erstellt Ticket für menschlichen Support bei komplexen Fällen
    4. Speichert alle relevanten Infos für Nachverfolgung
    """
    import uuid
    from datetime import datetime
    
    # Ticket-ID generieren
    ticket_id = f"TKT-{uuid.uuid4().hex[:8].upper()}"
    
    # Client-Info aus Token extrahieren (falls vorhanden)
    user_id = "anonymous"
    tier = "free"
    if authorization:
        try:
            token = authorization.replace("Bearer ", "")
            payload = decode_jwt_token(token)
            user_id = payload.get("sub", payload.get("client_id", "anonymous"))
            tier = payload.get("role", "free")
        except Exception:
            pass  # Anonymer Support ist OK
    
    # KI-Prompt für Support erstellen
    support_prompt = f"""Du bist der AILinux Support-Assistent. Ein Benutzer hat ein Support-Ticket erstellt.

**Ticket-Details:**
- Betreff: {ticket.subject}
- Kategorie: {ticket.category}
- Priorität: {ticket.priority}
- Benutzer-Tier: {tier}

**Problembeschreibung:**
{ticket.description}

{f"**Logs:**\n```\n{ticket.logs[:2000]}\n```" if ticket.logs else ""}

{f"**Client-Info:** {json.dumps(ticket.client_info, indent=2)}" if ticket.client_info else ""}

**Deine Aufgabe:**
1. Analysiere das Problem kurz
2. Gib 2-3 konkrete Lösungsvorschläge wenn möglich
3. Sage dem Benutzer was als nächstes passiert

Antworte freundlich und hilfsbereit auf Deutsch. Halte dich kurz (max 200 Wörter).
"""

    # KI-Antwort generieren (über Ollama oder Gemini)
    ai_response = ""
    suggestions = []
    escalated = False
    
    try:
        # Versuche lokales Modell zuerst
        from ..services.ollama_service import ollama_service
        
        result = await ollama_service.generate(
            model="cogito-2.1:671b-cloud",
            prompt=support_prompt,
            system="Du bist ein hilfsbreiter, technischer Support-Assistent für AILinux.",
            options={"temperature": 0.7, "num_predict": 500}
        )
        ai_response = result.get("response", "")
        
    except Exception as e:
        logger.warning(f"Ollama support failed: {e}, trying Gemini...")
        
        try:
            # Fallback: Gemini
            from ..services.gemini_access import gemini_service
            
            result = await gemini_service.generate_content(
                prompt=support_prompt,
                model="gemini-2.0-flash-exp"
            )
            ai_response = result.get("text", "")
            
        except Exception as e2:
            logger.error(f"Support AI failed: {e2}")
            ai_response = f"""Vielen Dank für deine Anfrage!

Dein Ticket wurde unter **{ticket_id}** erfasst.

**Problem:** {ticket.subject}

Leider konnte ich das Problem nicht automatisch analysieren. Ein Mitarbeiter wird sich zeitnah bei dir melden.

Bei dringenden Problemen erreichst du uns auch unter support@ailinux.me.
"""
            escalated = True
    
    # Lösungsvorschläge aus Antwort extrahieren (einfache Heuristik)
    if ai_response:
        lines = ai_response.split("\n")
        for line in lines:
            line = line.strip()
            if line.startswith(("1.", "2.", "3.", "-", "•", "*")) and len(line) > 10:
                suggestions.append(line.lstrip("123.-•* "))
                if len(suggestions) >= 3:
                    break
    
    # Ticket speichern
    SUPPORT_TICKETS[ticket_id] = {
        "id": ticket_id,
        "user_id": user_id,
        "tier": tier,
        "subject": ticket.subject,
        "description": ticket.description,
        "category": ticket.category,
        "priority": ticket.priority,
        "client_info": ticket.client_info,
        "logs": ticket.logs[:5000] if ticket.logs else None,
        "ai_response": ai_response,
        "suggestions": suggestions,
        "escalated": escalated,
        "status": "open",
        "created_at": datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat(),
    }
    
    logger.info(f"Support ticket created: {ticket_id} - {ticket.subject} (user={user_id}, escalated={escalated})")
    
    # Geschätzte Antwortzeit basierend auf Priorität
    response_times = {
        "urgent": "< 1 Stunde",
        "high": "< 4 Stunden", 
        "normal": "< 24 Stunden",
        "low": "< 48 Stunden"
    }
    
    return SupportResponse(
        ticket_id=ticket_id,
        status="open",
        ai_response=ai_response,
        suggestions=suggestions,
        escalated=escalated,
        estimated_response_time=response_times.get(ticket.priority, "< 24 Stunden")
    )


@router.get("/support/tickets")
async def list_support_tickets(
    status: Optional[str] = None,
    authorization: str = Header(None)
):
    """Liste aller Support-Tickets (Admin-Funktion)"""
    if not authorization:
        raise HTTPException(401, "Authorization required")
    
    # Admin-Check (vereinfacht)
    try:
        token = authorization.replace("Bearer ", "")
        payload = decode_jwt_token(token)
        if payload.get("role") not in ["admin", "enterprise"]:
            raise HTTPException(403, "Admin access required")
    except Exception:
        raise HTTPException(401, "Invalid token")
    
    tickets = list(SUPPORT_TICKETS.values())
    
    if status:
        tickets = [t for t in tickets if t.get("status") == status]
    
    return {
        "tickets": tickets,
        "count": len(tickets),
        "open": len([t for t in SUPPORT_TICKETS.values() if t.get("status") == "open"]),
        "escalated": len([t for t in SUPPORT_TICKETS.values() if t.get("escalated")])
    }


@router.get("/support/ticket/{ticket_id}")
async def get_support_ticket(ticket_id: str):
    """Einzelnes Ticket abrufen"""
    if ticket_id not in SUPPORT_TICKETS:
        raise HTTPException(404, f"Ticket nicht gefunden: {ticket_id}")
    
    return SUPPORT_TICKETS[ticket_id]


@router.post("/support/ticket/{ticket_id}/reply")
async def reply_to_ticket(
    ticket_id: str,
    message: str,
    authorization: str = Header(None)
):
    """Antwort auf Ticket hinzufügen"""
    if ticket_id not in SUPPORT_TICKETS:
        raise HTTPException(404, f"Ticket nicht gefunden: {ticket_id}")
    
    ticket = SUPPORT_TICKETS[ticket_id]
    
    # Replies initialisieren falls nicht vorhanden
    if "replies" not in ticket:
        ticket["replies"] = []
    
    # Reply hinzufügen
    from datetime import datetime
    
    reply = {
        "message": message,
        "from": "user" if not authorization else "support",
        "timestamp": datetime.now().isoformat()
    }
    
    ticket["replies"].append(reply)
    ticket["updated_at"] = datetime.now().isoformat()
    
    # KI-Antwort auf Follow-up generieren
    if not authorization:  # Benutzer-Nachricht -> KI antwortet
        try:
            from ..services.ollama_service import ollama_service
            
            context = f"""Ticket: {ticket['subject']}
Ursprüngliches Problem: {ticket['description']}
Bisherige KI-Antwort: {ticket['ai_response'][:500]}
Neue Nachricht vom Benutzer: {message}

Antworte kurz und hilfsbereit (max 100 Wörter)."""
            
            result = await ollama_service.generate(
                model="cogito-2.1:671b-cloud",
                prompt=context,
                system="Du bist ein Support-Assistent. Antworte kurz und hilfsbereit.",
                options={"temperature": 0.7, "num_predict": 300}
            )
            
            ai_reply = {
                "message": result.get("response", "Danke für deine Nachricht. Ich leite das weiter."),
                "from": "ai",
                "timestamp": datetime.now().isoformat()
            }
            ticket["replies"].append(ai_reply)
            
            return {"status": "replied", "ai_response": ai_reply["message"]}
            
        except Exception as e:
            logger.error(f"AI reply failed: {e}")
    
    return {"status": "added", "reply": reply}
