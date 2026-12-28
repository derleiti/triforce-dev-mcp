import asyncio, pathlib, tempfile, unittest
from app.utils.triforce_logging import TriForceCentralLogger, TriForceLogEntry

def entry(i):
    return TriForceLogEntry(timestamp="2026-12-26T00:00:00Z", trace_id=str(i),
                            category="api", level="info", source="test", message="x"*50)

class RamBoundsTest(unittest.TestCase):
    def test_pending_bounded_and_dropped_counted(self):
        log = TriForceCentralLogger(log_dir=tempfile.mkdtemp(), buffer_size=100)
        for i in range(1000):
            log.queue_log(entry(i))
        self.assertEqual(len(log._pending), 100)
        self.assertEqual(len(log._buffer), 100)
        self.assertEqual(log._stats["dropped_pending"], 900)
        self.assertEqual(log._pending[-1].trace_id, "999")  # newest kept

    def test_flush_failure_requeue_stays_bounded(self):
        log = TriForceCentralLogger(log_dir=tempfile.mkdtemp(), buffer_size=50)
        blocker = pathlib.Path(tempfile.mkstemp()[1]); log.log_dir = blocker  # open() under a file fails
        for i in range(50):
            log.queue_log(entry(i))
        asyncio.run(log.force_flush())  # fails, requeues
        self.assertLessEqual(len(log._pending), 50)
        self.assertGreaterEqual(log._stats["errors"], 1)

    def test_flush_success_clears_pending(self):
        log = TriForceCentralLogger(log_dir=tempfile.mkdtemp(), buffer_size=100)
        for i in range(10):
            log.queue_log(entry(i))
        asyncio.run(log.force_flush())
        self.assertEqual(len(log._pending), 0)
        self.assertEqual(log._stats["total_flushed"], 10)

    def test_session_queue_bounded(self):
        from app.routes.mcp import _get_session, _mcp_sessions, _queue_tools_list_changed
        s = _get_session("ram-test-session")
        try:
            self.assertEqual(s["queue"].maxsize, 1000)
            s["initialized"] = True
            async def fill():
                for _ in range(1000):
                    s["queue"].put_nowait({"x": 1})
                return await _queue_tools_list_changed("ram-test-session")
            self.assertFalse(asyncio.run(fill()))  # full -> dropped, no block/growth
            self.assertEqual(s["queue"].qsize(), 1000)
        finally:
            _mcp_sessions.pop("ram-test-session", None)

    def test_write_fallback_store_bounded(self):
        from app.routes import mcp as m
        old = list(m._MCP_WRITE_FALLBACK_STORE)
        try:
            m._MCP_WRITE_FALLBACK_STORE.clear()
            for i in range(600):
                asyncio.run(m._store_mcp_write_fallback({"tool_name": "t", "arguments": {"i": i}}))
            self.assertEqual(len(m._MCP_WRITE_FALLBACK_STORE), 500)
            self.assertEqual(m._MCP_WRITE_FALLBACK_STORE[-1]["arguments"]["i"], 599)
        finally:
            m._MCP_WRITE_FALLBACK_STORE[:] = old

if __name__ == "__main__":
    unittest.main()
