import os
"""
Flarum MCP Tools v1.0
======================
Flarum Community Forum Integration für TriForce MCP.

Tools:
  flarum_discussions  - Discussions listen/suchen
  flarum_discussion   - Einzelne Discussion + Posts lesen
  flarum_posts        - Neueste Posts listen
  flarum_post_create  - Neuen Post in Discussion schreiben
  flarum_post_edit    - Eigenen Post bearbeiten
  flarum_discussion_create - Neue Discussion erstellen
  flarum_users        - User auflisten
  flarum_tags         - Verfügbare Tags listen
  flarum_refresh      - Cache leeren / Status prüfen
"""

import hashlib
import json
import logging
import re

import requests
from starlette.concurrency import run_in_threadpool
from typing import Any, Dict, Optional

logger = logging.getLogger("ailinux.mcp.flarum")

# ── Config ────────────────────────────────────────────────────────────────────
FLARUM_API   = os.getenv("FLARUM_API", "http://127.0.0.1:9080/api")


def _env_value(name: str) -> Optional[str]:
    """Read config from process env first, then the canonical TriForce store."""
    value = os.environ.get(name)
    if value:
        return value
    try:
        from app.settings_store import load_snapshot
        raw = load_snapshot().values.get(name)
        return str(raw) if raw not in (None, "") else None
    except Exception as exc:
        logger.debug("Could not read canonical TriForce config: %s", exc)
        return None


FLARUM_TOKEN = _env_value("FLARUM_TOKEN")
NOVA_USER_ID = int(_env_value("FLARUM_USER_ID") or _env_value("NOVA_USER_ID") or "2")
ADMIN_USER_ID = int(_env_value("FLARUM_ADMIN_USER_ID") or "1")
TIMEOUT      = 15

JSON_API_MIME = "application/vnd.api+json"


FLARUM_DELETE_POST_TOOL = "flarum_delete_post"
_MAX_POST_ID = 2**63 - 1
_POST_ID_PATTERN = r"[1-9][0-9]{0,18}"
FLARUM_DELETE_POST_SCHEMA = {
    "name": FLARUM_DELETE_POST_TOOL,
    "description": (
        "Permanently delete one existing Flarum reply by its explicit post_id. "
        "Owner/admin Dev OAuth only. First posts and other post types are refused. "
        "This is irreversible; confirm the exact post and deletion with the user before calling."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "post_id": {
                "description": "One positive ID of an existing Flarum reply.",
                "oneOf": [
                    {"type": "integer", "minimum": 1, "maximum": _MAX_POST_ID},
                    {"type": "string", "pattern": f"^{_POST_ID_PATTERN}$"},
                ],
            },
        },
        "required": ["post_id"],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "x_inventory": "forum",
    "x_scope": "triforce_admin",
    "x_access": "admin",
    "x_namespace": "triforce",
}


def flarum_delete_post_actor(request: Any) -> Optional[str]:
    """Require the state set only after Dev OAuth's per-request admin check."""
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict) or scope.get("path") != "/v1/mcp/triforce":
        return None
    state = getattr(request, "state", None)
    if (
        getattr(state, "mcp_auth_method", None) != "dev_oauth"
        or getattr(state, "mcp_auth_full_access", None) is not True
    ):
        return None
    user = getattr(state, "mcp_auth_user", None)
    if not isinstance(user, str) or not user.strip():
        return None
    # Stable audit identifier without logging an email, token or request header.
    return hashlib.sha256(user.strip().casefold().encode("utf-8")).hexdigest()[:24]


def _flarum_post_id(value: Any) -> Optional[int]:
    if isinstance(value, str) and re.fullmatch(_POST_ID_PATTERN, value):
        value = int(value)
    return value if type(value) is int and 0 < value <= _MAX_POST_ID else None


def _is_flarum_reply(document: Any, post_id: int) -> bool:
    data = document.get("data") if isinstance(document, dict) and not document.get("errors") else None
    if not isinstance(data, dict) or data.get("type") != "posts" or _flarum_post_id(data.get("id")) != post_id:
        return False
    attributes = data.get("attributes")
    if not isinstance(attributes, dict) or attributes.get("contentType") != "comment":
        return False
    number = attributes.get("number")
    relationships = data.get("relationships")
    discussion = relationships.get("discussion") if isinstance(relationships, dict) else None
    reference = discussion.get("data") if isinstance(discussion, dict) else None
    return (
        type(number) is int and number > 1
        and isinstance(reference, dict) and reference.get("type") == "discussions"
        and _flarum_post_id(reference.get("id")) is not None
    )


def _delete_flarum_reply(post_id: int, actor: str) -> Dict[str, Any]:
    def failure(code: str, message: str, status: Optional[int] = None) -> Dict[str, Any]:
        logger.warning(
            "flarum_delete_post actor=%s post_id=%d outcome=%s status=%s",
            actor, post_id, code, status,
        )
        result = {"success": False, "post_id": post_id, "code": code, "error": message}
        if status is not None:
            result["status_code"] = status
        return result

    # Both requests use the same fixed resource and server-owned credentials.
    # No redirect may retarget this destructive operation.
    target = f"{FLARUM_API.rstrip('/')}/posts/{post_id}"
    try:
        headers = _headers(user_id=ADMIN_USER_ID)
    except RuntimeError:
        return failure("not_configured", "Flarum moderation is not configured.")
    try:
        lookup = requests.get(
            target, headers=headers, params={"include": "discussion"},
            timeout=TIMEOUT, allow_redirects=False,
        )
    except requests.RequestException:
        return failure("metadata_unavailable", "Could not verify the Flarum reply; no deletion was sent.")
    if lookup.status_code != 200:
        return failure("metadata_rejected", "Could not verify the Flarum reply; no deletion was sent.", lookup.status_code)
    if lookup.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != JSON_API_MIME:
        return failure("not_verified_reply", "Flarum did not confirm an ordinary reply; no deletion was sent.")
    try:
        document = lookup.json()
    except ValueError:
        document = None
    if not _is_flarum_reply(document, post_id):
        return failure("not_verified_reply", "Flarum did not confirm an ordinary reply; no deletion was sent.")

    try:
        deleted = requests.delete(target, headers=headers, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return failure("deletion_unconfirmed", "Flarum did not confirm deletion. Check the post before retrying.")
    if deleted.status_code != 204:
        return failure("deletion_unconfirmed", "Flarum did not confirm deletion.", deleted.status_code)
    logger.info("flarum_delete_post actor=%s post_id=%d outcome=deleted status=204", actor, post_id)
    return {"success": True, "post_id": post_id, "status_code": 204}


async def handle_flarum_delete_post(params: Any, request: Any = None) -> Dict[str, Any]:
    """Request-aware only; deliberately not bound to generic or legacy handlers."""
    actor = flarum_delete_post_actor(request)
    if actor is None:
        logger.warning("flarum_delete_post outcome=forbidden")
        return {"success": False, "code": "forbidden", "error": "Owner/admin Dev OAuth required."}
    post_id = _flarum_post_id(params.get("post_id")) if isinstance(params, dict) and set(params) == {"post_id"} else None
    if post_id is None:
        logger.warning("flarum_delete_post actor=%s outcome=invalid_post_id", actor)
        return {"success": False, "code": "invalid_post_id", "error": "Provide exactly one positive post_id."}
    return await run_in_threadpool(_delete_flarum_reply, post_id, actor)


def is_flarum_configured() -> bool:
    """Return whether Flarum authentication is available for background work."""
    return bool(_env_value("FLARUM_TOKEN"))


# ── HTTP Client ───────────────────────────────────────────────────────────────
def _headers(token: Optional[str] = None, user_id: Optional[int] = None) -> Dict[str, str]:
    token = token or FLARUM_TOKEN
    if not token:
        raise RuntimeError("Flarum API auth missing")
    actor_id = NOVA_USER_ID if user_id is None else int(user_id)
    return {
        "Authorization": f"Token {token}; userId={actor_id}",
        "Content-Type": JSON_API_MIME,
        "Accept": JSON_API_MIME,
    }

def _get(path: str, params: Dict = None) -> Dict:
    r = requests.get(f"{FLARUM_API}{path}", headers=_headers(), params=params, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()

def _post(path: str, payload: Dict) -> Dict:
    # ensure_ascii=False: Umlaute/Unicode korrekt senden, nicht als \uXXXX escapen
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {**_headers(), "Content-Type": JSON_API_MIME}
    r = requests.post(f"{FLARUM_API}{path}", headers=hdrs, data=body, timeout=TIMEOUT)
    if r.status_code >= 400:
        try:
            err_body = r.json()
        except ValueError:
            err_body = r.text
        logger.error("Flarum POST %s failed: HTTP %s — %s", path, r.status_code, err_body)
        raise RuntimeError(f"Flarum POST {path} failed: HTTP {r.status_code} — {err_body}")
    return r.json()

def _patch(path: str, payload: Dict) -> Dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {**_headers(), "Content-Type": JSON_API_MIME}
    r = requests.patch(f"{FLARUM_API}{path}", headers=hdrs, data=body, timeout=TIMEOUT)
    if r.status_code >= 400:
        try:
            err_body = r.json()
        except ValueError:
            err_body = r.text
        logger.error("Flarum PATCH %s failed: HTTP %s — %s", path, r.status_code, err_body)
        raise RuntimeError(f"Flarum PATCH {path} failed: HTTP {r.status_code} — {err_body}")
    return r.json()

def _delete(path: str) -> bool:
    r = requests.delete(f"{FLARUM_API}{path}", headers=_headers(), timeout=TIMEOUT)
    return r.status_code in (200, 204)

def _err(msg: str, e: Exception = None) -> Dict:
    detail = str(e) if e else ""
    logger.error(f"Flarum MCP: {msg} — {detail}")
    return {"error": msg, "detail": detail}

# ── Formatters ────────────────────────────────────────────────────────────────
def _fmt_discussion(d: Dict) -> Dict:
    a = d.get("attributes", {})
    return {
        "id": d.get("id"),
        "title": a.get("title"),
        "slug": a.get("slug"),
        "comment_count": a.get("commentCount", 0),
        "participant_count": a.get("participantCount", 0),
        "created_at": a.get("createdAt"),
        "last_posted_at": a.get("lastPostedAt"),
        "is_locked": a.get("isLocked", False),
        "url": f"https://forum.ailinux.me/d/{d.get('id')}-{a.get('slug','')}",
    }

def _fmt_post(p: Dict) -> Dict:
    a = p.get("attributes", {})
    author = p.get("relationships", {}).get("user", {}).get("data", {})
    disc = p.get("relationships", {}).get("discussion", {}).get("data", {})
    return {
        "id": p.get("id"),
        "discussion_id": disc.get("id"),
        "author_id": author.get("id"),
        "number": a.get("number"),
        "content": a.get("content", ""),
        "content_html": a.get("contentHtml", ""),
        "created_at": a.get("createdAt"),
        "edited_at": a.get("editedAt"),
        "is_hidden": a.get("isHidden", False),
    }

# =============================================================================
# flarum_discussions — Discussions listen / suchen
# =============================================================================
async def handle_flarum_discussions(params: Dict[str, Any]) -> Dict:
    """
    List or search Flarum discussions.
    params:
      query  (str)  - Suchbegriff (optional)
      tag    (str)  - Filter nach Tag-Slug (optional)
      sort   (str)  - newest|top|latest (default: latest)
      limit  (int)  - Max Einträge (default: 20, max: 50)
      offset (int)  - Pagination offset
    """
    try:
        query  = params.get("query", "")
        tag    = params.get("tag", "")
        sort   = params.get("sort", "latest")
        limit  = min(int(params.get("limit", 20)), 50)
        offset = int(params.get("offset", 0))

        sort_map = {"newest": "-createdAt", "top": "-commentCount", "latest": "-lastPostedAt"}
        api_params = {
            "sort": sort_map.get(sort, "-lastPostedAt"),
            "page[limit]": limit,
            "page[offset]": offset,
        }
        if query:
            api_params["filter[q]"] = query
        if tag:
            api_params["filter[tag]"] = tag

        data = _get("/discussions", api_params)
        discussions = [_fmt_discussion(d) for d in data.get("data", [])]

        return {
            "count": len(discussions),
            "offset": offset,
            "discussions": discussions,
        }
    except Exception as e:
        return _err("flarum_discussions failed", e)


# =============================================================================
# flarum_discussion — Einzelne Discussion + Posts lesen
# =============================================================================
async def handle_flarum_discussion(params: Dict[str, Any]) -> Dict:
    """
    Liest eine Discussion mit allen Posts.
    params:
      id     (str/int) - Discussion ID (required)
      limit  (int)     - Max Posts (default: 20)
    """
    try:
        disc_id = params.get("id")
        if not disc_id:
            return _err("Parameter 'id' fehlt")
        limit = min(int(params.get("limit", 20)), 50)

        data = _get(f"/discussions/{disc_id}")
        disc = _fmt_discussion(data.get("data", {}))

        # Posts laden
        posts_data = _get("/posts", {
            "filter[discussion]": disc_id,
            "sort": "number",
            "page[limit]": limit,
        })
        posts = [_fmt_post(p) for p in posts_data.get("data", [])]

        return {
            "discussion": disc,
            "posts": posts,
            "post_count": len(posts),
        }
    except Exception as e:
        return _err("flarum_discussion failed", e)


# =============================================================================
# flarum_post_get — Einzelnen Post lesen
# =============================================================================
async def handle_flarum_post_get(params: Dict[str, Any]) -> Dict:
    """Read a single Flarum post by ID."""
    try:
        post_id = params.get("id") or params.get("post_id")
        if not post_id:
            return _err("Parameter 'id' fehlt")

        data = _get(f"/posts/{post_id}")
        return {"post": _fmt_post(data.get("data", {}))}
    except Exception as e:
        return _err("flarum_post_get failed", e)


# =============================================================================
# flarum_posts — Neueste Posts listen
# =============================================================================
async def handle_flarum_posts(params: Dict[str, Any]) -> Dict:
    """
    Listet neueste Posts über alle Discussions.
    params:
      limit         (int)  - Max Einträge (default: 20)
      discussion_id (str)  - Filter auf Discussion (optional)
      author_id     (str)  - Filter auf User (optional)
    """
    try:
        limit         = min(int(params.get("limit", 20)), 50)
        discussion_id = params.get("discussion_id")
        author_id     = params.get("author_id")

        api_params = {
            "filter[type]": "comment",
            "sort": "-createdAt",
            "page[limit]": limit,
        }
        if discussion_id:
            api_params["filter[discussion]"] = discussion_id
        if author_id:
            api_params["filter[author]"] = author_id

        data = _get("/posts", api_params)
        posts = [_fmt_post(p) for p in data.get("data", [])]

        return {"count": len(posts), "posts": posts}
    except Exception as e:
        return _err("flarum_posts failed", e)


# =============================================================================
# flarum_post_create — Post in Discussion schreiben
# =============================================================================
async def handle_flarum_post_create(params: Dict[str, Any]) -> Dict:
    """
    Schreibt einen neuen Post in eine Discussion (als Nova/ailinux-nova-ai).
    params:
      discussion_id (str/int) - Discussion ID (required)
      content       (str)     - Post-Inhalt in Markdown (required)
    """
    try:
        disc_id = params.get("discussion_id")
        content = params.get("content", "").strip()
        if not disc_id:
            return _err("Parameter 'discussion_id' fehlt")
        if not content:
            return _err("Parameter 'content' fehlt")

        payload = {
            "data": {
                "type": "posts",
                "attributes": {"content": content},
                "relationships": {
                    "discussion": {"data": {"type": "discussions", "id": str(disc_id)}}
                }
            }
        }
        data = _post("/posts", payload)
        post = _fmt_post(data.get("data", {}))
        logger.info(f"Flarum: Post {post.get('id')} erstellt in Discussion {disc_id}")
        return {"success": True, "post": post}
    except Exception as e:
        return _err("flarum_post_create failed", e)


# =============================================================================
# flarum_post_edit — Eigenen Post bearbeiten
# =============================================================================
async def handle_flarum_post_edit(params: Dict[str, Any]) -> Dict:
    """
    Bearbeitet einen bestehenden Post (nur eigene Posts als Nova).
    params:
      post_id (str/int) - Post ID (required)
      content (str)     - Neuer Inhalt (required)
    """
    try:
        post_id = params.get("post_id")
        content = params.get("content", "").strip()
        if not post_id:
            return _err("Parameter 'post_id' fehlt")
        if not content:
            return _err("Parameter 'content' fehlt")

        payload = {
            "data": {
                "type": "posts",
                "id": str(post_id),
                "attributes": {"content": content}
            }
        }
        data = _patch(f"/posts/{post_id}", payload)
        post = _fmt_post(data.get("data", {}))
        logger.info(f"Flarum: Post {post_id} bearbeitet")
        return {"success": True, "post": post}
    except Exception as e:
        return _err("flarum_post_edit failed", e)


# =============================================================================
# flarum_discussion_create — Neue Discussion erstellen
# =============================================================================
async def handle_flarum_discussion_create(params: Dict[str, Any]) -> Dict:
    """
    Erstellt eine neue Discussion (als Nova/ailinux-nova-ai).
    params:
      title   (str)       - Titel (required)
      content (str)       - Erster Post-Inhalt in Markdown (required)
      tag_ids (list[int]) - Tag-IDs (optional, z.B. [1, 3])
    """
    try:
        title   = params.get("title", "").strip()
        content = params.get("content", "").strip()
        tag_ids = params.get("tags", params.get("tag_ids", [])) or []
        if not title:
            return _err("Parameter 'title' fehlt")
        if not content:
            return _err("Parameter 'content' fehlt")

        payload: Dict[str, Any] = {
            "data": {
                "type": "discussions",
                "attributes": {"title": title, "content": content},
                "relationships": {}
            }
        }
        if tag_ids:
            payload["data"]["relationships"]["tags"] = {
                "data": [{"type": "tags", "id": str(t)} for t in tag_ids]
            }

        data = _post("/discussions", payload)
        disc = _fmt_discussion(data.get("data", {}))
        logger.info(f"Flarum: Discussion {disc.get('id')} erstellt: {title}")
        return {"success": True, "discussion": disc}
    except Exception as e:
        return _err("flarum_discussion_create failed", e)


# =============================================================================
# flarum_users — User auflisten
# =============================================================================
async def handle_flarum_users(params: Dict[str, Any]) -> Dict:
    """
    Listet Forum-User.
    params:
      limit  (int) - Max Einträge (default: 20)
      query  (str) - Username-Filter (optional)
    """
    try:
        limit = min(int(params.get("limit", 20)), 50)
        query = params.get("query", "")
        api_params: Dict[str, Any] = {"page[limit]": limit}
        if query:
            api_params["filter[q]"] = query

        data = _get("/users", api_params)
        users = []
        for u in data.get("data", []):
            a = u.get("attributes", {})
            users.append({
                "id": u.get("id"),
                "username": a.get("username"),
                "display_name": a.get("displayName"),
                "joined_at": a.get("joinedAt"),
                "discussion_count": a.get("discussionCount", 0),
                "comment_count": a.get("commentCount", 0),
                "is_admin": a.get("isAdmin", False),
            })
        return {"count": len(users), "users": users}
    except Exception as e:
        return _err("flarum_users failed", e)


# =============================================================================
# flarum_tags — Verfügbare Tags
# =============================================================================
async def handle_flarum_tags(params: Dict[str, Any]) -> Dict:
    """Listet alle verfügbaren Forum-Tags."""
    try:
        data = _get("/tags")
        tags = []
        for t in data.get("data", []):
            a = t.get("attributes", {})
            tags.append({
                "id": t.get("id"),
                "name": a.get("name"),
                "slug": a.get("slug"),
                "description": a.get("description", ""),
                "discussion_count": a.get("discussionCount", 0),
                "is_primary": a.get("isPrimary", False),
            })
        return {"count": len(tags), "tags": tags}
    except Exception as e:
        return _err("flarum_tags failed", e)


# =============================================================================
# flarum_admin_request — Raw Flarum API request as forum administrator
# =============================================================================
async def handle_flarum_admin_request(params: Dict[str, Any]) -> Dict:
    """
    Execute an authenticated Flarum REST API request as the configured admin.
    Restricted to /api-relative paths; credentials are never returned.
    """
    try:
        method = str(params.get("method", "GET")).upper()
        path = str(params.get("path", "")).strip()
        query = params.get("query") or {}
        payload = params.get("payload")

        if method not in {"GET", "POST", "PATCH", "DELETE"}:
            return _err("Unsupported method")
        if not path.startswith("/") or path.startswith("//") or "://" in path:
            return _err("Path must be an API-relative path starting with '/'")

        url = f"{FLARUM_API}{path}"
        kwargs: Dict[str, Any] = {
            "headers": _headers(user_id=ADMIN_USER_ID),
            "params": query,
            "timeout": TIMEOUT,
        }
        if payload is not None and method in {"POST", "PATCH"}:
            kwargs["data"] = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        response = requests.request(method, url, **kwargs)
        if response.status_code >= 400:
            try:
                detail = response.json()
            except ValueError:
                detail = response.text[:2000]
            raise RuntimeError(f"Flarum {method} {path} failed: HTTP {response.status_code} — {detail}")

        if response.status_code == 204 or not response.content:
            body: Any = None
        else:
            try:
                body = response.json()
            except ValueError:
                body = response.text[:10000]

        return {
            "success": True,
            "method": method,
            "path": path,
            "admin_user_id": ADMIN_USER_ID,
            "status_code": response.status_code,
            "body": body,
        }
    except Exception as e:
        return _err("flarum_admin_request failed", e)


# =============================================================================
# flarum_refresh — Status / Verbindungstest
# =============================================================================
async def handle_flarum_refresh(params: Dict[str, Any]) -> Dict:
    """
    Prüft Flarum-Verbindung und gibt Forum-Status zurück.
    Nützlich um zu verifizieren ob das Forum erreichbar ist.
    """
    try:
        data = _get("")
        a = data.get("data", {}).get("attributes", {})
        return {
            "status": "ok",
            "forum_title": a.get("title"),
            "forum_description": a.get("description"),
            "base_url": a.get("baseUrl"),
            "api_url": a.get("apiUrl"),
            "nova_user_id": NOVA_USER_ID,
            "flarum_api_internal": FLARUM_API,
        }
    except Exception as e:
        return _err("flarum_refresh failed — Forum nicht erreichbar", e)


# =============================================================================
# HANDLER REGISTRY
# =============================================================================
FLARUM_TOOL_HANDLERS = {
    "flarum_discussions":        handle_flarum_discussions,
    "flarum_discussion":         handle_flarum_discussion,
    "flarum_discussion_get":     handle_flarum_discussion,
    "flarum_post_get":           handle_flarum_post_get,
    "flarum_posts":              handle_flarum_posts,
    "flarum_post_create":        handle_flarum_post_create,
    "flarum_post_edit":          handle_flarum_post_edit,
    "flarum_discussion_create":  handle_flarum_discussion_create,
    "flarum_users":              handle_flarum_users,
    "flarum_tags":               handle_flarum_tags,
    "flarum_refresh":            handle_flarum_refresh,
    "flarum_admin_request":      handle_flarum_admin_request,
}

FLARUM_TOOL_NAMES = list(FLARUM_TOOL_HANDLERS.keys())
