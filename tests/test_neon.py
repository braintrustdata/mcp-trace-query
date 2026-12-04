import json
import tempfile
import unittest
from pathlib import Path

from neon import MODEL, read_result
from tau2_report import summarize


class NeonTests(unittest.TestCase):
    def test_pi_charges_each_completed_assistant_message_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pi.jsonl"
            message = {"role": "assistant", "model": MODEL, "usage": {"input": 10, "cacheRead": 15, "output": 3},
                       "content": [{"type": "text", "text": '{"conversations": 2}'}]}
            events = [{"type": name, "message": message} for name in ("message_update", "message_end", "message_end", "turn_end")]
            path.write_text("\n".join(json.dumps(event) for event in events))
            answer, usage = read_result("pi", path, ["conversations"])
            self.assertEqual(answer, {"conversations": 2})
            self.assertEqual(usage, {"uncached_input": 20, "cached_input": 30, "output": 6})

    def test_antigravity_bills_cache_reads_and_keeps_failed_attempt_spend(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agy.json"
            path.write_text(json.dumps({"response": "no answer", "status": "error", "usage": {
                "input_tokens": 10, "cache_read_tokens": 70, "output_tokens": 8, "thinking_tokens": 3, "total_tokens": 18,
            }}))
            answer, usage = read_result("antigravity", path, ["conversations"])
            self.assertIsNone(answer)
            row = {"agent": "antigravity", "case": "no-connection-spend", "model": MODEL,
                   "usage": usage, "mcp_calls": 1, "payload_bytes": 12, "cost": 0.05, "seconds": 1}
            oracle = {"no-connection-spend": {"conversations": 2, "spend_usd": 1.5}}
            rows = [dict(row, answer=answer), dict(row, answer=oracle[row["case"]], exit_code=1)]
            result = summarize("antigravity", "braintrust", rows, oracle, None)
            self.assertEqual((result["correct"], result["model_tokens"], result["spend_per_correct_usd"]), (1, 176, 0.1))


class MeasuredMcpTests(unittest.TestCase):
    def test_scope_and_payload_accounting(self):
        import requests
        from unittest.mock import patch
        from neon_mcp import measured_endpoint

        upstream = requests.Response()
        upstream.status_code = 200
        upstream.headers["Content-Type"] = "text/event-stream"
        url = "https://example.invalid/mcp"
        with patch("neon_mcp.connection", return_value=(url, {}, {})), measured_endpoint("braintrust") as (local, counts):
            with requests.Session() as client, patch("neon_mcp.requests.post", return_value=upstream) as forward:
                def call(method, params):
                    return client.post(local, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=3)

                upstream._content = b'data: {"id":1,"result":{"tools":[{"name":"sql_query"},{"name":"delete"}]}}\n\n'
                self.assertEqual(call("tools/list", {}).json()["result"]["tools"], [{"name": "sql_query"}])
                self.assertEqual(call("tools/call", {"name": "delete"}).status_code, 403)
                upstream._content = 'data: {"id":1,"result":{"content":[{"type":"text","text":"42"}]}}\n\n'.encode()
                self.assertEqual(call("tools/call", {"name": "sql_query"}).status_code, 200)
                self.assertEqual(forward.call_count, 2)
                self.assertEqual(counts, {"discovered": True, "calls": 1, "bytes": 2, "incomplete": False})
