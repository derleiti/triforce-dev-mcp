"""One-post moderation contract. The forum and WordPress are always mocked."""

import json
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests
from fastapi import HTTPException, Request

from app.mcp import flarum_tools as flarum
from app.services import dev_oauth


def request_for(method="dev_oauth", *, path="/v1/mcp/triforce", full=True, user="moderator@example.invalid"):
    request = Request({
        "type": "http", "method": "POST", "path": path, "headers": [],
        "client": ("127.0.0.1", 1234), "server": ("test", 80), "scheme": "http",
    })
    request.state.mcp_auth_method = method
    request.state.mcp_auth_full_access = full
    request.state.mcp_auth_user = user
    return request


def reply_document(post_id="42", *, number=2, content_type="comment"):
    return {"data": {
        "type": "posts", "id": post_id, "attributes": {"number": number, "contentType": content_type},
        "relationships": {"discussion": {"data": {"type": "discussions", "id": "5"}}},
    }}


class FlarumDeletePostTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.target = "http://127.0.0.1:9080/api/posts/42"
        self.headers = flarum._headers(token="test-forum-credential", user_id=11)
        self.lookup = Mock(status_code=200, headers={"Content-Type": flarum.JSON_API_MIME})
        self.lookup.json.return_value = reply_document()
        self.get = Mock(return_value=self.lookup)
        self.delete = Mock(return_value=Mock(status_code=204))
        self.config = patch.multiple(
            flarum, FLARUM_API="http://127.0.0.1:9080/api/", FLARUM_TOKEN="test-forum-credential",
            ADMIN_USER_ID=11,
        )
        self.http = patch.multiple(flarum.requests, get=self.get, delete=self.delete)
        self.config.start()
        self.http.start()
        self.addCleanup(self.config.stop)
        self.addCleanup(self.http.stop)

    async def test_owner_dev_deletes_one_verified_reply(self):
        for post_id in (42, "42"):
            with self.subTest(post_id=post_id):
                self.get.reset_mock()
                self.delete.reset_mock()
                with self.assertLogs(flarum.logger.name, level="INFO") as logs:
                    result = await flarum.handle_flarum_delete_post({"post_id": post_id}, request_for())
                self.assertEqual(result, {"success": True, "post_id": 42, "status_code": 204})
                self.get.assert_called_once_with(
                    self.target, headers=self.headers, params={"include": "discussion"},
                    timeout=flarum.TIMEOUT, allow_redirects=False,
                )
                self.delete.assert_called_once_with(
                    self.target, headers=self.headers, timeout=flarum.TIMEOUT, allow_redirects=False,
                )
                log = " ".join(logs.output)
                self.assertIn(f"actor={flarum.flarum_delete_post_actor(request_for())}", log)
                self.assertIn("post_id=42 outcome=deleted", log)
                self.assertNotIn("moderator@example.invalid", log)
                self.assertNotIn("test-forum-credential", log)

    async def test_no_request_guest_member_internal_or_incomplete_context_denied(self):
        cases = [
            None, request_for("public_guest"), request_for("jwt"), request_for("basic"),
            request_for("bearer"), request_for("explicit-local-bypass"),
            request_for(full=False), request_for(full=1), request_for(user=""),
            request_for(path="/v1/mcp"),
        ]
        for request in cases:
            result = await flarum.handle_flarum_delete_post({"post_id": 42}, request)
            self.assertEqual(result["code"], "forbidden")
        self.get.assert_not_called()
        self.delete.assert_not_called()

    async def test_rejects_noncanonical_ids_and_extra_fields_without_logging_values(self):
        invalid = [None, {}, {"post_id": 42, "count": 2}, {"post_id": True}, {"post_id": 42.0},
                   {"post_id": 0}, {"post_id": -1}, {"post_id": "042"}, {"post_id": "+42"},
                   {"post_id": "42\n"}, {"post_id": [42]}, {"post_id": "１２"},
                   {"post_id": "sample-invalid-not-to-log"}, {"post_id": 2**63}]
        with self.assertLogs(flarum.logger.name, level="WARNING") as logs:
            for params in invalid:
                result = await flarum.handle_flarum_delete_post(params, request_for())
                self.assertEqual(result["code"], "invalid_post_id")
        self.assertNotIn("sample-invalid-not-to-log", " ".join(logs.output))
        self.get.assert_not_called()
        self.delete.assert_not_called()

    async def test_refuses_initial_ambiguous_evidence_or_non_reply(self):
        no_relation = reply_document()
        del no_relation["data"]["relationships"]
        for document in [
            reply_document(number=1), reply_document(number=True), reply_document(number="2"),
            reply_document(content_type="discussionRenamed"), reply_document(post_id="43"),
            no_relation, {"data": []}, {}, {**reply_document(), "errors": [{}]},
        ]:
            with self.subTest(document=document):
                self.lookup.json.return_value = document
                result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
                self.assertEqual(result["code"], "not_verified_reply")
        self.delete.assert_not_called()

    async def test_metadata_rejection_or_network_error_never_deletes(self):
        for status in (301, 404, 503):
            self.lookup.status_code = status
            result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
            self.assertEqual(result["code"], "metadata_rejected")
            self.assertEqual(result["status_code"], status)
        self.lookup.json.assert_not_called()
        self.lookup.status_code = 200
        self.lookup.headers = {"Content-Type": "text/html"}
        result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
        self.assertEqual(result["code"], "not_verified_reply")
        self.lookup.headers = {"Content-Type": flarum.JSON_API_MIME}
        self.lookup.json.side_effect = ValueError("private upstream body")
        result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
        self.assertEqual(result["code"], "not_verified_reply")
        self.get.side_effect = requests.Timeout("private upstream detail")
        result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
        self.assertEqual(result["code"], "metadata_unavailable")
        self.delete.assert_not_called()

    async def test_unconfirmed_delete_never_reports_success_or_retries(self):
        for status in (200, 202, 302, 403, 404, 500):
            self.delete.reset_mock()
            self.delete.return_value = Mock(status_code=status)
            result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
            self.assertIs(result["success"], False)
            self.assertEqual(result["code"], "deletion_unconfirmed")
            self.assertEqual(result["status_code"], status)
            self.delete.assert_called_once()
        self.delete.reset_mock()
        self.delete.side_effect = requests.Timeout("private upstream detail")
        with self.assertLogs(flarum.logger.name, level="WARNING") as logs:
            result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
        self.assertIn("Check the post before retrying.", result["error"])
        self.assertNotIn("private upstream detail", " ".join(logs.output))
        self.delete.assert_called_once()

    async def test_missing_server_credential_denies_before_any_http(self):
        with patch.object(flarum, "FLARUM_TOKEN", None):
            result = await flarum.handle_flarum_delete_post({"post_id": 42}, request_for())
        self.assertEqual(result["code"], "not_configured")
        self.get.assert_not_called()
        self.delete.assert_not_called()


class FlarumDeleteAuthenticatorTest(unittest.IsolatedAsyncioTestCase):
    async def test_wordpress_admin_revocation_within_cache_ttl(self):
        identity = {"provider": "wordpress", "email": "moderator@example.invalid",
                    "uid": 11, "ticket": "synthetic-ticket"}
        row = (json.dumps({"identity": identity, "client_id": "test-client"}),)
        cursor = SimpleNamespace(fetchone=lambda: row)

        @contextmanager
        def fake_db():
            yield SimpleNamespace(execute=lambda *args: cursor)

        def fresh_request():
            req = request_for(None, full=False, user=None)
            req.scope["headers"] = [(b"authorization", b"Bearer " + b"A" * 43)]
            return req

        # The first verified request is eligible, but a revocation is enforced
        # on the very next call even though the same stored bearer is presented.
        wordpress = AsyncMock(side_effect=[{"uid": 11}, HTTPException(403, "revoked")])
        with patch.object(dev_oauth, "transaction", fake_db), patch.object(dev_oauth, "wordpress", wordpress):
            allowed = fresh_request()
            await dev_oauth.authenticate(allowed)
            self.assertIsNotNone(flarum.flarum_delete_post_actor(allowed))
            for key in list(dev_oauth._admin_cache):
                dev_oauth._admin_cache[key] = 0
            blocked = fresh_request()
            with self.assertRaises(HTTPException):
                await dev_oauth.authenticate(blocked)
            self.assertIsNone(flarum.flarum_delete_post_actor(blocked))
        self.assertEqual(wordpress.await_count, 2)


class FlarumDeleteMcpContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_dev_catalog_and_requested_dispatch_can_offer_the_tool(self):
        from app.mcp.handlers_v4 import get_tool_handler
        from app.mcp.tool_registry_unified import get_canonical_all_tools
        from app.routes import mcp

        name = flarum.FLARUM_DELETE_POST_TOOL
        self.assertNotIn(name, mcp.MCP_HANDLERS)
        self.assertNotIn(name, flarum.FLARUM_TOOL_HANDLERS)
        self.assertIsNone(get_tool_handler(name))
        self.assertIsNone(mcp._legacy_direct_tool_handler(name))
        self.assertNotIn(name, {spec["name"] for spec in get_canonical_all_tools()})
        for request in (None, request_for(path="/v1/mcp"), request_for("public_guest"), request_for("jwt")):
            listed = await mcp.handle_tools_list({"inventory": "all"}, request)
            self.assertNotIn(name, {spec["name"] for spec in listed["tools"]})
            self.assertNotIn(name, json.dumps(listed.get("inventories")))
            result = await mcp.handle_tools_call({"name": name, "arguments": {"post_id": 42}}, request)
            self.assertTrue(result["isError"])

        listed = await mcp.handle_tools_list({"inventory": "forum"}, request_for())
        tools = {spec["name"]: spec for spec in listed["tools"]}
        self.assertIn("flarum_post_get", tools)
        self.assertIn(name, tools)
        self.assertIs(tools[name]["annotations"]["destructiveHint"], True)
        self.assertIs(tools[name]["annotations"]["idempotentHint"], False)
        self.assertIn(name, json.dumps(listed["inventories"]))

    async def test_aliases_and_dynamic_wrapper_cannot_reach_generic_dispatch(self):
        from app.routes import mcp

        name = flarum.FLARUM_DELETE_POST_TOOL
        with patch.object(mcp, "call_v4_tool", new=AsyncMock()) as v4, patch.object(
            mcp, "handle_flarum_delete_post", new=AsyncMock()
        ) as delete:
            for alias in (name, "flarum.delete.post", "triforce_flarum_delete_post"):
                arguments = {"tool_name": alias, "params": {"post_id": "synthetic-sensitive-input"}}
                with self.assertRaisesRegex(ValueError, "dedicated tools/call"):
                    await mcp.handle_execute_mcp_tool(arguments)
                call = {"name": "execute_mcp_tool", "arguments": arguments}
                self.assertEqual(mcp._mcp_protocol_log_params("tools/call", call), {"name": "execute_mcp_tool"})
                self.assertTrue((await mcp.handle_tools_call(call, request_for()))["isError"])
                if alias != name:
                    call = {"name": alias, "arguments": arguments["params"]}
                    self.assertEqual(mcp._mcp_protocol_log_params("tools/call", call), {"name": name})
                    self.assertTrue((await mcp.handle_tools_call(call, request_for()))["isError"])
            v4.assert_not_awaited()
            delete.assert_not_awaited()

    async def test_streamable_protocol_does_not_log_unvalidated_arguments(self):
        from app.routes import mcp
        from app.utils.triforce_logging import multi_logger

        name = flarum.FLARUM_DELETE_POST_TOOL
        params = {"name": name, "arguments": {"post_id": "synthetic-sensitive-input", "secret": "fake-secret"}}
        with patch.object(multi_logger, "log_mcp", new=AsyncMock()) as audit:
            reply = await mcp._process_mcp_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
                request_for(), None,
            )
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(audit.await_args.args[1], {"name": name})
        self.assertNotIn("synthetic-sensitive-input", json.dumps(reply))
        self.assertNotIn("fake-secret", json.dumps(reply))
