"""Restricted TriForce Dev MCP role: deny-by-default admin access.

Superadmin (owner) access is unchanged. The admin role authenticates through
the same OAuth resource, but every tool listing and execution path consults
this positive allowlist. File, code and git access stays inside explicitly
configured project roots and never returns secret files. Direct or indirect
access to zombie-pc stays superadmin-only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.utils.secret_paths import is_secret_path

logger = logging.getLogger("ailinux.mcp.contributor")

ROLE_OWNER = "superadmin"
ROLE_CONTRIBUTOR = "admin"
ROLE_OWNER_ALIASES = frozenset({"superadmin", "owner"})
ROLE_ADMIN_ALIASES = frozenset({"admin", "contributor"})
KNOWN_ROLES = frozenset({ROLE_OWNER, ROLE_CONTRIBUTOR})

CONTRIBUTOR_TOOL_ALLOWLIST = frozenset({
    "code_read",
    "code_tree",
    "code_search",
    "code_grep",
    "code_edit",
    "file_read",
    "file_tree",
    "file_ops",
    "file_edit",
    "directory_create",
    "git",
    "search",
    "crawl",
    "chat",
    "models",
    "current_time",
    "status",
    "log_viewer",
    "mcp_analytics",
    "feature_experience_store",
    "future_labs_review",
    "group_chat_list",
    "group_chat_read",
    "group_chat_message",
    "group_chat_create",
    "cloudflare_dns_list",
    "cloudflare_dns_get",
    "mail_inbox",
    "mail_read",
    "mail_mark_seen",
})
ADMIN_TOOL_PREFIXES = (
    "wp_",
    "flarum_",
    "bug_report",
    "browser_",
    "memory_",
    "notify_",
    "workspace_",
    "mercatai_",
)
ADMIN_TOOL_DENY = frozenset({"mercatai_agent"})

FILE_TOOLS = frozenset({
    "code_read", "code_tree", "code_search", "code_grep", "code_edit",
    "file_read", "file_tree", "file_ops", "file_edit", "directory_create", "git",
    "log_viewer", "browser_navigate", "browser_click", "browser_type",
    "browser_screenshot", "browser_close", "browser_search",
})
GIT_READ_MODES = frozenset({"status", "diff", "log", "branch"})
GIT_WRITE_MODES = frozenset({"add", "commit", "branch"})
GIT_MODE_ALIASES = {
    "git_status": "status",
    "git_diff": "diff",
    "git_log": "log",
    "git_branch": "branch",
    "git_commit": "commit",
}
GIT_WRITE_ALIASES = frozenset({"git_commit"})
DRAFT_STATUSES = frozenset({"draft", "pending", "auto-draft"})
CONTRIBUTOR_ROOTS_ENV = "TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS"
SEARCH_TIMEOUT_SECONDS = 2.0
SEARCH_MAX_FILES = 400
SEARCH_MAX_BYTES = 8_000_000
SEARCH_MAX_QUERY = 200
SEARCH_MAX_LINE = 4_000
WALK_TIMEOUT_SECONDS = 3.0
GIT_TIMEOUT_SECONDS = 15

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
    "wp_list_drafts": "wp_list_drafts",
    "wp_publish_post": "wp_publish_post",
    "browser_search": "browser_search",
}


def normalize_role(role: Any) -> Optional[str]:
    """Map legacy owner/contributor strings onto superadmin/admin."""
    value = str(role or "").strip().lower()
    if value in ROLE_OWNER_ALIASES:
        return ROLE_OWNER
    if value in ROLE_ADMIN_ALIASES:
        return ROLE_CONTRIBUTOR
    return None


def is_admin_role(role: Any) -> bool:
    return normalize_role(role) == ROLE_CONTRIBUTOR


def is_superadmin_role(role: Any) -> bool:
    return normalize_role(role) == ROLE_OWNER


def is_contributor_request(request) -> bool:
    state = getattr(request, "state", None) if request is not None else None
    return is_admin_role(getattr(state, "mcp_auth_role", None))


def resolve_grant_role(stored_role: Any, live_role: str) -> Optional[str]:
    """Combine the role frozen at login with the live WordPress/Google check.

    A stored admin grant never upgrades, even if the account is later
    promoted. Missing stored roles keep legacy owner grants working. Unknown
    stored values fail closed unless the live check still proves superadmin, so
    a mixed plugin/backend rollout cannot lock the owner out.
    """
    live = normalize_role(live_role)
    if live is None:
        return None
    if stored_role in (None, ""):
        return live
    stored = normalize_role(stored_role)
    if stored == ROLE_CONTRIBUTOR:
        return ROLE_CONTRIBUTOR
    if stored == ROLE_OWNER:
        return ROLE_OWNER if live == ROLE_OWNER else None
    if live == ROLE_OWNER:
        return ROLE_OWNER
    return None


def _admin_tool_name_allowed(name: str) -> bool:
    if not name or name in ADMIN_TOOL_DENY:
        return False
    if name in CONTRIBUTOR_TOOL_ALLOWLIST or name in GIT_MODE_ALIASES or name in GIT_WRITE_ALIASES:
        return True
    return any(name.startswith(prefix) for prefix in ADMIN_TOOL_PREFIXES)


def canonical_contributor_tool(name: Any) -> str:
    raw = str(name or "").strip()
    lowered = raw[9:] if raw.startswith("triforce_") else raw
    lowered = lowered.replace("-", "_")
    if lowered in GIT_MODE_ALIASES or lowered in GIT_WRITE_ALIASES:
        return "git"
    if _admin_tool_name_allowed(lowered):
        return lowered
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
    if not _admin_tool_name_allowed(canonical):
        return False
    args = arguments if isinstance(arguments, dict) else {}
    if canonical == "git":
        mode = str(args.get("mode") or GIT_MODE_ALIASES.get(requested) or "status").lower()
        if requested in GIT_MODE_ALIASES:
            mode = GIT_MODE_ALIASES[requested]
        return mode in GIT_READ_MODES or mode in GIT_WRITE_MODES
    if canonical == "file_read":
        action = str(args.get("action") or "read").lower()
        return action in {"read", "list", "find", "size"}
    if canonical == "file_ops":
        action = str(args.get("action") or "read").lower()
        return action in {"read", "list", "find", "size", "write", "append"}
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


# Contributor-only copies of credential files. The shared owner/guest denylist
# stays unchanged; this policy is applied on every contributor read path.
_CONTRIBUTOR_PLACEHOLDER_NAMES = frozenset({
    ".env.example", ".env.sample", ".env.template",
    "wp-config-sample.php", "wp-config.php.example", "wp-config.php.sample",
    "config.example.php", "config.sample.php", "config.php.example", "config.php.sample",
})
_CONTRIBUTOR_COPY_SUFFIXES = (
    ".tar.gz", ".tar.bz2", ".tar.xz",
    ".bak", ".backup", ".old", ".orig", ".save", ".swp", ".swo", ".tmp", ".temp", ".bk",
    ".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".7z", ".rar",
)
_CONTRIBUTOR_CONFIG_NAMES = frozenset({
    "wp-config.php", "config.php", "config.inc.php", "configuration.php",
    "settings.php", "local-config.php", "database.php", "db.php", "db-config.php",
    "env", "env.txt", "env.local", "dotenv",
    "users.json", "lemonsqueezy.php", "postfix-accounts.cf", "debug.log",
})
_CONTRIBUTOR_DB_SUFFIXES = frozenset({
    ".sqlite", ".sqlite3", ".db", ".db3", ".mdb", ".sqlitedb", ".dump",
})
_CONTRIBUTOR_SQL_DUMP_NAMES = frozenset({
    "db.sql", "database.sql", "dump.sql", "backup.sql", "wordpress.sql",
    "mysql.sql", "db_backup.sql", "db-backup.sql",
})
_CONTRIBUTOR_BLOCKED_DIRS = frozenset({
    "backup", "backups", "backup-db", "db-backup", "db_backup",
    "updraft", "ai1wm-backups", "wpvividbackups",
})


def _strip_contributor_copy_name(name: str) -> str:
    stripped = name.casefold()
    changed = True
    while stripped and changed:
        changed = False
        if stripped.startswith("#") and stripped.endswith("#") and len(stripped) > 2:
            stripped = stripped[1:-1]
            changed = True
            continue
        if stripped.endswith("~"):
            stripped = stripped[:-1]
            changed = True
            continue
        for suffix in _CONTRIBUTOR_COPY_SUFFIXES:
            if stripped.endswith(suffix) and len(stripped) > len(suffix):
                stripped = stripped[: -len(suffix)]
                changed = True
                break
    return stripped


def _is_example_env_name(name: str) -> bool:
    lower = name.casefold()
    return lower in {".env.example", ".env.sample", ".env.template"} or lower.endswith(
        (".env.example", ".env.sample", ".env.template")
    )


def _is_env_secret_name(name: str) -> bool:
    lower = name.casefold()
    if _is_example_env_name(lower):
        return False
    return lower == ".env" or lower.endswith(".env") or ".env." in lower


def _contributor_name_blocked(name: str) -> bool:
    lower = name.casefold()
    if lower in _CONTRIBUTOR_PLACEHOLDER_NAMES or _is_example_env_name(lower):
        return False
    stripped = _strip_contributor_copy_name(lower)
    if stripped in _CONTRIBUTOR_PLACEHOLDER_NAMES:
        return False
    if lower in _CONTRIBUTOR_CONFIG_NAMES or stripped in _CONTRIBUTOR_CONFIG_NAMES:
        return True
    if "wp-config" in lower or "wp-config" in stripped or "wpconfig" in lower or "wpconfig" in stripped:
        return True
    if _is_env_secret_name(lower) or _is_env_secret_name(stripped):
        return True
    if Path(lower).suffix in _CONTRIBUTOR_DB_SUFFIXES or Path(stripped).suffix in _CONTRIBUTOR_DB_SUFFIXES:
        return True
    if lower.endswith((".sql.gz", ".sql.bz2", ".sql.zip", ".sql.xz", ".sql.bak")):
        return True
    sql_name = stripped if stripped.endswith(".sql") else lower
    if sql_name.endswith(".sql"):
        stem = Path(sql_name).stem
        if sql_name in _CONTRIBUTOR_SQL_DUMP_NAMES or any(
            token in stem for token in ("dump", "backup", "export")
        ):
            return True
    if lower in {"env.txt", "environment.txt"} or stripped in {"env", "env.txt", "dotenv"}:
        return True
    if lower.endswith(_CONTRIBUTOR_COPY_SUFFIXES):
        return True
    return False


def contributor_path_blocked(path: Any, *, directory: bool = False) -> bool:
    """Return True when a contributor must not read or list this path.

    The check is name-based and case-insensitive. It covers the shared secret
    denylist plus backup, editor-swap, archive and database-dump copies.
    """
    try:
        parts = [part for part in Path(str(path)).parts if part not in ("/", "")]
    except Exception:
        return True
    if not parts:
        return True
    for part in parts:
        if _blocked_component(part) or part.casefold() in _CONTRIBUTOR_BLOCKED_DIRS:
            return True
    name = parts[-1]
    if name.casefold() in _CONTRIBUTOR_PLACEHOLDER_NAMES or _is_example_env_name(name):
        return is_secret_path(path, word_patterns=not directory)
    if _contributor_name_blocked(name):
        return True
    stripped = _strip_contributor_copy_name(name)
    if stripped and stripped != name.casefold():
        stripped_path = str(Path(str(path)).with_name(stripped))
        if is_secret_path(stripped_path, word_patterns=not directory):
            return True
    return is_secret_path(path, word_patterns=not directory)


def _checked_user_path(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{field} is required")
    if "\x00" in raw or "\0" in raw or any(ord(char) < 32 for char in raw):
        raise ValueError(f"invalid {field}")
    return raw


def _root_prefix(root: Path) -> str:
    root_s = os.path.realpath(str(root))
    return root_s if root_s.endswith(os.sep) else root_s + os.sep


def _matched_contributor_root(safe: str, roots: Tuple[Path, ...]) -> str:
    """Return the configured root that contains ``safe``, or raise."""
    for root in roots:
        root_real = os.path.realpath(str(root))
        if safe == root_real or safe.startswith(_root_prefix(root)):
            return root_real
    raise ValueError("path is outside contributor project roots")


def _contained_normpath(raw: str, roots: Tuple[Path, ...], base: Optional[Path]) -> str:
    """Return a normalized path that stays inside configured roots.

    ``normpath`` plus a root-prefix check is the sanitizer used before any
    filesystem access, including ``Path()`` construction.
    """
    expanded = os.path.expanduser(raw)
    normalized = os.path.normpath(expanded)
    if ".." in Path(normalized).parts:
        raise ValueError("invalid path")
    candidates: List[str] = []
    if os.path.isabs(normalized):
        candidates.append(normalized)
    else:
        bases = (base,) if base is not None else roots
        for root in bases:
            candidates.append(os.path.normpath(os.path.join(str(root), normalized)))
    for candidate in candidates:
        for root in roots:
            root_s = os.path.normpath(str(root))
            if candidate == root_s or candidate.startswith(_root_prefix(root)):
                return candidate
    raise ValueError("path is outside contributor project roots")


def _find_git_repo(path: Path) -> Path:
    current = Path(os.path.realpath(os.fspath(path)))
    if not current.is_dir():
        current = current.parent
    while True:
        if (current / ".git").exists():
            return current
        if current.parent == current:
            raise ValueError("contributor path is not inside a git repository")
        current = current.parent


def _repo_relative(repo: Path, path: Path) -> str:
    relative = os.path.relpath(os.path.realpath(os.fspath(path)), os.path.realpath(os.fspath(repo)))
    relative = relative.replace(os.sep, "/")
    if relative in {".", ""} or relative.startswith("../") or relative == "..":
        raise ValueError("path is outside contributor project roots")
    return relative


def _head_tree_entries(repo: Path) -> Dict[str, Tuple[str, str, str]]:
    """Return HEAD entries keyed by path. Git is invoked with constant arguments only."""
    listing = _run_git(repo, ["ls-tree", "-r", "-z", "HEAD"], text=False)
    entries: Dict[str, Tuple[str, str, str]] = {}
    if not listing.get("success"):
        return entries
    raw = listing.get("raw") or b""
    for item in raw.split(b"\0"):
        if not item or b"\t" not in item:
            continue
        meta, name = item.split(b"\t", 1)
        parts = meta.decode("utf-8", "surrogateescape").split(" ")
        if len(parts) != 3:
            continue
        mode, kind, blob = parts
        entries[name.decode("utf-8", "surrogateescape")] = (mode, kind, blob)
    return entries


def _head_mode(repo: Path, relative: str) -> str:
    entry = _head_tree_entries(repo).get(relative)
    return entry[0] if entry else ""


def _working_tree_replaced(path: Path) -> bool:
    if not os.path.lexists(path):
        return True
    return os.path.islink(path) or not os.path.isfile(path)


_GIT_LIST_CACHE: Dict[str, Tuple[float, frozenset, frozenset]] = {}


def _split_nul_paths(raw: Any) -> frozenset:
    if not isinstance(raw, (bytes, bytearray)):
        raw = str(raw or "").encode("utf-8", "surrogateescape")
    names = []
    for item in raw.split(b"\0"):
        if item:
            names.append(item.decode("utf-8", "surrogateescape"))
    return frozenset(names)


def _git_file_sets(repo: Path) -> Tuple[frozenset, frozenset]:
    """Return tracked and untracked non-ignored paths with two git calls."""
    key = os.path.realpath(str(repo))
    cached = _GIT_LIST_CACHE.get(key)
    now = time.monotonic()
    if cached and now - cached[0] < 1.0:
        return cached[1], cached[2]
    tracked_listing = _run_git(repo, ["ls-files", "-z", "-c"], text=False)
    other_listing = _run_git(repo, ["ls-files", "-z", "-o", "--exclude-standard"], text=False)
    tracked = _split_nul_paths(tracked_listing.get("raw") if tracked_listing.get("success") else b"")
    untracked = _split_nul_paths(other_listing.get("raw") if other_listing.get("success") else b"")
    _GIT_LIST_CACHE[key] = (now, tracked, untracked)
    return tracked, untracked


def _admin_visible_relative(repo: Path, relative: str) -> bool:
    if not relative or contributor_path_blocked(relative):
        return False
    tracked, untracked = _git_file_sets(repo)
    return relative in tracked or relative in untracked


def _committed_regular_file(path: Path) -> bool:
    """True when the admin role may read this working-tree file."""
    try:
        if contributor_path_blocked(path):
            return False
        if _working_tree_replaced(path):
            return False
        repo = _find_git_repo(path)
        relative = _repo_relative(repo, path)
        if not _admin_visible_relative(repo, relative):
            return False
        return True
    except (OSError, ValueError):
        return False


def _directory_has_committed_file(path: Path) -> bool:
    prefix = os.path.realpath(os.fspath(path))
    repos = []
    try:
        repos.append(_find_git_repo(path))
    except ValueError:
        pass
    if not repos:
        try:
            for child in path.iterdir():
                if child.is_dir() and not child.is_symlink() and (child / ".git").exists():
                    repos.append(child)
        except OSError:
            return False
    for repo in repos:
        tracked, untracked = _git_file_sets(repo)
        for name in tracked | untracked:
            if contributor_path_blocked(name):
                continue
            candidate = repo / name
            candidate_real = os.path.realpath(os.fspath(candidate))
            if candidate_real == prefix or candidate_real.startswith(prefix + os.sep):
                if os.path.isfile(candidate_real) and not os.path.islink(candidate):
                    return True
    return False


def _require_contributor_git_visibility(path: Path, *, expect_file: bool) -> None:
    if expect_file:
        if not _committed_regular_file(path):
            raise ValueError("path is not a committed regular file")
        return
    if not _directory_has_committed_file(path):
        raise ValueError("contributor path is not inside a git repository")


def _read_committed_bytes(path: Path) -> bytes:
    """Read the working-tree bytes of a visible admin file.

    Tracked files return the current working tree so an admin can edit and
    re-read. Ignored files stay hidden. The open happens only after realpath
    containment in this function.
    """
    safe = os.path.realpath(os.fspath(path))
    matched = _matched_contributor_root(safe, contributor_project_roots())
    if not safe.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe != matched and not safe.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    if not _committed_regular_file(Path(safe)):
        raise ValueError("path is not a visible project file")
    with open(safe, "rb") as handle:
        return handle.read()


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
    path_value = _checked_user_path(path_value, field="path")

    base = None
    if root_value not in (None, ""):
        root_value = _checked_user_path(root_value, field="root")
        contained_root = _contained_normpath(root_value, roots, roots[0] if len(roots) == 1 else None)
        safe_root = os.path.realpath(contained_root)
        matched_root = _matched_contributor_root(safe_root, roots)
        if not safe_root.startswith(matched_root):
            raise ValueError("root is outside contributor project roots")
        if (
            matched_root != os.sep
            and safe_root != matched_root
            and not safe_root.startswith(matched_root + os.sep)
        ):
            raise ValueError("root is outside contributor project roots")
        if not os.path.exists(safe_root):
            raise ValueError("root is not available")
        base = Path(safe_root)
    elif len(roots) == 1:
        base = roots[0]

    contained = _contained_normpath(path_value, roots, base)
    safe = os.path.realpath(contained)
    matched = _matched_contributor_root(safe, roots)
    # SafeAccessCheck only sanitizes the true branch of startswith, and only
    # after normalization. Keep both checks in this function before any sink.
    if not safe.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe != matched and not safe.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    if must_exist and not os.path.exists(safe):
        raise ValueError("path not found")
    resolved = Path(safe)

    if base is not None:
        base_real = os.path.realpath(str(base))
        if safe != base_real and not safe.startswith(base_real + os.sep):
            raise ValueError("path is outside requested project root")

    exists = os.path.exists(safe)
    if contributor_path_blocked(safe, directory=exists and os.path.isdir(safe)):
        raise ValueError("path is blocked")
    if not allow_directory and exists and not os.path.isfile(safe):
        raise ValueError("path must be a file")
    _require_contributor_git_visibility(Path(safe), expect_file=not allow_directory or (exists and os.path.isfile(safe)))
    return resolved


def _visible_files_under(root: Path) -> List[Path]:
    """List visible files from git indexes instead of a per-file git check."""
    roots = contributor_project_roots()
    safe_root = os.path.realpath(os.fspath(root))
    matched = _matched_contributor_root(safe_root, roots)
    if not safe_root.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe_root != matched and not safe_root.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    found: List[Path] = []
    repos: List[Path] = []
    try:
        repos.append(_find_git_repo(Path(safe_root)))
    except ValueError:
        for current, dirnames, _filenames in os.walk(safe_root, followlinks=False):
            dirnames[:] = [name for name in dirnames if name != ".git" and not (Path(current) / name).is_symlink()]
            if (Path(current) / ".git").exists():
                repos.append(Path(current))
    seen = set()
    for repo in repos:
        tracked, untracked = _git_file_sets(repo)
        for name in sorted(tracked | untracked):
            if contributor_path_blocked(name):
                continue
            candidate = repo / name
            try:
                resolved = os.path.realpath(os.fspath(candidate))
            except OSError:
                continue
            if resolved in seen:
                continue
            if resolved != safe_root and not resolved.startswith(safe_root + os.sep):
                continue
            if not any(_is_relative_to(Path(resolved), allowed) or Path(resolved) == allowed for allowed in roots):
                continue
            if os.path.islink(candidate) or not os.path.isfile(resolved):
                continue
            seen.add(resolved)
            found.append(Path(resolved))
    return found


def _iter_safe_files(root: Path) -> Iterable[Path]:
    roots = contributor_project_roots()
    safe_root = os.path.realpath(os.fspath(root))
    matched = _matched_contributor_root(safe_root, roots)
    if not safe_root.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe_root != matched and not safe_root.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    for current, dirnames, filenames in os.walk(safe_root, followlinks=False):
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
            if contributor_path_blocked(resolved, directory=True):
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
            if contributor_path_blocked(resolved):
                continue
            if resolved.is_file() and _committed_regular_file(resolved):
                yield resolved


def _read_text_file(path: Path, start_line: Any = None, end_line: Any = None) -> Dict[str, Any]:
    safe = os.path.realpath(os.fspath(path))
    matched = _matched_contributor_root(safe, contributor_project_roots())
    if not safe.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe != matched and not safe.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    path = Path(safe)
    raw = _read_committed_bytes(path)
    if len(raw) > 500_000:
        raise ValueError("File too large (max 500KB)")
    try:
        lines = raw.decode("utf-8").splitlines()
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
        "size": len(raw),
        "lines": len(lines),
        "start_line": start,
        "end_line": end,
    }


def _tree(path: Path, depth: int, max_entries: int) -> Dict[str, Any]:
    entries: List[Dict[str, Any]] = []
    roots = contributor_project_roots()
    safe = os.path.realpath(os.fspath(path))
    matched = _matched_contributor_root(safe, roots)
    if not safe.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe != matched and not safe.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    path = Path(safe)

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
            if contributor_path_blocked(resolved, directory=resolved.is_dir()):
                continue
            if resolved.is_file() and not _committed_regular_file(resolved):
                continue
            if resolved.is_dir() and not _directory_has_committed_file(resolved):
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
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    if not isinstance(query, str) or not query or len(query) > SEARCH_MAX_QUERY:
        raise ValueError("Invalid search query")
    flags = 0 if case_sensitive else re.IGNORECASE
    expression = query if regex else re.escape(query)
    try:
        pattern = re.compile(expression, flags)
    except re.error as exc:
        raise ValueError("Invalid regex") from exc
    stop_at = deadline if deadline is not None else time.monotonic() + SEARCH_TIMEOUT_SECONDS
    safe = os.path.realpath(os.fspath(path))
    matched = _matched_contributor_root(safe, contributor_project_roots())
    if not safe.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe != matched and not safe.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    path = Path(safe)
    files = [path] if path.is_file() else list(_visible_files_under(path))
    results = []
    scanned_files = 0
    scanned_bytes = 0
    truncated = False
    for source in files:
        if time.monotonic() >= stop_at or scanned_files >= SEARCH_MAX_FILES or scanned_bytes >= SEARCH_MAX_BYTES:
            truncated = True
            break
        if glob and glob != "*" and not Path(source.name).match(glob):
            continue
        try:
            raw = _read_committed_bytes(source)
            size = len(raw)
            if size > 2_000_000:
                continue
            scanned_files += 1
            scanned_bytes += size
            lines = raw.decode("utf-8").splitlines()
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        for index, line in enumerate(lines, start=1):
            if time.monotonic() >= stop_at:
                truncated = True
                break
            sample = line[:SEARCH_MAX_LINE]
            if not pattern.search(sample):
                continue
            results.append({"file": str(source), "line": index, "match": sample.strip()})
            if len(results) >= max_results:
                return {
                    "query": query,
                    "results": results,
                    "count": len(results),
                    "truncated": True,
                    "scanned_files": scanned_files,
                }
        if truncated:
            break
    return {
        "query": query,
        "results": results,
        "count": len(results),
        "truncated": truncated,
        "scanned_files": scanned_files,
    }


def run_bounded_search(
    path: str,
    query: str,
    *,
    regex: bool,
    glob: str,
    max_results: int,
    case_sensitive: bool,
) -> Dict[str, Any]:
    """Run contributor search in a subprocess so a bad regex cannot stall the GIL."""
    payload = {
        "path": path,
        "query": query,
        "regex": regex,
        "glob": glob,
        "max_results": max_results,
        "case_sensitive": case_sensitive,
        "roots": os.environ.get(CONTRIBUTOR_ROOTS_ENV, ""),
    }
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "app.services.dev_contributor"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=SEARCH_TIMEOUT_SECONDS,
            check=False,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(
                [p for p in [os.environ.get("PYTHONPATH", ""), str(Path(__file__).resolve().parents[2])] if p]
            )},
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("contributor search exceeded the time limit") from exc
    if completed.returncode != 0:
        raise ValueError("contributor search failed")
    try:
        result = json.loads(completed.stdout or "{}")
    except ValueError as exc:
        raise ValueError("contributor search failed") from exc
    if not isinstance(result, dict):
        raise ValueError("contributor search failed")
    if result.get("error"):
        raise ValueError(str(result["error"]))
    return result


def _git_repo(arguments: Dict[str, Any]) -> Path:
    path_value = arguments.get("path") or arguments.get("root") or "."
    repo = resolve_contributor_path(path_value, root_value=arguments.get("root"), allow_directory=True)
    safe_repo = os.path.realpath(str(repo))
    matched = _matched_contributor_root(safe_repo, contributor_project_roots())
    if not safe_repo.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe_repo != matched and not safe_repo.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    repo = Path(safe_repo)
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


def _git_env() -> Dict[str, str]:
    env = os.environ.copy()
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    return env


_GIT_SAFE_CONFIG = [
    "-c", "core.pager=cat",
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "diff.external=",
    "-c", "interactive.diffFilter=",
    "-c", "user.name=triforce-admin",
    "-c", "user.email=admin@localhost",
]


_GIT_ALLOWED_OPTIONS = frozenset({
    "-z", "-M", "-a", "-r", "-20", "-uno", "--", "--batch",
    "--porcelain", "--branch", "--name-only", "--pretty=format:", "--oneline",
    "--verify", "--no-ext-diff", "--no-textconv", "--find-renames", "--name-status",
    "-c", "-o", "--exclude-standard", "-F", "-", "--pathspec-from-file=-",
    "--cached", "--others",
})
_GIT_ALLOWED_COMMANDS = frozenset({
    "ls-tree", "show", "cat-file", "status", "branch", "log", "rev-parse", "diff",
    "ls-files", "add", "commit",
})


def _run_git(
    repo: Path,
    args: Sequence[str],
    *,
    text: bool = True,
    stdin: Optional[bytes] = None,
) -> Dict[str, Any]:
    # Validate every argument in this function before it reaches the process.
    # Contributor paths must not become git options, even with shell=False.
    safe_args: List[str] = []
    for index, arg in enumerate(args):
        if not isinstance(arg, str) or not arg or "\x00" in arg or any(ord(ch) < 32 for ch in arg):
            raise ValueError("invalid git argument")
        if index == 0 and arg not in _GIT_ALLOWED_COMMANDS:
            raise ValueError("invalid git argument")
        if arg.startswith("-") and arg not in _GIT_ALLOWED_OPTIONS:
            raise ValueError("invalid git argument")
        safe_args.append(arg)
    repo_s = os.path.realpath(str(repo))
    if not repo_s or "\x00" in repo_s or any(ord(ch) < 32 for ch in repo_s):
        raise ValueError("invalid git argument")
    # Keep the repository path off the command line. Git runs with that
    # directory as cwd, and every argv entry is a constant or a checked option.
    command = ["git", "--no-pager", *_GIT_SAFE_CONFIG, *safe_args]
    try:
        completed = subprocess.run(
            command,
            shell=False,
            check=False,
            capture_output=True,
            text=text,
            timeout=GIT_TIMEOUT_SECONDS,
            env=_git_env(),
            cwd=repo_s,
            input=stdin if not text else (stdin.decode("ascii") if stdin is not None else None),
        )
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "git timed out", "output": "", "raw": b""}
    stdout = completed.stdout if text else completed.stdout
    stderr = completed.stderr if text else completed.stderr
    output = stdout or stderr or ("" if text else b"")
    return {
        "success": completed.returncode == 0,
        "exit_code": completed.returncode,
        "output": output if text else (stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout),
        "raw": stdout if not text else (stdout.encode("utf-8", "surrogateescape") if isinstance(stdout, str) else stdout),
    }


def contributor_git_path_blocked(repo: Path, relative: str) -> bool:
    """Apply the same secret/blocked-component policy used for file reads."""
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        return True
    relative = relative.replace("\\", "/")
    if relative.startswith("/") or ".." in Path(relative).parts:
        return True
    if contributor_path_blocked(relative):
        return True
    candidate = repo / relative
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    roots = contributor_project_roots()
    if not any(_is_relative_to(resolved, root) or resolved == root for root in roots):
        return True
    if contributor_path_blocked(candidate) or contributor_path_blocked(resolved):
        return True
    if os.path.lexists(candidate) and (os.path.islink(candidate) or os.path.isdir(candidate)):
        return True
    return False


def _parse_name_status_z(raw: bytes) -> List[Tuple[str, ...]]:
    if not raw:
        return []
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts = parts[:-1]
    records: List[Tuple[str, ...]] = []
    index = 0
    while index < len(parts):
        status = parts[index].decode("utf-8", "surrogateescape")
        if not status:
            raise ValueError("git path listing could not be parsed")
        code = status[0]
        if code in {"R", "C"}:
            if index + 2 >= len(parts):
                raise ValueError("git path listing could not be parsed")
            old = parts[index + 1].decode("utf-8", "surrogateescape")
            new = parts[index + 2].decode("utf-8", "surrogateescape")
            records.append((status, old, new))
            index += 3
            continue
        if index + 1 >= len(parts):
            raise ValueError("git path listing could not be parsed")
        path = parts[index + 1].decode("utf-8", "surrogateescape")
        records.append((status, path))
        index += 2
    return records


def _status_rename_blocked_paths(repo: Path) -> set:
    """Return current paths that git status still ties to a blocked rename source."""
    listing = _run_git(repo, ["status", "--porcelain", "-z", "-M"], text=False)
    blocked = set()
    if not listing.get("success"):
        return blocked
    parts = (listing.get("raw") or b"").split(b"\0")
    index = 0
    while index < len(parts):
        item = parts[index]
        index += 1
        if not item:
            continue
        line = item.decode("utf-8", "surrogateescape")
        if line.startswith("##"):
            continue
        path = line[3:] if len(line) > 3 else line
        extra = None
        if line[:1] in {"R", "C"} or (len(line) > 1 and line[1] in {"R", "C"}):
            if index < len(parts) and parts[index]:
                extra = parts[index].decode("utf-8", "surrogateescape")
                index += 1
        if extra and (
            contributor_git_path_blocked(repo, path) or contributor_git_path_blocked(repo, extra)
        ):
            blocked.add(path)
            blocked.add(extra)
    return blocked


def _git_path_blocked(repo: Path, path: str, renamed_blocked: set) -> bool:
    return path in renamed_blocked or contributor_git_path_blocked(repo, path)


def _safe_git_paths(repo: Path, records: List[Tuple[str, ...]], renamed_blocked: set | None = None) -> List[str]:
    renamed_blocked = renamed_blocked or set()
    allowed: List[str] = []
    for record in records:
        paths = record[1:]
        if any(_git_path_blocked(repo, path, renamed_blocked) for path in paths):
            continue
        allowed.extend(paths)
    # Preserve order, drop duplicates from rename pairs.
    seen = set()
    unique = []
    for path in allowed:
        if path not in seen:
            unique.append(path)
            seen.add(path)
    return unique


def _filter_porcelain_z(repo: Path, raw: bytes) -> str:
    kept = []
    parts = raw.split(b"\0")
    index = 0
    while index < len(parts):
        item = parts[index]
        index += 1
        if not item:
            continue
        line = item.decode("utf-8", "surrogateescape")
        if line.startswith("##"):
            kept.append(line)
            continue
        path = line[3:] if len(line) > 3 else line
        extra = None
        if line[:1] in {"R", "C"} or (len(line) > 1 and line[1] in {"R", "C"}):
            if index < len(parts) and parts[index]:
                extra = parts[index].decode("utf-8", "surrogateescape")
                index += 1
        blocked = contributor_git_path_blocked(repo, path)
        if extra and contributor_git_path_blocked(repo, extra):
            blocked = True
        if not blocked:
            kept.append(line if extra is None else f"{line} -> {extra}")
    return "\n".join(kept)


def _diff_header_paths(line: str, candidates: set) -> Tuple[str, ...]:
    """Match a diff header against known paths, including names with spaces."""
    found = []
    for path in candidates:
        plain = f"a/{path}" in line and f"b/{path}" in line
        quoted = f'"a/{path}"' in line and f'"b/{path}"' in line
        if plain or quoted:
            found.append(path)
    return tuple(found)


def _filter_diff_output(output: str, safe_paths: set, all_paths: set) -> str:
    kept: List[str] = []
    current: List[str] = []
    include = False

    def flush() -> None:
        if include and current:
            kept.extend(current)

    for line in output.splitlines():
        if line.startswith("diff --git "):
            flush()
            current = [line]
            paths = _diff_header_paths(line, all_paths or safe_paths)
            include = bool(paths) and all(path in safe_paths for path in paths)
            continue
        if current:
            current.append(line)
    flush()
    return "\n".join(kept)


def _safe_git_relative(repo: Path, raw: Any) -> str:
    relative = str(raw or "").strip().replace("\\", "/")
    if not relative or relative.startswith("-") or "\x00" in relative or ".." in Path(relative).parts:
        raise ValueError("invalid git path")
    if relative.startswith("/") or any(ord(char) < 32 for char in relative):
        raise ValueError("invalid git path")
    if contributor_git_path_blocked(repo, relative):
        raise ValueError("path is blocked")
    tracked, untracked = _git_file_sets(repo)
    if (repo / relative).exists() and relative not in tracked and relative not in untracked:
        raise ValueError("path is blocked")
    candidate = repo / relative
    safe = os.path.realpath(os.fspath(candidate if candidate.exists() else candidate.parent))
    matched = _matched_contributor_root(safe, contributor_project_roots())
    if not safe.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and safe != matched and not safe.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    return relative


def _staged_paths(repo: Path) -> List[str]:
    listing = _run_git(repo, ["diff", "--cached", "--name-only", "-z"], text=False)
    if not listing.get("success"):
        raise ValueError("git index could not be read")
    raw = listing.get("raw") or b""
    return [item.decode("utf-8", "surrogateescape") for item in raw.split(b"\0") if item]


def _contributor_git_write(repo: Path, mode: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if mode == "branch":
        branch = str(arguments.get("branch") or "").strip()
        if not branch:
            return _run_git(repo, ["branch", "-a"])
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,80}", branch) or branch.startswith("-") or ".." in branch:
            raise ValueError("invalid branch name")
        return _run_git(repo, ["branch", branch])
    if mode == "add":
        raw_paths = arguments.get("paths") or arguments.get("path") or arguments.get("files") or []
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        if not isinstance(raw_paths, list) or not raw_paths:
            raise ValueError("paths are required for git add")
        relatives = [_safe_git_relative(repo, item) for item in raw_paths]
        payload = ("\n".join(relatives) + "\n").encode("utf-8")
        return _run_git(repo, ["add", "--pathspec-from-file=-"], text=False, stdin=payload)
    message = str(arguments.get("message") or "")
    if not message or len(message) > 500 or "\x00" in message:
        raise ValueError("commit message is required")
    staged = _staged_paths(repo)
    if not staged:
        raise ValueError("nothing staged")
    for path in staged:
        if contributor_git_path_blocked(repo, path):
            raise PermissionError("staged path is blocked")
    return _run_git(repo, ["commit", "-F", "-"], text=False, stdin=message.encode("utf-8"))


def resolve_contributor_write_path(path_value: Any, *, root_value: Any = None) -> Path:
    """Resolve a write target inside project roots without requiring the file to exist."""
    roots = contributor_project_roots()
    if not roots:
        raise ValueError("Contributor project roots are not configured")
    path_value = _checked_user_path(path_value, field="path")
    base = None
    if root_value not in (None, ""):
        root_value = _checked_user_path(root_value, field="root")
        contained_root = _contained_normpath(root_value, roots, roots[0] if len(roots) == 1 else None)
        safe_root = os.path.realpath(contained_root)
        matched_root = _matched_contributor_root(safe_root, roots)
        if not safe_root.startswith(matched_root):
            raise ValueError("root is outside contributor project roots")
        if matched_root != os.sep and safe_root != matched_root and not safe_root.startswith(matched_root + os.sep):
            raise ValueError("root is outside contributor project roots")
        base = Path(safe_root)
    elif len(roots) == 1:
        base = roots[0]
    contained = _contained_normpath(path_value, roots, base)
    parent = os.path.realpath(os.path.dirname(contained) or contained)
    safe = os.path.join(parent, os.path.basename(contained))
    matched = _matched_contributor_root(parent, roots)
    if not parent.startswith(matched) or not safe.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and parent != matched and not parent.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    if os.path.lexists(safe) and os.path.islink(safe):
        raise ValueError("path is blocked")
    if contributor_path_blocked(safe):
        raise ValueError("path is blocked")
    _find_git_repo(Path(parent))
    return Path(safe)


def _write_admin_file(path: Path, content: str, *, append: bool = False) -> Dict[str, Any]:
    if not isinstance(content, str) or len(content.encode("utf-8")) > 500_000:
        raise ValueError("content is required and must be at most 500KB")
    safe = os.path.realpath(os.fspath(path if path.exists() else path.parent))
    target = os.path.realpath(os.fspath(path)) if path.exists() else os.path.join(safe, path.name)
    matched = _matched_contributor_root(os.path.dirname(target), contributor_project_roots())
    if not target.startswith(matched):
        raise ValueError("path is outside contributor project roots")
    if matched != os.sep and target != matched and not target.startswith(matched + os.sep):
        raise ValueError("path is outside contributor project roots")
    if contributor_path_blocked(target) or os.path.islink(path):
        raise ValueError("path is blocked")
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(target, flags, 0o644)
    try:
        data = content.encode("utf-8")
        os.write(fd, data)
    finally:
        os.close(fd)
    _GIT_LIST_CACHE.clear()
    return {"path": target, "bytes_written": len(content.encode("utf-8")), "success": True}


def contributor_git(arguments: Dict[str, Any], requested_name: str) -> Dict[str, Any]:
    mode = str(arguments.get("mode") or GIT_MODE_ALIASES.get(requested_name) or "status").lower()
    if requested_name in GIT_MODE_ALIASES:
        mode = GIT_MODE_ALIASES[requested_name]
    if mode not in GIT_READ_MODES and mode not in GIT_WRITE_MODES:
        raise PermissionError("git mode is not allowed for contributors")
    repo = _git_repo(arguments)
    if mode in GIT_WRITE_MODES:
        result = _contributor_git_write(repo, mode, arguments)
        result["mode"] = mode
        result["path"] = str(repo)
        result.pop("raw", None)
        _GIT_LIST_CACHE.pop(os.path.realpath(str(repo)), None)
        return result
    if mode == "status":
        listing = _run_git(repo, ["status", "--porcelain", "-z", "--branch"], text=False)
        if not listing.get("success"):
            result = listing
        else:
            result = {
                "success": True,
                "exit_code": 0,
                "output": _filter_porcelain_z(repo, listing.get("raw") or b""),
            }
    elif mode == "branch":
        result = _run_git(repo, ["branch", "-a"])
    elif mode == "log":
        listing = _run_git(repo, ["log", "--name-only", "-z", "--pretty=format:", "-20"], text=False)
        if not listing.get("success"):
            result = listing
        else:
            # Keep the commit history even when some commits touch blocked
            # paths. Oneline output does not include file names or contents.
            result = _run_git(repo, ["log", "--oneline", "-20"])
    else:
        # Compare against HEAD so a staged rename of a secret cannot reappear
        # under an innocuous working-tree name in the unstaged diff alone.
        has_head = _run_git(repo, ["rev-parse", "--verify", "HEAD"]).get("success")
        diff_args = ["diff", "HEAD"] if has_head else ["diff"]
        listing = _run_git(
            repo,
            [*diff_args, "--no-ext-diff", "--no-textconv", "--find-renames", "--name-status", "-z"],
            text=False,
        )
        if not listing.get("success"):
            result = {"success": False, "error": "git diff listing failed", "output": ""}
        else:
            try:
                records = _parse_name_status_z(listing.get("raw") or b"")
            except ValueError:
                return {
                    "mode": mode,
                    "path": str(repo),
                    "success": False,
                    "error": "git diff path listing could not be parsed",
                    "output": "",
                }
            renamed_blocked = _status_rename_blocked_paths(repo)
            safe_paths = set()
            for path in _safe_git_paths(repo, records, renamed_blocked):
                candidate = repo / path
                if contributor_git_path_blocked(repo, path):
                    continue
                if os.path.lexists(candidate) and (os.path.islink(candidate) or os.path.isdir(candidate)):
                    continue
                safe_paths.add(path)
            all_paths = {path for record in records for path in record[1:]}
            if not safe_paths:
                result = {"success": True, "exit_code": 0, "output": ""}
            else:
                full = _run_git(repo, [*diff_args, "--no-ext-diff", "--no-textconv"])
                if not full.get("success"):
                    result = full
                else:
                    result = {
                        "success": True,
                        "exit_code": 0,
                        "output": _filter_diff_output(str(full.get("output") or ""), safe_paths, all_paths),
                    }
    result["mode"] = mode
    result["path"] = str(repo)
    result.pop("raw", None)
    return result


async def execute_contributor_tool(
    name: str,
    arguments: Dict[str, Any],
    request,
) -> Optional[Dict[str, Any]]:
    """Run contributor-only sandboxed handlers. Return None to use the normal handler."""
    canonical = canonical_contributor_tool(name)
    args = arguments if isinstance(arguments, dict) else {}
    if canonical == "file_ops" and str(args.get("action") or "read").lower() in {"read", "list", "find", "size"}:
        canonical = "file_read"
    if canonical in {"code_read", "file_read"}:
        action = str(args.get("action") or "read").lower()
        target = resolve_contributor_path(
            args.get("path"),
            root_value=args.get("root"),
            allow_directory=action in {"list", "find", "size"},
        )
        safe_target = os.path.realpath(str(target))
        matched = _matched_contributor_root(safe_target, contributor_project_roots())
        if not safe_target.startswith(matched):
            raise ValueError("path is outside contributor project roots")
        if (
            matched != os.sep
            and safe_target != matched
            and not safe_target.startswith(matched + os.sep)
        ):
            raise ValueError("path is outside contributor project roots")
        target = Path(safe_target)
        if canonical == "file_read" and action == "list":
            return await asyncio.wait_for(asyncio.to_thread(_tree, target, 1, 200), WALK_TIMEOUT_SECONDS)
        if canonical == "file_read" and action == "find":
            pattern = str(args.get("pattern") or "*")

            def _find() -> Dict[str, Any]:
                files = [
                    str(path)
                    for path in _iter_safe_files(target if target.is_dir() else target.parent)
                    if path.match(pattern) or Path(path.name).match(pattern)
                ]
                return {"action": action, "path": str(target), "files": files[:50]}

            return await asyncio.wait_for(asyncio.to_thread(_find), WALK_TIMEOUT_SECONDS)
        if canonical == "file_read" and action == "size":
            def _size() -> Dict[str, Any]:
                size = len(_read_committed_bytes(target)) if target.is_file() else sum(
                    len(_read_committed_bytes(p)) for p in _iter_safe_files(target)
                )
                return {"action": action, "path": str(target), "size": size}

            return await asyncio.wait_for(asyncio.to_thread(_size), WALK_TIMEOUT_SECONDS)
        if not target.is_file():
            raise ValueError("path must be a file")
        return await asyncio.to_thread(_read_text_file, target, args.get("start_line"), args.get("end_line"))
    if canonical in {"code_tree", "file_tree"}:
        target = resolve_contributor_path(args.get("path") or ".", root_value=args.get("root"))
        safe_target = os.path.realpath(str(target))
        matched = _matched_contributor_root(safe_target, contributor_project_roots())
        if not safe_target.startswith(matched):
            raise ValueError("path is outside contributor project roots")
        if (
            matched != os.sep
            and safe_target != matched
            and not safe_target.startswith(matched + os.sep)
        ):
            raise ValueError("path is outside contributor project roots")
        target = Path(safe_target)
        depth = max(1, min(8, int(args.get("depth") or args.get("max_depth") or 3)))
        max_entries = max(1, min(1000, int(args.get("max_entries") or 200)))
        return await asyncio.wait_for(asyncio.to_thread(_tree, target, depth, max_entries), WALK_TIMEOUT_SECONDS)
    if canonical in {"code_search", "code_grep"}:
        query = args.get("query") or args.get("pattern")
        if not isinstance(query, str) or not query:
            raise ValueError("query is required")
        target = resolve_contributor_path(args.get("path") or ".", root_value=args.get("root"))
        safe_target = os.path.realpath(str(target))
        matched = _matched_contributor_root(safe_target, contributor_project_roots())
        if not safe_target.startswith(matched):
            raise ValueError("path is outside contributor project roots")
        if (
            matched != os.sep
            and safe_target != matched
            and not safe_target.startswith(matched + os.sep)
        ):
            raise ValueError("path is outside contributor project roots")
        target = Path(safe_target)
        return await asyncio.to_thread(
            run_bounded_search,
            str(target),
            query,
            regex=bool(args.get("regex", canonical == "code_grep")),
            glob=str(args.get("file_pattern") or args.get("glob") or "*"),
            max_results=max(1, min(int(args.get("max_results") or 50), 100)),
            case_sensitive=bool(args.get("case_sensitive")),
        )
    if canonical == "git":
        return await asyncio.to_thread(contributor_git, args, str(name))
    if canonical in {"file_ops", "file_edit", "code_edit", "directory_create"}:
        return await asyncio.to_thread(_admin_file_write, canonical, args)
    if canonical == "log_viewer":
        return await _admin_log_viewer(args)
    if canonical.startswith("browser_"):
        return await _admin_browser(canonical, args)
    return None


def _admin_file_write(canonical: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if canonical == "directory_create":
        target = resolve_contributor_write_path(args.get("path"), root_value=args.get("root"))
        safe = os.path.realpath(os.fspath(target.parent))
        matched = _matched_contributor_root(safe, contributor_project_roots())
        if not safe.startswith(matched):
            raise ValueError("path is outside contributor project roots")
        if matched != os.sep and safe != matched and not safe.startswith(matched + os.sep):
            raise ValueError("path is outside contributor project roots")
        os.mkdir(target)
        return {"path": str(target), "success": True}
    if canonical == "file_ops":
        action = str(args.get("action") or "read").lower()
        if action in {"read", "list", "find", "size"}:
            raise ValueError("read actions use the sandboxed reader")
        target = resolve_contributor_write_path(args.get("path"), root_value=args.get("root"))
        return _write_admin_file(target, str(args.get("content") or ""), append=action == "append")
    if canonical == "file_edit":
        operation = str(args.get("operation") or "write").lower()
        target = resolve_contributor_write_path(args.get("path"), root_value=args.get("root"))
        if operation in {"create", "write"}:
            return _write_admin_file(target, str(args.get("content") or ""))
        if operation == "append":
            return _write_admin_file(target, str(args.get("content") or ""), append=True)
        if operation == "replace":
            current = target.read_text(encoding="utf-8") if target.exists() else ""
            old = str(args.get("old_text") or "")
            if not old or old not in current:
                raise ValueError("old_text not found")
            return _write_admin_file(target, current.replace(old, str(args.get("new_text") or ""), 1))
        raise ValueError("unsupported file_edit operation")
    # code_edit: apply the existing editor only after the path is inside the roots.
    target = resolve_contributor_path(args.get("path"), root_value=args.get("root"), allow_directory=False)
    from app.services.mcp_service import handle_codebase_edit
    import asyncio as _asyncio

    payload = dict(args)
    payload["path"] = str(target)
    return _asyncio.run(handle_codebase_edit(payload))


async def _admin_log_viewer(args: Dict[str, Any]) -> Dict[str, Any]:
    from app.mcp.structured_admin import handle_log_viewer

    result = await handle_log_viewer(args if isinstance(args, dict) else {})
    text = str(result.get("data") or "")
    redacted = []
    for line in text.splitlines():
        lowered = line.casefold()
        if any(token in lowered for token in (
            ".env", "wp-config", "triforce.env", "private key", "begin rsa",
            "password=", "passwd=", "api_key", "apikey", "authorization:",
            "users.json", "id_rsa",
        )):
            redacted.append("[redacted]")
        else:
            redacted.append(line)
    result["data"] = "\n".join(redacted)
    return result


async def _admin_browser(canonical: str, args: Dict[str, Any]) -> Dict[str, Any]:
    from app.mcp import handlers_browser
    from app.services.crawler.manager import is_ssrf_safe

    url = str(args.get("url") or "")
    if canonical in {"browser_navigate", "browser_search"} and url:
        safe, reason = is_ssrf_safe(url, allow_private_networks=False)
        if not safe:
            raise PermissionError(reason)
    if canonical == "browser_search" and not url:
        query = str(args.get("query") or "")
        url = "https://duckduckgo.com/?q=" + query
        args = dict(args)
        args["url"] = url
        canonical = "browser_navigate"
    handler = {
        "browser_navigate": handlers_browser.handle_browser_navigate,
        "browser_click": handlers_browser.handle_browser_click,
        "browser_type": handlers_browser.handle_browser_type,
        "browser_screenshot": handlers_browser.handle_browser_screenshot,
        "browser_close": handlers_browser.handle_browser_close,
        "browser_search": handlers_browser.handle_browser_navigate,
    }.get(canonical)
    if handler is None:
        raise PermissionError("browser tool is not allowed")
    page = getattr(handlers_browser, "_page", None)
    current = getattr(page, "url", "") if page is not None else ""
    if current:
        safe, reason = is_ssrf_safe(current, allow_private_networks=False)
        if not safe:
            raise PermissionError(reason)
    raw = await handler(args)
    parsed = json_maybe(raw)
    final_url = ""
    if isinstance(parsed, dict):
        final_url = str(parsed.get("url") or "")
    if final_url:
        safe, reason = is_ssrf_safe(final_url, allow_private_networks=False)
        if not safe:
            raise PermissionError(reason)
    return parsed if isinstance(parsed, dict) else {"result": parsed}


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
        if not _admin_tool_name_allowed(canonical) or canonical in seen:
            continue
        if not contributor_tool_allowed(canonical, {}):
            continue
        cloned = dict(tool)
        cloned["name"] = canonical
        filtered.append(cloned)
        seen.add(canonical)
    return filtered


def _search_worker_main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        roots = str(payload.get("roots") or "")
        if roots:
            os.environ[CONTRIBUTOR_ROOTS_ENV] = roots
        target = resolve_contributor_path(str(payload.get("path") or "."))
        safe_target = os.path.realpath(str(target))
        matched = _matched_contributor_root(safe_target, contributor_project_roots())
        if not safe_target.startswith(matched):
            raise ValueError("path is outside contributor project roots")
        if (
            matched != os.sep
            and safe_target != matched
            and not safe_target.startswith(matched + os.sep)
        ):
            raise ValueError("path is outside contributor project roots")
        target = Path(safe_target)
        result = _search(
            target,
            str(payload.get("query") or ""),
            regex=bool(payload.get("regex")),
            glob=str(payload.get("glob") or "*"),
            max_results=max(1, min(int(payload.get("max_results") or 50), 100)),
            case_sensitive=bool(payload.get("case_sensitive")),
        )
        json.dump(result, sys.stdout)
        return 0
    except Exception as exc:
        json.dump({"error": str(exc)}, sys.stdout)
        return 1


if __name__ == "__main__":
    raise SystemExit(_search_worker_main())
