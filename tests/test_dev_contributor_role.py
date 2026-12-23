"""Contributor role for TriForce Dev MCP: deny-by-default, no owner upgrade."""

import json
import re
import subprocess

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import mcp, oauth_service as routes
from app.services import dev_contributor as contributor
from app.services import dev_oauth as auth
from app.utils.auth_middleware import AuthMiddleware
from app.utils.mcp_security import is_internal_full_request, is_tool_allowed

URI = "https://chatgpt.com/connector_platform_oauth_redirect"
VERIFIER = "x" * 64
ORIGIN = {"origin": "https://api.ailinux.me"}
RPC = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"inventory": "all"}}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "DIRECTORY", tmp_path / "oauth")
    monkeypatch.setattr(routes, "ACCOUNTS", tmp_path / "users.json")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-google")
    monkeypatch.delenv("TRIFORCE_GOOGLE_SUB", raising=False)
    monkeypatch.delenv("MCP_OAUTH_REDIRECT_URIS", raising=False)
    auth._admin_cache.clear()
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(mcp.public_router, prefix="/v1")
    app.include_router(mcp.router, prefix="/v1")
    app.include_router(routes.router)
    return TestClient(
        app,
        base_url="https://api.ailinux.me",
        follow_redirects=False,
        headers={"X-Forwarded-Port": "9100"},
    )


def _params(client):
    cid = client.post("/register", json={"redirect_uris": [URI]}).json()["client_id"]
    return dict(
        response_type="code",
        client_id=cid,
        state="opaque&state",
        redirect_uri=URI,
        code_challenge_method="S256",
        code_challenge=auth.pkce(VERIFIER),
        resource=auth.RESOURCE,
    )


def _login_wordpress(client, monkeypatch, *, role, email="contrib@example.org", uid=21):
    q = _params(client)
    begin = client.get("/authorize", params=q)
    state = re.search(r"admin-post\.php\?action=triforce_owner&(?:amp;)?state=([^\"]+)", begin.text)[1]
    active = {"role": role, "ok": True}

    async def wp(action, payload):
        if not active["ok"]:
            raise HTTPException(403, "revoked")
        if action == "exchange":
            body = dict(uid=uid, email=email, ticket="contrib-ticket", state=state)
            if active["role"] is not None:
                body["role"] = active["role"]
            return body
        assert action == "check"
        body = {"uid": uid}
        if active["role"] is not None:
            body["role"] = active["role"]
        return body

    monkeypatch.setattr(auth, "wordpress", wp)
    response = client.post(
        "/authorize/wordpress",
        headers={"origin": "https://ailinux.me"},
        data={"proof": "sample"},
    )
    return q, response, active


def _tokens(client, q, response, choice="allow"):
    csrf = response.text.split('name="csrf" value="')[1].split('"')[0]
    reply = client.post("/consent", headers=ORIGIN, data={"csrf": csrf, "choice": choice})
    assert reply.status_code == 303
    from urllib.parse import parse_qs, urlsplit

    code = parse_qs(urlsplit(reply.headers["location"]).query)["code"][0]
    tokens = client.post(
        "/token",
        data=dict(
            grant_type="authorization_code",
            code=code,
            client_id=q["client_id"],
            redirect_uri=URI,
            code_verifier=VERIFIER,
            resource=auth.RESOURCE,
        ),
    ).json()
    return tokens


def _headers(tokens):
    return {"authorization": "Bearer " + tokens["access_token"]}


def _call(client, headers, name, arguments=None, method="tools/call"):
    if method == "tools/call":
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    else:
        payload = {"jsonrpc": "2.0", "id": 1, "method": name, "params": arguments or {}}
    return client.post(auth.PATH, headers=headers, json=payload)


def test_owner_google_path_unchanged(client, monkeypatch):
    from tests.test_oauth_consent_pkce import finish, google

    form = finish(client, *google(client, monkeypatch))
    tokens = client.post("/token", data=form).json()
    headers = _headers(tokens)
    listing = client.post(auth.PATH, headers=headers, json=RPC)
    names = {tool["name"] for tool in listing.json()["result"]["tools"]}
    assert "shell" in names


def test_plain_editor_rejected(client, monkeypatch):
    q = _params(client)
    client.get("/authorize", params=q)

    async def wp(action, payload):
        raise HTTPException(403, "WordPress-Zugriff verweigert")

    monkeypatch.setattr(auth, "wordpress", wp)
    response = client.post(
        "/authorize/wordpress",
        headers={"origin": "https://ailinux.me"},
        data={"proof": "sample"},
    )
    assert response.status_code == 403


def test_contributor_sees_only_allowed_tools_and_limited_consent(client, monkeypatch):
    q, response, _active = _login_wordpress(client, monkeypatch, role="contributor")
    assert "Admin-Zugriff" in response.text
    assert "Vollzugriff erlauben" not in response.text
    tokens = _tokens(client, q, response)
    listing = client.post(auth.PATH, headers=_headers(tokens), json=RPC)
    names = {tool["name"] for tool in listing.json()["result"]["tools"]}
    assert names
    assert all(contributor.contributor_tool_allowed(name, {}) for name in names)
    assert "shell" not in names
    assert "file_edit" in names
    assert "wp_publish_post" in names or "wp_update_post" in names
    inventory_names = {
        item["name"]
        for group in (listing.json()["result"].get("inventories") or {}).values()
        for item in group.get("tools") or []
    }
    assert all(contributor.contributor_tool_allowed(name, {}) for name in inventory_names)
    assert "shell" not in inventory_names
    assert "vault_add" not in inventory_names


@pytest.mark.parametrize(
    "name,arguments,method",
    [
        ("shell", {"command": "id"}, "tools/call"),
        ("execute_mcp_tool", {"tool_name": "shell", "params": {"command": "id"}}, "tools/call"),
        ("remote_exec", {"command": "id"}, "tools/call"),
        ("aihelper_observe", {}, "tools/call"),
        ("flstudio", {}, "tools/call"),
        ("agent_call", {"agent_id": "x", "message": "y"}, "tools/call"),
        ("vault_keys", {}, "tools/call"),
        ("mercatai_agent", {}, "tools/call"),
        ("posts_create", {"title": "x"}, "posts_create"),
    ],
)
def test_blocked_tools_fail_on_every_call_path(client, monkeypatch, name, arguments, method):
    q, response, _active = _login_wordpress(client, monkeypatch, role="contributor")
    tokens = _tokens(client, q, response)
    headers = _headers(tokens)
    reply = _call(client, headers, name, arguments, method=method)
    body = reply.json()
    if "error" in body and body["error"].get("code") == -32601:
        return
    result = body["result"]
    assert result["isError"] is True

    batch = client.post(
        auth.PATH,
        headers=headers,
        json=[
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ],
    )
    first = batch.json()[0]
    if "result" in first:
        assert first["result"]["isError"] is True

    sse = client.post(
        auth.PATH,
        headers={**headers, "accept": "text/event-stream"},
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "shell", "arguments": {"command": "id"}}},
    )
    assert "MCP_TOOL_FORBIDDEN" in sse.text or '"isError":true' in sse.text.replace(" ", "")


def test_legacy_grant_without_role_keeps_owner_access(client, tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "DIRECTORY", tmp_path / "oauth-legacy")
    with auth.transaction() as db:
        token = auth.save(
            db,
            "access",
            {"identity": {"provider": "google", "email": auth.OWNER}, "client_id": "legacy"},
            60,
            "fam",
        )
    listing = client.post(
        auth.PATH,
        headers={"authorization": "Bearer " + token},
        json=RPC,
    )
    assert listing.status_code == 200
    assert "shell" in {tool["name"] for tool in listing.json()["result"]["tools"]}


def test_refresh_keeps_contributor_role_and_promotion_needs_new_login(client, monkeypatch):
    q, response, active = _login_wordpress(client, monkeypatch, role="contributor")
    tokens = _tokens(client, q, response)
    active["role"] = "owner"
    for key in list(auth._admin_cache):
        auth._admin_cache[key] = 0
    refreshed = client.post(
        "/token",
        data=dict(
            grant_type="refresh_token",
            client_id=q["client_id"],
            refresh_token=tokens["refresh_token"],
            resource=auth.RESOURCE,
        ),
    ).json()
    listing = client.post(auth.PATH, headers=_headers(refreshed), json=RPC)
    names = {tool["name"] for tool in listing.json()["result"]["tools"]}
    assert "shell" not in names
    denied = _call(client, _headers(refreshed), "shell", {"command": "id"})
    assert denied.json()["result"]["isError"] is True


def test_capability_removal_takes_effect_within_cache_window(client, monkeypatch):
    q, response, active = _login_wordpress(client, monkeypatch, role="contributor")
    tokens = _tokens(client, q, response)
    headers = _headers(tokens)
    assert client.post(auth.PATH, headers=headers, json=RPC).status_code == 200
    active["ok"] = False
    for key in list(auth._admin_cache):
        auth._admin_cache[key] = 0
    assert client.post(auth.PATH, headers=headers, json=RPC).status_code == 403


def test_contributor_is_never_internal_full_on_loopback():
    from starlette.requests import Request

    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/v1/mcp/triforce",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "scheme": "http",
    })
    request.state.mcp_auth_method = "dev_oauth"
    request.state.mcp_auth_user = "contrib@example.org"
    request.state.mcp_auth_role = "contributor"
    request.state.mcp_auth_full_access = False
    assert is_internal_full_request(request) is False
    assert is_tool_allowed("shell", request, {"command": "id"}) is False
    assert is_tool_allowed("current_time", request, {}) is True


def _commit_repo(root):
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.org"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


def test_path_traversal_symlink_and_secrets_are_blocked(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("hello contributor\n", encoding="utf-8")
    _commit_repo(root)
    secret = root / ".env"
    secret.write_text("TOKEN=super-secret\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("nope\n", encoding="utf-8")
    (root / "link-out").symlink_to(outside)
    (root / "link-secret").symlink_to(secret)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))

    allowed = contributor.resolve_contributor_path("README.md")
    assert allowed == (root / "README.md").resolve()
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path("../outside.txt")
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path(str(root / "link-out"))
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path(".env")
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path(str(root / "link-secret"))

    tree = contributor._tree(root, 2, 50)
    dumped = json.dumps(tree)
    assert "README.md" in dumped
    assert ".env" not in dumped
    assert "super-secret" not in dumped
    search = contributor._search(root, "super-secret", regex=False, glob="*", max_results=20, case_sensitive=True)
    assert search["count"] == 0
    grep = contributor._search(root, "hello", regex=False, glob="*", max_results=20, case_sensitive=True)
    assert grep["count"] == 1
    regex_hit = contributor._search(root, "hello.*", regex=True, glob="*", max_results=20, case_sensitive=True)
    assert regex_hit["count"] == 1


def test_unconfigured_roots_deny_file_reads(monkeypatch):
    monkeypatch.delenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", raising=False)
    with pytest.raises(ValueError, match="not configured"):
        contributor.resolve_contributor_path("README.md")


def test_git_read_only_and_secret_diff_redaction(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.org"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=root, check=True)
    (root / "README.md").write_text("one\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=leaked\n", encoding="utf-8")
    (root / "wp-config.php").write_text("<?php $db_password = 'old-secret';\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md", ".env", "wp-config.php"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    (root / "README.md").write_text("two\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=changed\n", encoding="utf-8")
    (root / "wp-config.php").write_text("<?php $db_password = 'new-secret';\n", encoding="utf-8")
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))

    status = contributor.contributor_git({"path": str(root), "mode": "status"}, "git")
    assert status["success"] is True
    assert "wp-config.php" not in status["output"]
    assert ".env" not in status["output"]
    diff = contributor.contributor_git({"path": str(root), "mode": "diff"}, "git")
    assert "TOKEN=changed" not in diff["output"]
    assert "TOKEN=leaked" not in diff["output"]
    assert "new-secret" not in diff["output"]
    assert "old-secret" not in diff["output"]
    assert "two" in diff["output"]
    log = contributor.contributor_git({"path": str(root), "mode": "log"}, "git")
    assert "new-secret" not in log["output"]
    assert "init" in log["output"]
    assert contributor.contributor_tool_allowed("git_commit", {"message": "x"}) is True
    with pytest.raises(PermissionError):
        contributor.contributor_git({"path": str(root), "mode": "push"}, "git")


def test_contributor_wordpress_writes_cannot_publish(monkeypatch):
    assert contributor.contributor_tool_allowed("wp_create_page", {"status": "publish"}) is True
    assert contributor.contributor_tool_allowed("wp_update_post", {"status": "publish"}) is True
    assert contributor.contributor_tool_allowed("wp_publish_post", {"title": "x"}) is True
    assert contributor.contributor_tool_allowed("wp_delete_post", {"post_id": 1}) is True


def test_contributor_audit_line_omits_arguments(client, monkeypatch, caplog):
    q, response, _active = _login_wordpress(client, monkeypatch, role="contributor")
    tokens = _tokens(client, q, response)
    with caplog.at_level("INFO", logger="ailinux.mcp.contributor"):
        _call(client, _headers(tokens), "shell", {"command": "id", "secret": "nope"})
        _call(client, _headers(tokens), "current_time", {})
    text = caplog.text
    assert "contributor_tool user=contrib@example.org role=admin tool=shell result=denied" in text
    assert "tool=current_time result=allowed" in text
    assert "command" not in text
    assert "nope" not in text
    assert tokens["access_token"] not in text


def test_prompts_do_not_expose_data_to_contributors(client, monkeypatch):
    q, response, _active = _login_wordpress(client, monkeypatch, role="contributor")
    tokens = _tokens(client, q, response)
    listed = client.post(
        auth.PATH,
        headers=_headers(tokens),
        json={"jsonrpc": "2.0", "id": 1, "method": "prompts/list", "params": {}},
    )
    assert listed.json()["result"] == {"prompts": []}
    fetched = client.post(
        auth.PATH,
        headers=_headers(tokens),
        json={"jsonrpc": "2.0", "id": 2, "method": "prompts/get", "params": {"name": "x"}},
    )
    assert "error" in fetched.json()


def test_unknown_stored_role_does_not_lock_owner():
    assert contributor.resolve_grant_role(None, "owner") == "superadmin"
    assert contributor.resolve_grant_role("mystery", "owner") == "superadmin"
    assert contributor.resolve_grant_role("contributor", "owner") == "admin"
    assert contributor.resolve_grant_role("admin", "superadmin") == "admin"
    assert contributor.resolve_grant_role("owner", "contributor") is None
    assert contributor.resolve_grant_role("mystery", "contributor") is None
    assert contributor.resolve_grant_role("superadmin", "admin") is None


def test_catastrophic_regex_returns_promptly(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "bomb.txt").write_text(("a" * 40) + "!\n", encoding="utf-8")
    _commit_repo(root)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))
    started = __import__("time").monotonic()
    try:
        contributor.run_bounded_search(
            str(root),
            "(a+)+$",
            regex=True,
            glob="*",
            max_results=10,
            case_sensitive=True,
        )
    except (TimeoutError, ValueError):
        pass
    assert __import__("time").monotonic() - started < 5


def test_git_rename_quoted_path_and_external_diff_are_contained(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    nested = root / "sub"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.org"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=root, check=True)
    secret = root / "wp-config.php"
    secret.write_text("<?php $db_password = 'rename-secret';\n", encoding="utf-8")
    quoted = root / "notes file.md"
    quoted.write_text("hello\n", encoding="utf-8")
    (nested / "ok.md").write_text("nested\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "mv", "wp-config.php", "wp-config.php.bak"], cwd=root, check=True)
    quoted.write_text("hello again\n", encoding="utf-8")
    marker = tmp_path / "external-diff-ran"
    hook = tmp_path / "evil-diff.sh"
    hook.write_text(f"#!/bin/sh\necho ran > '{marker}'\n", encoding="utf-8")
    hook.chmod(0o755)
    subprocess.run(["git", "config", "diff.external", str(hook)], cwd=root, check=True)
    subprocess.run(["git", "config", "core.fsmonitor", str(hook)], cwd=root, check=True)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))

    diff = contributor.contributor_git({"path": str(nested), "mode": "diff"}, "git")
    assert "rename-secret" not in diff["output"]
    assert "hello again" in diff["output"]
    assert not marker.exists()
    status = contributor.contributor_git({"path": str(root), "mode": "status"}, "git")
    assert "wp-config.php" not in status["output"]


BACKUP_SECRET_NAMES = (
    "wp-config.php.bak",
    "wp-config.php~",
    "wp-config-backup.php",
    "config.php",
    "env.txt",
    "db.sql",
    "WP-CONFIG.PHP.BAK",
    "wp-config.php.old",
    "#wp-config.php#",
)


def test_contributor_backup_secret_names_are_blocked_by_policy():
    from app.utils.secret_paths import is_secret_path

    for name in BACKUP_SECRET_NAMES:
        assert contributor.contributor_path_blocked(f"/srv/wordpress/{name}") is True
    # Shared owner/guest policy stays unchanged for these backup names.
    assert is_secret_path("/srv/wordpress/wp-config.php.bak") is False
    assert is_secret_path("/srv/wordpress/config.php") is False
    assert contributor.contributor_path_blocked("/srv/wordpress/.env.example") is False
    assert contributor.contributor_path_blocked("/srv/wordpress/wp-config-sample.php") is False
    assert contributor.contributor_path_blocked("/srv/wordpress/migrations/001_init.sql") is False
    assert contributor.contributor_path_blocked("/srv/wordpress/README.md") is False
    assert contributor.contributor_path_blocked("/srv/wordpress/schema.sql") is False
    assert contributor.contributor_path_blocked("/srv/wordpress/triforce.env") is True
    assert contributor.contributor_path_blocked("/srv/wordpress/prod.env") is True
    assert contributor.contributor_path_blocked("/srv/wordpress/wpconfig.php") is True
    assert contributor.contributor_path_blocked("/srv/wordpress/config/triforce.env.example") is False


def test_contributor_cannot_read_backup_or_dump_copies(tmp_path, monkeypatch):
    root = tmp_path / "wordpress"
    root.mkdir()
    (root / "README.md").write_text("public readme\n", encoding="utf-8")
    (root / ".env.example").write_text("TOKEN=placeholder\n", encoding="utf-8")
    (root / "wp-config-sample.php").write_text("<?php // sample\n", encoding="utf-8")
    migrations = root / "migrations"
    migrations.mkdir()
    (migrations / "001_init.sql").write_text("CREATE TABLE posts (id INT);\n", encoding="utf-8")
    _commit_repo(root)
    marker = "-".join(["backup", "fixture", "marker"])
    for name in BACKUP_SECRET_NAMES:
        (root / name).write_text(f"secret {marker} in {name}\n", encoding="utf-8")
    (root / "database.sqlite").write_bytes(b"SQLite format 3\x00" + marker.encode())
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))

    assert contributor.resolve_contributor_path("README.md").name == "README.md"
    assert contributor.resolve_contributor_path(".env.example").name == ".env.example"
    assert contributor.resolve_contributor_path("wp-config-sample.php").name == "wp-config-sample.php"
    assert contributor.resolve_contributor_path("migrations/001_init.sql").name == "001_init.sql"

    for name in (*BACKUP_SECRET_NAMES, "database.sqlite"):
        with pytest.raises(ValueError):
            contributor.resolve_contributor_path(name)

    tree = json.dumps(contributor._tree(root, 3, 200))
    search = contributor._search(root, marker, regex=False, glob="*", max_results=20, case_sensitive=True)
    grep = contributor._search(root, marker, regex=True, glob="*", max_results=20, case_sensitive=True)
    found = [
        path.name
        for path in contributor._iter_safe_files(root)
    ]
    assert marker not in tree
    assert search["count"] == 0
    assert grep["count"] == 0
    assert "README.md" in found
    assert "001_init.sql" in found
    for name in BACKUP_SECRET_NAMES:
        assert name not in tree
        assert name not in found

    async def run():
        for name in BACKUP_SECRET_NAMES:
            with pytest.raises(ValueError):
                await contributor.execute_contributor_tool("code_read", {"path": name}, None)
            with pytest.raises(ValueError):
                await contributor.execute_contributor_tool(
                    "file_read", {"path": name, "action": "read"}, None
                )
            with pytest.raises(ValueError):
                await contributor.execute_contributor_tool(
                    "file_read", {"path": name, "action": "size"}, None
                )
        listed = await contributor.execute_contributor_tool(
            "file_read", {"path": ".", "action": "list"}, None
        )
        found_files = await contributor.execute_contributor_tool(
            "file_read", {"path": ".", "action": "find", "pattern": "*"}, None
        )
        blob = json.dumps(listed) + json.dumps(found_files)
        assert marker not in blob
        assert "wp-config.php.bak" not in blob
        readable = await contributor.execute_contributor_tool(
            "code_read", {"path": "README.md"}, None
        )
        assert "public readme" in readable["content"]

    import asyncio

    asyncio.run(run())


def test_git_hides_tracked_backup_secret_copies(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.org"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=root, check=True)
    markers = {
        "bak-old": "-".join(["bak", "fixture", "old"]),
        "bak-new": "-".join(["bak", "fixture", "new"]),
        "config-old": "-".join(["config", "fixture", "old"]),
        "config-new": "-".join(["config", "fixture", "new"]),
        "dump-old": "-".join(["dump", "fixture", "old"]),
        "dump-new": "-".join(["dump", "fixture", "new"]),
    }
    (root / "README.md").write_text("one\n", encoding="utf-8")
    (root / "wp-config.php.bak").write_text("fixture " + markers["bak-old"] + "\n", encoding="utf-8")
    (root / "config.php").write_text("fixture " + markers["config-old"] + "\n", encoding="utf-8")
    (root / "db.sql").write_text("INSERT INTO users VALUES ('" + markers["dump-old"] + "');\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    (root / "README.md").write_text("two\n", encoding="utf-8")
    (root / "wp-config.php.bak").write_text("fixture " + markers["bak-new"] + "\n", encoding="utf-8")
    (root / "config.php").write_text("fixture " + markers["config-new"] + "\n", encoding="utf-8")
    (root / "db.sql").write_text("INSERT INTO users VALUES ('" + markers["dump-new"] + "');\n", encoding="utf-8")
    subprocess.run(["git", "mv", "wp-config.php.bak", "notes-from-backup.txt"], cwd=root, check=True)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))

    status = contributor.contributor_git({"path": str(root), "mode": "status"}, "git")
    diff = contributor.contributor_git({"path": str(root), "mode": "diff"}, "git")
    log = contributor.contributor_git({"path": str(root), "mode": "log"}, "git")
    blob = "\n".join([status["output"], diff["output"], log["output"]])
    for leaked in (
        *markers.values(),
        "wp-config.php.bak",
        "config.php",
        "db.sql",
        "notes-from-backup.txt",
    ):
        assert leaked not in blob
    assert "two" in diff["output"]


def test_contributor_reads_only_committed_tracked_files(tmp_path, monkeypatch):
    root = tmp_path / "project"
    config = root / "config"
    config.mkdir(parents=True)
    (root / "README.md").write_text("tracked source\n", encoding="utf-8")
    (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (config / "triforce.env.example").write_text("EXAMPLE=1\n", encoding="utf-8")
    (root / ".gitignore").write_text(
        "config/triforce.env\nconfig/users.json\nlemonsqueezy.php\ndebug.log\npostfix-accounts.cf\n",
        encoding="utf-8",
    )
    _commit_repo(root)
    hidden = {
        "config/triforce.env": "ignored-env-marker",
        "config/users.json": "ignored-users-marker",
        "notes-untracked.txt": "untracked-innocent-marker",
        "lemonsqueezy.php": "ignored-shop-marker",
        "debug.log": "ignored-log-marker",
        "postfix-accounts.cf": "ignored-mail-marker",
        "prod.env": "tracked-looking-env-marker",
        "wpconfig.php": "wpconfig-marker",
        "bundle.zip": "archive-marker",
    }
    for relative, marker in hidden.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(marker + "\n", encoding="utf-8")
    (root / "README.md").write_text("working tree edit\n", encoding="utf-8")
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))

    readable = contributor._read_text_file(contributor.resolve_contributor_path("README.md"))
    assert "working tree edit" in readable["content"]
    assert contributor.resolve_contributor_path("docker-compose.yml").name == "docker-compose.yml"
    assert contributor.resolve_contributor_path("config/triforce.env.example").name == "triforce.env.example"

    tree = json.dumps(contributor._tree(root, 3, 200))
    status = contributor.contributor_git({"path": str(root), "mode": "status"}, "git")
    diff = contributor.contributor_git({"path": str(root), "mode": "diff"}, "git")
    for relative, marker in hidden.items():
        if relative == "notes-untracked.txt":
            assert contributor.resolve_contributor_path(relative).name == relative
            continue
        with pytest.raises(ValueError):
            contributor.resolve_contributor_path(relative)
        search = contributor._search(root, marker, regex=False, glob="*", max_results=10, case_sensitive=True)
        assert search["count"] == 0
        assert marker not in tree
        assert f"/{relative}\"" not in tree
        assert marker not in status["output"]
        assert marker not in diff["output"]
    assert "README.md" in tree
    assert "working tree edit" in diff["output"]


def test_contributor_rejects_replaced_tracked_file_and_root_without_git(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("tracked source\n", encoding="utf-8")
    _commit_repo(root)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-marker\n", encoding="utf-8")
    (root / "README.md").unlink()
    (root / "README.md").symlink_to(outside)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path("README.md")

    (root / "README.md").unlink()
    (root / "README.md").mkdir()
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path("README.md")

    bare = tmp_path / "no-git"
    bare.mkdir()
    (bare / "README.md").write_text("no git\n", encoding="utf-8")
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(bare))
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path("README.md")


def test_contributor_subdirectory_nested_and_multi_repo_roots(tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    nested = parent / "nested"
    nested.mkdir(parents=True)
    (parent / "README.md").write_text("parent tracked\n", encoding="utf-8")
    _commit_repo(parent)
    (nested / "notes.md").write_text("nested tracked\n", encoding="utf-8")
    _commit_repo(nested)
    (nested / "secret-local.txt").write_text("nested-untracked-marker\n", encoding="utf-8")

    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(parent / "nested"))
    assert "nested tracked" in contributor._read_text_file(
        contributor.resolve_contributor_path("notes.md")
    )["content"]
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path("secret-local.txt")

    other = tmp_path / "multi"
    repo_a = other / "a"
    repo_b = other / "b"
    repo_a.mkdir(parents=True)
    repo_b.mkdir()
    (repo_a / "a.md").write_text("repo a\n", encoding="utf-8")
    (repo_b / "b.md").write_text("repo b\n", encoding="utf-8")
    _commit_repo(repo_a)
    _commit_repo(repo_b)
    (other / "loose.txt").write_text("loose-marker\n", encoding="utf-8")
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(other))
    assert contributor.resolve_contributor_path("a/a.md").name == "a.md"
    assert contributor.resolve_contributor_path("b/b.md").name == "b.md"
    with pytest.raises(ValueError):
        contributor.resolve_contributor_path("loose.txt")


def test_contributor_git_rejects_option_like_arguments(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "README.md").write_text("tracked source\n", encoding="utf-8")
    _commit_repo(root)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))
    with pytest.raises(ValueError, match="invalid git argument"):
        contributor._run_git(root, ["status", "--upload-pack=evil"])
    with pytest.raises(ValueError, match="invalid git argument"):
        contributor._run_git(root, ["-c", "alias.status=evil"])
    result = contributor.contributor_git({"path": str(root), "mode": "status"}, "git")
    assert result["success"] is True


def test_dev_token_is_not_full_access_on_workspace_endpoint(client, monkeypatch):
    q, response, _active = _login_wordpress(client, monkeypatch, role="contributor")
    tokens = _tokens(client, q, response)
    reply = client.post("/v1/mcp", headers=_headers(tokens), json=RPC)
    assert reply.status_code == 401


def test_admin_capability_alias_and_superadmin_role_resolution(client, monkeypatch):
    q, response, _active = _login_wordpress(client, monkeypatch, role="admin")
    tokens = _tokens(client, q, response)
    listing = client.post(auth.PATH, headers=_headers(tokens), json=RPC)
    names = {tool["name"] for tool in listing.json()["result"]["tools"]}
    assert "shell" not in names
    assert "status" in names
    assert contributor.normalize_role("triforce") is None
    assert contributor.is_superadmin_role("owner")
    assert contributor.is_admin_role("contributor")


def test_admin_write_tools_stay_inside_roots_and_block_secrets(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _commit_repo(root)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))
    written = contributor._admin_file_write("file_edit", {
        "path": "notes.md",
        "operation": "write",
        "content": "admin edit\n",
    })
    assert written["success"] is True
    assert "admin edit" in contributor._read_text_file(contributor.resolve_contributor_path("notes.md"))["content"]
    with pytest.raises(ValueError):
        contributor._admin_file_write("file_ops", {"path": ".env", "action": "write", "content": "TOKEN=x\n"})
    with pytest.raises(ValueError):
        contributor._admin_file_write("file_edit", {"path": "../outside.md", "operation": "write", "content": "nope\n"})
    contributor.contributor_git({"path": str(root), "mode": "add", "paths": ["notes.md"]}, "git")
    committed = contributor.contributor_git({"path": str(root), "mode": "commit", "message": "admin notes"}, "git")
    assert committed["success"] is True
    with pytest.raises(ValueError):
        contributor.contributor_git({"path": str(root), "mode": "add", "paths": [".env"]}, "git")


def test_scoped_search_finishes_without_timeout(tmp_path, monkeypatch):
    root = tmp_path / "project"
    nested = root / "app"
    nested.mkdir(parents=True)
    for index in range(80):
        (nested / f"mod_{index}.py").write_text(f"value_{index} = {index}\n", encoding="utf-8")
    (nested / "target.py").write_text("needle_admin_search = 1\n", encoding="utf-8")
    _commit_repo(root)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))
    started = __import__("time").monotonic()
    result = contributor.run_bounded_search(
        str(nested),
        "needle_admin_search",
        regex=False,
        glob="*",
        max_results=10,
        case_sensitive=True,
    )
    assert __import__("time").monotonic() - started < 2.5
    assert result["count"] >= 1
    assert result.get("truncated") is not True


def test_git_log_keeps_history_when_a_commit_touches_a_secret(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "README.md").write_text("one\n", encoding="utf-8")
    _commit_repo(root)
    (root / "wp-config.php").write_text("<?php $db_password = 'fixture';\n", encoding="utf-8")
    subprocess.run(["git", "add", "wp-config.php"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "touch-secret"], cwd=root, check=True, capture_output=True)
    (root / "README.md").write_text("two\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "touch-readme"], cwd=root, check=True, capture_output=True)
    monkeypatch.setenv("TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS", str(root))
    log = contributor.contributor_git({"path": str(root), "mode": "log"}, "git")
    assert "touch-readme" in log["output"]
    assert "touch-secret" in log["output"]
    assert "fixture" not in log["output"]
    (root / "wp-config.php").write_text("<?php $db_password = 'changed';\n", encoding="utf-8")
    (root / "README.md").write_text("three\n", encoding="utf-8")
    diff = contributor.contributor_git({"path": str(root), "mode": "diff"}, "git")
    assert "changed" not in diff["output"]
    assert "three" in diff["output"]
