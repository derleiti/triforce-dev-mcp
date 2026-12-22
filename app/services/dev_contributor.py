"""Restricted TriForce Dev MCP role: deny-by-default contributor access.

The owner/admin path is unchanged. Contributors authenticate through the same
OAuth resource, but every tool listing and execution path consults this
positive allowlist. File, code and git reads stay inside explicitly configured
project roots and never return secret files.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.utils.secret_paths import is_secret_path

logger = logging.getLogger("ailinux.mcp.contributor")

ROLE_OWNER = "owner"
ROLE_CONTRIBUTOR = "contributor"
KNOWN_ROLES = frozenset({ROLE_OWNER, ROLE_CONTRIBUTOR})

CONTRIBUTOR_TOOL_ALLOWLIST = frozenset({
    "wp_list_posts",
    "wp_list_drafts",
    "wp_create_draft",
    "wp_create_page",
    "wp_update_post",
    "code_read",
    "code_tree",
    "code_search",
    "code_grep",
    "file_read",
    "file_tree",
    "git",
    "search",
    "crawl",
    "chat",
    "models",
    "current_time",
})

FILE_TOOLS = frozenset({
    "code_read", "code_tree", "code_search", "code_grep", "file_read", "file_tree", "git",
})
GIT_READ_MODES = frozenset({"status", "diff", "log", "branch"})
GIT_MODE_ALIASES = {
    "git_status": "status",
    "git_diff": "diff",
    "git_log": "log",
    "git_branch": "branch",
}
GIT_WRITE_ALIASES = frozenset({"git_commit"})
DRAFT_STATUSES = frozenset({"draft", "pending", "auto-draft"})
CONTRIBUTOR_ROOTS_ENV = "TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS"

_TOOL_ALIASES = {
    "codebase_file": "code_read",
    "codebase.file": "code_read",
    "triforce_read": "code_read",
    "codebase_structure": "code_tree",
    "codebase.structure": "code_tree",
    "code_scout": "code_tree",
    "codebase_search": "code_search",
    "codebase.search": "code_search",
    "web_search": "search",
    "crawl_url": "crawl",
    "list_models": "models",
    "git_status": "git",
    "git_diff": "git",
    "git_log": "git",
    "git_branch": "git",
    "git_commit": "git",
}


def is_contributor_request(request) -> bool:
    state = getattr(request, "state", None) if request is not None else None
    return getattr(state, "mcp_auth_role", None) == ROLE_CONTRIBUTOR


def resolve_grant_role(stored_role: Any, live_role: str) -> Optional[str]:
    """Combine the role frozen at login with the live WordPress/Google check.

    A stored contributor grant never upgrades, even if the account is later
    promoted. Missing stored roles keep legacy owner grants working. Unknown
    stored values fail closed unless the live check still proves owner, so a
    mixed plugin/backend rollout cannot lock the owner out.
    """
    live = live_role if live_role in KNOWN_ROLES else None
    if live is None:
        return None
    if stored_role in (None, ""):
        return live
    if stored_role == ROLE_CONTRIBUTOR:
        return ROLE_CONTRIBUTOR
    if stored_role == ROLE_OWNER:
        return ROLE_OWNER if live == ROLE_OWNER else None
    if live == ROLE_OWNER:
        return ROLE_OWNER
    return None


def canonical_contributor_tool(name: Any) -> str:
    raw = str(name or "").strip()
    lowered = raw[9:] if raw.startswith("triforce_") else raw
    lowered = lowered.replace("-", "_")
    if lowered in CONTRIBUTOR_TOOL_ALLOWLIST or lowered in GIT_WRITE_ALIASES:
        return "git" if lowered in GIT_MODE_ALIASES or lowered in GIT_WRITE_ALIASES else lowered
    mapped = _TOOL_ALIASES.get(lowered) or _TOOL_ALIASES.get(lowered.replace(".", "_"))
    if mapped:
        return mapped
    try:
        from app.mcp.tool_registry_unified import resolve_tool_name_for_call
        from app.utils.tool_normalizer import resolve_alias_reverse

        resolved = resolve_tool_name_for_call(lowered)
        resolved = resolve_alias_reverse(resolved) if resolved else resolved
        resolved = str(resolved or lowered)
        if resolved in GIT_MODE_ALIASES or resolved in GIT_WRITE_ALIASES:
            return "git"
        return resolved
    except Exception:
        return lowered


def contributor_tool_allowed(name: Any, arguments: Optional[Dict[str, Any]] = None) -> bool:
    requested = str(name or "").strip()
    canonical = canonical_contributor_tool(requested)
    if requested in GIT_WRITE_ALIASES or canonical not in CONTRIBUTOR_TOOL_ALLOWLIST:
        return False
    args = arguments if isinstance(arguments, dict) else {}
    if canonical == "git":
        mode = str(args.get("mode") or GIT_MODE_ALIASES.get(requested) or "status").lower()
        if requested in GIT_MODE_ALIASES:
            mode = GIT_MODE_ALIASES[requested]
        return mode in GIT_READ_MODES
    if canonical == "wp_create_page":
        status = str(args.get("status") or "draft").lower()
        return status in {"", "draft"}
    if canonical == "wp_update_post":
        status = args.get("status")
        return status in (None, "", "draft")
    if canonical == "file_read":
        action = str(args.get("action") or "read").lower()
        return action in {"read", "list", "find", "size"}
    return True


def audit_contributor_tool(request, tool: str, result: str) -> None:
    state = getattr(request, "state", None) if request is not None else None
    user = str(getattr(state, "mcp_auth_user", "") or "-")
    role = str(getattr(state, "mcp_auth_role", "") or "-")
    logger.info(
        "contributor_tool user=%s role=%s tool=%s result=%s",
        user,
        role,
        tool or "-",
        result,
    )


def contributor_project_roots() -> Tuple[Path, ...]:
    raw = (os.environ.get(CONTRIBUTOR_ROOTS_ENV) or "").strip()
    if not raw:
        try:
            from app.config import get_settings

            raw = str(getattr(get_settings(), "triforce_contributor_project_roots", "") or "").strip()
        except Exception:
            raw = ""
    roots: List[Path] = []
    for item in raw.split(os.pathsep):
        item = item.strip()
        if not item:
            continue
        try:
            resolved = Path(item).expanduser().resolve()
        except (OSError, RuntimeError):
            logger.warning("Ignoring invalid contributor project root")
            continue
        if resolved.is_dir():
            roots.append(resolved)
    return tuple(roots)


def _is_relative_to(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _blocked_component(part: str) -> bool:
    lower = part.lower()
    if lower in {".git", ".ssh", ".gnupg", "secrets", "credentials"}:
        return True
    if lower in {".github", ".env.example"}:
        return False
    if lower == ".env" or lower.startswith(".env."):
        return True
    if part.startswith(".") and part not in {".", ".."}:
        return True
    return False


def resolve_contributor_path(
    path_value: Any,
    *,
    root_value: Any = None,
    must_exist: bool = True,
    allow_directory: bool = True,
) -> Path:
    """Resolve a contributor path inside configured roots, following symlinks."""
    roots = contributor_project_roots()
    if not roots:
        raise ValueError("Contributor project roots are not configured")
    if path_value in (None, ""):
        path_value = "."
    if not isinstance(path_value, str):
        raise ValueError("path is required")
    if "\x00" in path_value or "\0" in path_value:
        raise ValueError("invalid path")

    base = None
    if root_value not in (None, ""):
        if not isinstance(root_value, str) or "\x00" in root_value:
            raise ValueError("invalid root")
        root_candidate = Path(root_value).expanduser()
        if not root_candidate.is_absolute():
            root_candidate = roots[0] / root_candidate
        try:
            base = root_candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("root is not available") from exc
        if not any(_is_relative_to(base, root) for root in roots):
            raise ValueError("root is outside contributor project roots")
    elif len(roots) == 1:
        base = roots[0]

    candidate = Path(path_value).expanduser()
    if not candidate.is_absolute():
        if base is None:
            raise ValueError("path must be inside a configured contributor project root")
        candidate = base / candidate
    try:
        resolved = candidate.resolve(strict=must_exist)
    except FileNotFoundError as exc:
        raise ValueError("path not found") from exc
    except (OSError, RuntimeError) as exc:
        raise ValueError("invalid path") from exc

    if not any(_is_relative_to(resolved, root) for root in roots):
        raise ValueError("path is outside contributor project roots")
    if base is not None and resolved != base and base not in resolved.parents:
        raise ValueError("path is outside requested project root")

    for part in resolved.parts:
        if part in {"/", ""}:
            continue
        if _blocked_component(part):
            raise ValueError("path is blocked")
    exists = resolved.exists()
    if is_secret_path(resolved, word_patterns=(resolved.is_file() if exists else True)):
        raise ValueError("path is blocked")
    if not allow_directory and exists and not resolved.is_file():
        raise ValueError("path must be a file")
    return resolved


def _iter_safe_files(root: Path) -> Iterable[Path]:
    roots = contributor_project_roots()
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        kept_dirs = []
        for name in dirnames:
            child = current_path / name
            try:
                resolved = child.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if child.is_symlink() or not any(_is_relative_to(resolved, allowed) for allowed in roots):
                continue
            if _blocked_component(name) or is_secret_path(resolved, word_patterns=False):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            child = current_path / name
            try:
                resolved = child.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if child.is_symlink():
                continue
            if not any(_is_relative_to(resolved, allowed) for allowed in roots):
                continue
            if _blocked_component(name) or is_secret_path(resolved):
                continue
            if resolved.is_file():
                yield resolved


def _read_text_file(path: Path, start_line: Any = None, end_line: Any = None) -> Dict[str, Any]:
    if path.stat().st_size > 500_000:
        raise ValueError("File too large (max 500KB)")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError("File is not valid UTF-8 text") from exc
    start = max(1, int(start_line or 1))
    end = min(len(lines), int(end_line or len(lines) or 1))
    if lines and end < start:
        raise ValueError("end_line must be >= start_line")
    content = "\n".join(f"{number}: {lines[number - 1]}" for number in range(start, min(end, len(lines)) + 1))
    return {
        "path": str(path),
        "content": content,
        "size": path.stat().st_size,
        "lines": len(lines),
        "start_line": start,
        "end_line": end,
    }


def _tree(path: Path, depth: int, max_entries: int) -> Dict[str, Any]:
    entries: List[Dict[str, Any]] = []
    roots = contributor_project_roots()

    def walk(current: Path, remaining: int) -> None:
        if len(entries) >= max_entries or remaining < 0:
            return
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            return
        for child in children:
            if len(entries) >= max_entries:
                return
            try:
                resolved = child.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if child.is_symlink():
                continue
            if not any(_is_relative_to(resolved, root) for root in roots):
                continue
            if _blocked_component(child.name) or is_secret_path(
                resolved, word_patterns=resolved.is_file()
            ):
                continue
            entries.append({
                "path": str(resolved),
                "name": child.name,
                "type": "dir" if resolved.is_dir() else "file",
            })
            if resolved.is_dir() and remaining > 0:
                walk(resolved, remaining - 1)

    if path.is_file():
        entries.append({"path": str(path), "name": path.name, "type": "file"})
    else:
        walk(path, max(0, depth))
    return {"path": str(path), "entries": entries, "count": len(entries)}


def _search(
    path: Path,
    query: str,
    *,
    regex: bool,
    glob: str,
    max_results: int,
    case_sensitive: bool,
) -> Dict[str, Any]:
    flags = 0 if case_sensitive else re.IGNORECASE
    expression = query if regex else re.escape(query)
    try:
        pattern = re.compile(expression, flags)
    except re.error as exc:
        raise ValueError("Invalid regex") from exc
    files = [path] if path.is_file() else list(_iter_safe_files(path))
    results = []
    for source in files:
        if glob and glob != "*" and not Path(source.name).match(glob):
            continue
        try:
            if source.stat().st_size > 2_000_000:
                continue
            lines = source.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for index, line in enumerate(lines, start=1):
            if not pattern.search(line):
                continue
            results.append({"file": str(source), "line": index, "match": line.strip()})
            if len(results) >= max_results:
                return {"query": query, "results": results, "count": len(results), "truncated": True}
    return {"query": query, "results": results, "count": len(results), "truncated": False}


def _git_repo(arguments: Dict[str, Any]) -> Path:
    path_value = arguments.get("path") or arguments.get("root") or "."
    repo = resolve_contributor_path(path_value, root_value=arguments.get("root"), allow_directory=True)
    if repo.is_file():
        repo = repo.parent
    roots = contributor_project_roots()
    probe = repo
    while True:
        if (probe / ".git").exists():
            return probe
        if probe.parent == probe:
            break
        if not any(_is_relative_to(probe.parent, root) or probe.parent == root for root in roots):
            break
        probe = probe.parent
    raise ValueError("git path is not a repository inside contributor roots")


def _redact_git_output(output: str) -> str:
    kept = []
    skipping = False
    for line in (output or "").splitlines():
        lowered = line.lower()
        if line.startswith("diff --git "):
            skipping = any(
                token in lowered
                for token in ("/.env", "a/.env", "b/.env", ".pem", "credentials", "id_rsa", "id_ed25519", ".git/")
            )
        if skipping:
            continue
        if any(marker in lowered for marker in ("/.git/config", "wp-config.php")):
            continue
        kept.append(line)
    return "\n".join(kept)


def _run_git(repo: Path, args: Sequence[str]) -> Dict[str, Any]:
    command = ["git", "-C", str(repo), *args]
    try:
        completed = subprocess.run(
            command,
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "git timed out", "output": ""}
    output = completed.stdout or completed.stderr
    return {
        "success": completed.returncode == 0,
        "exit_code": completed.returncode,
        "output": _redact_git_output(output),
    }


_DIFF_EXCLUDES = [
    ".",
    ":(exclude,glob)**/.env",
    ":(exclude,glob)**/.env.*",
    ":(exclude,glob)**/*.pem",
    ":(exclude,glob)**/*.key",
    ":(exclude,glob)**/credentials*",
    ":(exclude,glob)**/.git/**",
]


def contributor_git(arguments: Dict[str, Any], requested_name: str) -> Dict[str, Any]:
    mode = str(arguments.get("mode") or GIT_MODE_ALIASES.get(requested_name) or "status").lower()
    if requested_name in GIT_MODE_ALIASES:
        mode = GIT_MODE_ALIASES[requested_name]
    if mode not in GIT_READ_MODES:
        raise PermissionError("git mode is not allowed for contributors")
    repo = _git_repo(arguments)
    if mode == "status":
        result = _run_git(repo, ["status", "--short", "--branch"])
    elif mode == "branch":
        result = _run_git(repo, ["branch", "-a"])
    elif mode == "log":
        result = _run_git(repo, ["log", "--oneline", "-20", "--", *_DIFF_EXCLUDES])
    else:
        result = _run_git(repo, ["diff", "--", *_DIFF_EXCLUDES])
    result["mode"] = mode
    result["path"] = str(repo)
    return result


async def execute_contributor_tool(
    name: str,
    arguments: Dict[str, Any],
    request,
) -> Optional[Dict[str, Any]]:
    """Run contributor-only sandboxed handlers. Return None to use the normal handler."""
    canonical = canonical_contributor_tool(name)
    args = arguments if isinstance(arguments, dict) else {}
    if canonical in {"code_read", "file_read"}:
        action = str(args.get("action") or "read").lower()
        target = resolve_contributor_path(
            args.get("path"),
            root_value=args.get("root"),
            allow_directory=action in {"list", "find", "size"},
        )
        if canonical == "file_read" and action == "list":
            return _tree(target, 1, 200)
        if canonical == "file_read" and action == "find":
            pattern = str(args.get("pattern") or "*")
            files = [str(path) for path in _iter_safe_files(target if target.is_dir() else target.parent) if path.match(pattern) or Path(path.name).match(pattern)]
            return {"action": action, "path": str(target), "files": files[:50]}
        if canonical == "file_read" and action == "size":
            size = target.stat().st_size if target.is_file() else sum(p.stat().st_size for p in _iter_safe_files(target))
            return {"action": action, "path": str(target), "size": size}
        if not target.is_file():
            raise ValueError("path must be a file")
        return _read_text_file(target, args.get("start_line"), args.get("end_line"))
    if canonical in {"code_tree", "file_tree"}:
        target = resolve_contributor_path(args.get("path") or ".", root_value=args.get("root"))
        depth = max(1, min(8, int(args.get("depth") or args.get("max_depth") or 3)))
        max_entries = max(1, min(1000, int(args.get("max_entries") or 200)))
        return _tree(target, depth, max_entries)
    if canonical in {"code_search", "code_grep"}:
        query = args.get("query") or args.get("pattern")
        if not isinstance(query, str) or not query:
            raise ValueError("query is required")
        target = resolve_contributor_path(args.get("path") or ".", root_value=args.get("root"))
        return _search(
            target,
            query,
            regex=bool(args.get("regex", canonical == "code_grep")),
            glob=str(args.get("file_pattern") or args.get("glob") or "*"),
            max_results=max(1, min(int(args.get("max_results") or 50), 100)),
            case_sensitive=bool(args.get("case_sensitive")),
        )
    if canonical == "git":
        return contributor_git(args, str(name))
    if canonical == "wp_create_page":
        from app.mcp.handlers_wordpress import handle_wp_create_page

        payload = dict(args)
        payload["status"] = "draft"
        raw = await handle_wp_create_page(payload)
        return json_maybe(raw)
    if canonical == "wp_update_post":
        return await _contributor_update_draft(args)
    return None


def json_maybe(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            import json

            return json.loads(raw)
        except ValueError:
            return {"result": raw}
    return raw


async def _contributor_update_draft(arguments: Dict[str, Any]) -> Dict[str, Any]:
    from app.mcp.handlers_wordpress import _wp_api, handle_wp_update_post

    post_id = arguments.get("post_id")
    if not post_id:
        raise ValueError("post_id required")
    current = await _wp_api("GET", f"posts/{int(post_id)}?context=edit")
    if not isinstance(current, dict) or current.get("id") is None:
        current = await _wp_api("GET", f"pages/{int(post_id)}?context=edit")
    status = ""
    if isinstance(current, dict):
        status = str(current.get("status") or "")
    if status not in DRAFT_STATUSES:
        raise PermissionError("contributors may only update draft posts or pages")
    payload = {
        key: arguments[key]
        for key in ("post_id", "title", "content", "excerpt")
        if key in arguments
    }
    payload["status"] = "draft"
    if isinstance(current, dict) and current.get("type") == "page":
        data = {key: payload[key] for key in ("title", "content", "excerpt", "status") if key in payload}
        result = await _wp_api("POST", f"pages/{int(post_id)}", data)
        if isinstance(result, dict) and "id" in result:
            return {"success": True, "page_id": result["id"], "status": result.get("status"), "link": result.get("link")}
        return {"success": False, "error": "page update failed"}
    raw = await handle_wp_update_post(payload)
    parsed = json_maybe(raw)
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def filter_contributor_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    filtered = []
    seen = set()
    for tool in tools:
        name = str(tool.get("name") or "")
        canonical = canonical_contributor_tool(name)
        if canonical not in CONTRIBUTOR_TOOL_ALLOWLIST or canonical in seen:
            continue
        if not contributor_tool_allowed(canonical, {}):
            continue
        cloned = dict(tool)
        cloned["name"] = canonical
        filtered.append(cloned)
        seen.add(canonical)
    return filtered
