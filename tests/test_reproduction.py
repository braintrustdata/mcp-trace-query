import base64
import hashlib
import json
import secrets
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from tau2_investigation_cases import score
from tau2_mcp_run import agent_env, connection, endpoint


class EndpointTests(unittest.TestCase):
    # Hosted HTTPS must work while remote HTTP and embedded credentials must fail before keys are sent.
    def test_hosted_endpoint_policy(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(endpoint("TEST_URL", "https://example.com/mcp"), "https://example.com/mcp")
            self.assertEqual(endpoint("TEST_URL", "http://127.0.0.1:4400/mcp"), "http://127.0.0.1:4400/mcp")
            credential_url = urlsplit("https://example.com/mcp")._replace(netloc=f"{secrets.token_hex(8)}:{secrets.token_hex(8)}@example.com").geturl()
            for value in ("http://example.com/mcp", credential_url, "file:///tmp/mcp"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    endpoint("TEST_URL", value)

    # Both authentication schemes are passed as complete Authorization values, avoiding a double Bearer prefix.
    def test_langfuse_authentication(self):
        public_key, secret_key = secrets.token_hex(8), secrets.token_hex(16)
        with patch.dict("os.environ", {"LANGFUSE_PUBLIC_KEY": public_key, "LANGFUSE_SECRET_KEY": secret_key}, clear=True):
            _, headers, credentials = connection("langfuse")
            scheme, encoded = credentials[headers["Authorization"]].split(" ", 1)
            self.assertEqual(scheme, "Basic")
            self.assertEqual(base64.b64decode(encoded, validate=True).decode(), f"{public_key}:{secret_key}")
            with patch.dict("os.environ", {"TAU2_LANGFUSE_AUTH": "bearer"}):
                _, headers, credentials = connection("langfuse")
                self.assertEqual(credentials[headers["Authorization"]], f"Bearer {secret_key}")

    # Agent processes need their model login, not unrelated cloud or repository credentials.
    def test_agent_environment_excludes_unrelated_secrets(self):
        environment = {name: secrets.token_hex(16) for name in (
            "OPENAI_API_KEY", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "BRAINTRUST_API_KEY", "UNRELATED_PASSWORD",
        )}
        environment.update(PATH="/usr/bin", HOME="/tmp/test-home")
        with patch.dict("os.environ", environment, clear=True):
            self.assertEqual(agent_env(), {key: environment[key] for key in ("PATH", "HOME", "OPENAI_API_KEY")})


class PreparedFixtureTests(unittest.TestCase):
    # Real normalized fixtures must preserve the selected IDs, span counts, recorded costs, and a cross-span answer key.
    def test_public_fixture_matches_oracle(self):
        fixtures = sorted(Path("data").glob("fixture-4000/fixture.jsonl"))
        if not fixtures:
            self.skipTest("Prepare the public dataset fixtures first")
        for path in fixtures:
            with self.subTest(fixture=str(path)):
                cohort = json.loads(path.with_name("cohort.json").read_text())
                info = json.loads(path.with_name("fixture-info.json").read_text())
                ids = []
                spans = 0
                matched = 0
                spend = Decimal(0)
                with path.open() as stream:
                    for line in stream:
                        trace = json.loads(line)
                        ids.append(trace["traceId"])
                        children = trace["children"]
                        self.assertEqual(len({child["spanId"] for child in children}), len(children))
                        spans += 1 + len(children)
                        model_spend = sum((Decimal(str(child["usage"]["cost"])) for child in children if child.get("usage")), Decimal(0))
                        self.assertAlmostEqual(float(model_spend), trace["metadata"]["agent_cost_usd"], places=8)
                        if trace["metadata"]["domain"] == "telecom" and any(
                            child["name"] == "run_speed_test"
                            and child["metadata"].get("requestor") == "assistant"
                            and child["output"].get("content") == "Speed test failed: No Connection."
                            for child in children
                        ):
                            matched += 1
                            spend += Decimal(str(trace["metadata"]["agent_cost_usd"]))
                self.assertEqual(ids, cohort["trace_ids"])
                self.assertEqual(spans, cohort["span_count"])
                self.assertEqual(info["cohortSha256"], hashlib.sha256("\n".join(ids).encode()).hexdigest())
                self.assertTrue(score("no-connection-spend", {"conversations": matched, "spend_usd": float(spend), "note": ""}, cohort["answer_key"]))


if __name__ == "__main__":
    unittest.main()
