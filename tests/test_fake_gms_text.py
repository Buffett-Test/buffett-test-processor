"""가짜 엔진 문구를 GMS로 채우는 검사(M1 시연용). GMS는 대역으로 바꿔 네트워크 없이 돈다:
python -B -m unittest discover -s tests -p test_fake_gms_text.py -q"""

import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from main import LargeRequest, SmallRequest, fake_large, fake_small  # noqa: E402

META = {"contractVersion": 2, "batchId": "2026-W51", "asOf": "2026-12-19T09:00:00+09:00",
        "variant": "D0", "timeMode": "STRICT"}
ROW = "/sections/coreFinancials/rows/0"
SNAPSHOT = {
    "basis": {"currency": "KRW", "amountUnit": "WON", "consolidation": "CONSOLIDATED"},
    "sources": [{"sourceId": "S1"}],
    "fieldSources": {ROW: ["S1"]},
    "sections": {
        "businessOverview": {"summary": "메모리 반도체 DRAM·NAND를 만든다.", "evidenceId": "E04"},
        "coreFinancials": {"rows": [{"period": "2026Q3", "borrowings": 15799590000000, "totalEquity": 309087581000000}]},
        "valuation": {"close": 1165000, "annualMetrics": [{"name": "PER", "value": 19.2, "period": "FY2025"}]},
    },
}
SMALL_FIELDS = ["priceRationale", "assumptionImpact", "businessAndEarnings", "financesAndCashFlow", "hypothesis",
                "counterEvidence", "nextChecks", "withdrawalConditions", "reason", "keyUncertainty"]
LARGE_FIELDS = ["selectionReason", "priceBasis", "businessBasis", "keyRisks", "nextChecks", "shareSummary"]
COMPARABLE_ID = "005930"  # 기본 상태가 COMPARABLE인 기업


def gms_answer(fields, text="AI 서버용 메모리 수요가 이익을 끌어올렸다 [E04]"):
    body = {"status": "completed", "usage": {"input_tokens": 10, "output_tokens": 20},
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps({f: f"{f}: {text}" for f in fields}, ensure_ascii=False)}]}]}
    return io.BytesIO(json.dumps(body, ensure_ascii=False).encode())


def small(company_id=COMPARABLE_ID):
    return SmallRequest(meta=META, companyId=company_id, evaluationId=f"EV-{company_id}",
                        snapshotId=f"SN-{company_id}", snapshot=SNAPSHOT)


class FakeGmsTextTest(unittest.TestCase):

    def setUp(self):
        os.environ.pop("FAKE_SCENARIO", None)

    def test_the_company_is_comparable_by_default(self):
        self.assertEqual("COMPARABLE", main.FAKE_STATUSES[sum(map(ord, COMPARABLE_ID)) % len(main.FAKE_STATUSES)])

    def test_without_a_key_the_fake_text_stays_and_gms_is_not_called(self):
        with patch.dict(os.environ, {"GMS_KEY": ""}), patch("main.urlopen") as call:
            result = fake_small(small())
        call.assert_not_called()
        self.assertEqual("가짜 응답", result["thesis"]["hypothesis"])

    def test_the_evidence_excerpt_reads_in_korean_units(self):
        with patch.dict(os.environ, {"GMS_KEY": ""}):
            result = fake_small(small())
        self.assertEqual("차입금: 15.8조 원, 자본총계: 309.1조 원", result["evidence"][0]["excerpt"])

    def test_a_comparable_small_gets_gms_text_citing_only_its_own_evidence(self):
        with patch.dict(os.environ, {"GMS_KEY": "k"}), patch("main.urlopen", return_value=gms_answer(SMALL_FIELDS)) as call:
            result = fake_small(small())
        self.assertEqual(1, call.call_count)
        sent = json.loads(call.call_args.args[0].data)
        self.assertIn("메모리 반도체", sent["input"])
        thesis = result["thesis"]
        self.assertTrue(thesis["hypothesis"].startswith("hypothesis: AI 서버용"))
        self.assertNotIn("[E04]", json.dumps(result, ensure_ascii=False))
        self.assertTrue(thesis["businessAndEarnings"].endswith("[E01]"))
        self.assertTrue(result["valuation"]["priceRationale"].endswith("[E01]"))
        self.assertEqual("gpt-6-luna", result["run"]["model"])

    def test_a_small_that_cannot_be_a_candidate_does_not_call_gms(self):
        not_comparable = next(c for c in ("000660", "035420", "051910", "006400")
                              if main.FAKE_STATUSES[sum(map(ord, c)) % 5] != "COMPARABLE")
        with patch.dict(os.environ, {"GMS_KEY": "k"}), patch("main.urlopen") as call:
            fake_small(small(not_comparable))
        call.assert_not_called()

    def test_when_gms_fails_the_fake_text_is_kept(self):
        with patch.dict(os.environ, {"GMS_KEY": "k"}), patch("main.urlopen", side_effect=URLError("down")):
            result = fake_small(small())
        self.assertEqual("가짜 응답", result["thesis"]["hypothesis"])
        self.assertEqual("fake", result["run"]["model"])

    def test_large_candidates_get_gms_text_with_the_required_citation(self):
        with patch.dict(os.environ, {"GMS_KEY": ""}):
            evaluation = fake_small(small())
        entry = {"companyId": COMPARABLE_ID, "expectedEvaluationId": f"EV-{COMPARABLE_ID}",
                 "expectedSnapshotId": f"SN-{COMPARABLE_ID}", "runStatus": "COMPLETED", "evaluation": evaluation}
        with patch.dict(os.environ, {"GMS_KEY": "k"}), patch("main.urlopen", return_value=gms_answer(LARGE_FIELDS)) as call:
            result = fake_large(LargeRequest(meta=META, selectionId="SEL-1", entries=[entry]))
        self.assertEqual(1, call.call_count)
        candidate = result["candidates"][0]
        self.assertTrue(candidate["shareSummary"].startswith("shareSummary: AI 서버용"))
        self.assertTrue(candidate["selectionReason"].endswith(f"[{COMPARABLE_ID}/E01]"))
        self.assertNotIn("[E04]", json.dumps(candidate, ensure_ascii=False))
        self.assertTrue(result["publishable"])


if __name__ == "__main__":
    unittest.main()
