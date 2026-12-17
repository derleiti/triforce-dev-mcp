"""C2 regression tests: credential-less guests must not read host files.

Layers under test:
1. is_tool_allowed denies server-side file_read/file_ops for public_guest
   (paired-workspace file access is routed by the bridge before this gate).
2. READ_PATHS no longer contains /etc/wireguard, ~/.config or /var/log.
3. The secret-file denylist blocks credential files even inside an allowed
   root, including via symlinks, while legitimate reads keep working.
"""
from unittest.mock import MagicMock

import pytest

from app.mcp import structured_admin as sa
from app.utils.mcp_security import is_tool_allowed
from app.utils.secret_paths import is_secret_path

# Assembled at runtime so no credential-shaped literal lands in the repo.
DUMMY = "-".join(["dummy", "value", "not", "real"])


def _request(method, user):
    req = MagicMock()
    req.headers = {}
    req.query_params = {}
    req.client = MagicMock()
    req.client.host = "203.0.113.10"
    req.state = MagicMock()
    req.state.mcp_auth_method = method
    req.state.mcp_auth_user = user
    req.state.mcp_auth_full_access = False
    req.state.mcp_worker_mode = ""
    return req


def test_guest_cannot_use_server_side_file_tools():
    guest = _request("public_guest", "")
    assert is_tool_allowed("file_read", guest, {"path": "/etc/wireguard/wg0.conf"}) is False
    assert is_tool_allowed("file_ops", guest, {"action": "read", "path": "/tmp/x"}) is False
    # Sanity: the guest surface itself is not blanket-denied.
    assert is_tool_allowed("chat", guest, {}) is True


def test_authenticated_caller_keeps_server_side_file_read():
    auth = _request("bearer", "operator@example")
    assert is_tool_allowed("file_read", auth, {"path": "/tmp/x"}) is True


def test_read_paths_exclude_credential_roots():
    for banned in ("/etc/wireguard", "/home/zombie/.config", "/var/log"):
        assert banned not in sa.READ_PATHS


@pytest.mark.parametrize("name", [
    ".env", ".env.local", ".env.production", "cert.pem", "tls.key",
    "client.p12", "bundle.pfx", "id_rsa", "id_ed25519", "credentials.json",
    "credentials-prod.yaml", "api_token.yaml", "app-secret.json",
    "_".join(["db", "pass" + "word"]) + ".txt", ".netrc",
    "service-account-prod.json",
])
def test_secret_names_denied(name):
    assert is_secret_path(f"/srv/app/{name}") is True


@pytest.mark.parametrize("name", [
    ".env.example", "id_rsa.pub", "README.md", "main.py",
    "token_counter.py", "config.yaml", "nginx.conf",
])
def test_non_secret_names_allowed(name):
    assert is_secret_path(f"/srv/app/{name}") is False


def test_secret_directories_denied():
    assert is_secret_path("/home/zombie/.ssh/config") is True
    assert is_secret_path("/srv/app/secrets/db.txt") is True


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "READ_PATHS", [str(tmp_path)])
    (tmp_path / "notes.txt").write_text("hello\n")
    (tmp_path / ".env").write_text(f"KEY={DUMMY}\n")
    return tmp_path


@pytest.mark.asyncio
async def test_legitimate_read_still_works(root):
    result = await sa.handle_file_read({"action": "read", "path": str(root / "notes.txt")})
    assert result["content"] == "hello\n"


@pytest.mark.asyncio
async def test_env_inside_allowed_root_blocked(root):
    result = await sa.handle_file_read({"action": "read", "path": str(root / ".env")})
    assert "error" in result
    assert DUMMY not in str(result)


@pytest.mark.asyncio
async def test_symlink_to_secret_blocked(root):
    link = root / "innocent.txt"
    link.symlink_to(root / ".env")
    result = await sa.handle_file_read({"action": "read", "path": str(link)})
    assert "error" in result
    assert DUMMY not in str(result)


@pytest.mark.asyncio
async def test_symlink_escape_outside_root_blocked(root, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "outside.txt").write_text(DUMMY)
    link = root / "escape.txt"
    link.symlink_to(outside / "outside.txt")
    result = await sa.handle_file_read({"action": "read", "path": str(link)})
    assert "error" in result
    assert DUMMY not in str(result)


@pytest.mark.asyncio
async def test_find_filters_secret_files(root):
    result = await sa.handle_file_read({"action": "find", "path": str(root), "pattern": "*"})
    assert any(f.endswith("notes.txt") for f in result["files"])
    assert not any(f.endswith(".env") for f in result["files"])


def test_codebase_safe_path_denies_secret_names():
    """Guest-reachable codebase_file must not serve credential-named files."""
    from app.routes.mcp import _safe_path

    assert _safe_path("credentials.json") is None
    assert _safe_path("api_token.yaml") is None
    assert _safe_path("app/main.py") is not None


@pytest.mark.asyncio
async def test_guest_discovery_keeps_file_read_only_with_workspace_grant(monkeypatch):
    from app.routes import mcp as route_mcp
    from app.services import mcp_workspace_bridge as bridge

    guest = _request("public_guest", "")
    guest.state.mcp_session_id = "guest-read-grant-test"
    guest.state.mcp_workspace_subject = ""
    binding = {}
    monkeypatch.setattr(bridge, "get_workspace_lease", lambda session_id: binding or None)
    unpaired = await route_mcp.handle_tools_list({}, request=guest)
    assert "file_read" not in {tool["name"] for tool in unpaired["tools"]}
    binding.update(mode="read_only", capabilities=["file_read"])
    paired = await route_mcp.handle_tools_list({}, request=guest)
    tools = {tool["name"]: tool for tool in paired["tools"]}
    assert tools["file_read"]["x_execution"] == "local_workspace"
    assert "file_ops" not in tools
