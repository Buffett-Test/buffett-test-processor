"""Offline ASGI contract checks for the current fake EvaluationEngine."""

import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import main
from test_main import InMemoryJobs


APPROVED_COMMIT = "cd132848e664fc6d089ad7501d1bff04ee11ab16"
EXAMPLES_PATH = "docs/architecture/examples"
CONTRACT_DOCS = (
    "docs/architecture/EvaluationEngine_API.md",
    "docs/architecture/스냅샷_스키마.md",
    "docs/architecture/시스템구조.md",
    "test/평가_입출력_계약.md",
)
WORKSPACE = Path(__file__).resolve().parents[1]


def load_approved_examples():
    default_root = WORKSPACE.parent / "buffett-test-architecture"
    root = Path(os.environ.get("BUFFETT_CONTRACT_ROOT", default_root)).resolve()
    if not (root / ".git").exists():
        raise ValueError("Set BUFFETT_CONTRACT_ROOT to the approved architecture checkout.")

    # Trust only the selected checkout for this read-only Git invocation.
    try:
        tree = subprocess.run(
            [
                "git", "--no-optional-locks", "-c", f"safe.directory={root.as_posix()}",
                "-C", str(root), "ls-tree", "-r", "-z", APPROVED_COMMIT, "--",
                *CONTRACT_DOCS, EXAMPLES_PATH,
            ],
            check=True,
            capture_output=True,
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Could not read the approved architecture commit with Git.") from exc

    loaded = {}
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.decode("utf-8").split("\t", 1)
        mode, kind, blob_id = metadata.split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise ValueError(f"Expected a regular file in the approved commit: {path}")
        source = root / path
        if not source.is_file() or not source.resolve().is_relative_to(root):
            raise ValueError(f"Missing or out-of-checkout contract file: {path}")
        content = source.read_bytes()
        # Accept Git's CRLF checkout conversion without ignoring other changes.
        for data in (content, content.replace(b"\r\n", b"\n")):
            header = f"blob {len(data)}\0".encode("ascii")
            if hashlib.sha1(header + data).hexdigest() == blob_id:
                loaded[path] = data
                break
        else:
            raise ValueError(f"Contract file differs from {APPROVED_COMMIT}: {path}")

    missing_docs = set(CONTRACT_DOCS) - loaded.keys()
    if missing_docs or f"{EXAMPLES_PATH}/README.md" not in loaded:
        raise ValueError("The approved checkout is missing required contract sources.")
    return {
        Path(path).name: json.loads(data)
        for path, data in loaded.items()
        if path.startswith(f"{EXAMPLES_PATH}/") and path.endswith(".json")
    }


async def request(method, path, body=None):
    """Call the ASGI app directly without binding a port or making a network request."""
    messages = []
    request_sent = False

    async def receive():
        nonlocal request_sent
        if request_sent:
            return {"type": "http.disconnect"}
        request_sent = True
        content = json.dumps(body).encode("utf-8") if body is not None else b""
        return {"type": "http.request", "body": content, "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    await main.app(scope, receive, send)
    content = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    return messages[0]["status"], json.loads(content)


class EvaluationContractTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.examples = load_approved_examples()

    def setUp(self):
        self.enterContext(patch.object(main.app.state, "jobs", InMemoryJobs()))

    async def submit_and_read(self, route, fixture, accepted_fixture, completed_fixture):
        request_data = self.examples[fixture]
        expected_job = self.examples[completed_fixture]
        status, accepted = await request("POST", route, request_data)
        self.assertEqual(status, 202)
        self.assertEqual(set(accepted), set(self.examples[accepted_fixture]))
        job_id = accepted["jobId"]
        self.assertIsInstance(job_id, str)
        self.assertTrue(job_id)
        self.assertEqual(await request("POST", route, request_data), (202, accepted))

        status, job = await request("GET", f"/v1/jobs/{job_id}")
        self.assertEqual(status, 200)
        self.assertEqual(set(job), set(expected_job))
        self.assertEqual(job["jobId"], job_id)
        self.assertEqual(job["status"], expected_job["status"])
        self.assertEqual(job["error"], expected_job["error"])
        if expected_job["result"] is None:
            self.assertIsNone(job["result"])
        else:
            self.assertEqual(job["result"]["meta"], request_data["meta"])
        return job["result"], expected_job["result"]

    async def small_result(self):
        return await self.submit_and_read(
            "/v1/small-evaluations", "small-request.json",
            "small-accepted.json", "small-job-completed.json",
        )

    async def large_result(self, suffix=""):
        return await self.submit_and_read(
            "/v1/batch-selections", f"large-request{suffix}.json",
            "large-accepted.json", f"large-job-completed{suffix}.json",
        )

    async def assert_large_result(self, suffix):
        actual, expected = await self.large_result(suffix)
        fields = (
            "selectionId", "completion", "batchResult", "normalZeroCandidates", "publishable",
        )
        differences = {
            key: (expected[key], actual[key]) for key in fields if expected[key] != actual[key]
        }
        self.assertEqual(set(actual["counts"]), set(expected["counts"]))
        differences.update(
            {f"counts.{key}": (value, actual["counts"][key])
             for key, value in expected["counts"].items() if value != actual["counts"][key]}
        )
        self.assertFalse(differences, f"Large differences (expected, actual): {differences}")
        for key in ("candidates", "verdicts", "notCompared"):
            self.assertCountEqual(
                [(item["companyId"], item["evaluationId"], item.get("status"),
                  item.get("verdict")) for item in actual[key]],
                [(item["companyId"], item["evaluationId"], item.get("status"),
                  item.get("verdict")) for item in expected[key]],
            )

    async def test_small_acceptance_lookup_and_metric_names(self):
        actual, expected = await self.small_result()
        for key in ("companyId", "evaluationId", "snapshotId"):
            self.assertEqual(actual[key], expected[key])
        self.assertCountEqual(
            [metric["name"] for metric in actual["metrics"]],
            [metric["name"] for metric in expected["metrics"]],
        )

    async def test_small_evidence_includes_condition_references(self):
        actual, expected = await self.small_result()
        condition = expected["comparability"]["conditionChecks"][0]
        evidence_id = condition["evidenceIds"][0]
        evidence = {record["id"]: record for record in actual["evidence"]}
        self.assertIn(evidence_id, evidence)
        refs = evidence[evidence_id].get("references")
        self.assertIsInstance(refs, list, f"{evidence_id} must carry sourceId/path references")
        expected_evidence = next(record for record in expected["evidence"]
                                 if record["id"] == evidence_id)
        required = {
            (ref["sourceId"], ref["path"]) for ref in expected_evidence["references"]
            if ref["path"].rsplit("/", 1)[-1] in {"borrowings", "totalEquity"}
        }
        actual_refs = {(ref["sourceId"], ref["path"]) for ref in refs}
        missing_refs = required - actual_refs
        self.assertFalse(missing_refs, f"Missing condition references: {missing_refs}")

    async def test_large_passes_approved_conditions_to_evaluator(self):
        with patch.object(main, "fake_large", wraps=main.fake_large) as evaluate:
            await self.large_result()
        evaluate.assert_called_once()
        request_model = evaluate.call_args.args[0]
        conditions = request_model.model_dump(mode="json").get("conditions")
        self.assertIsNotNone(conditions, "Large input dropped the approved conditions")
        self.assertEqual(conditions, self.examples["large-request.json"]["conditions"])

    async def test_large_reviews_a_document_missing_an_applicable_condition_check(self):
        fixture = "large-request-full.json"
        request_data = deepcopy(self.examples[fixture])
        request_data["entries"][0]["evaluation"]["comparability"]["conditionChecks"] = []
        with patch.dict(self.examples, {fixture: request_data}):
            actual, _ = await self.large_result("-full")
        self.assertEqual(actual["completion"], "PARTIAL")
        self.assertEqual(actual["counts"]["reviewRequired"], 1)
        self.assertEqual(actual["notCompared"][0]["status"], "REVIEW_REQUIRED")
        self.assertFalse(actual["publishable"])

    async def test_large_does_not_treat_unassessable_price_as_a_normal_zero(self):
        fixture = "large-request-zero.json"
        request_data = deepcopy(self.examples[fixture])
        request_data["entries"][0]["evaluation"]["valuation"]["priceAttractiveness"] = "UNASSESSABLE"
        with patch.dict(self.examples, {fixture: request_data}):
            actual, _ = await self.large_result("-zero")
        self.assertEqual(actual["completion"], "PARTIAL")
        self.assertEqual(actual["counts"]["reviewRequired"], 1)
        self.assertFalse(actual["normalZeroCandidates"])

    async def test_small_does_not_report_met_using_an_unmapped_input(self):
        fixture = "small-request.json"
        request_data = deepcopy(self.examples[fixture])
        path = "/sections/coreFinancials/rows/0/totalEquity"
        request_data["snapshot"]["fieldSources"][path] = ["unknown-source"]
        with patch.dict(self.examples, {fixture: request_data}):
            actual, _ = await self.small_result()
        self.assertEqual(actual["comparability"]["status"], "DATA_INSUFFICIENT")
        self.assertEqual(actual["comparability"]["conditionChecks"][0]["result"], "INSUFFICIENT")
        self.assertNotIn(path, {ref["path"] for ref in actual["evidence"][0]["references"]})

    async def test_large_full_matches_fixture(self):
        await self.assert_large_result("-full")

    async def test_large_zero_matches_fixture(self):
        await self.assert_large_result("-zero")

    async def test_large_empty_batch_matches_failed_job_fixture(self):
        fixture = "large-request-full.json"
        request_data = {**self.examples[fixture], "entries": []}
        with (
            patch.dict(self.examples, {fixture: request_data}),
            patch.object(main, "fake_large", wraps=main.fake_large) as evaluate,
        ):
            await self.submit_and_read(
                "/v1/batch-selections", fixture, "large-accepted.json", "large-job-failed.json",
            )
        evaluate.assert_not_called()

    async def test_small_and_large_request_ids_are_scoped_by_kind(self):
        small = self.examples["small-request.json"]
        large = {**self.examples["large-request-full.json"], "selectionId": small["evaluationId"]}
        small_route = "/v1/small-evaluations"
        large_route = "/v1/batch-selections"
        small_status, small_job = await request("POST", small_route, small)
        large_status, large_job = await request("POST", large_route, large)
        self.assertEqual((small_status, large_status), (202, 202))
        self.assertNotEqual(small_job["jobId"], large_job["jobId"])
        self.assertEqual(await request("POST", small_route, small), (202, small_job))
        self.assertEqual(await request("POST", large_route, large), (202, large_job))

    async def test_large_partial_matches_review_required_count(self):
        await self.assert_large_result("")
