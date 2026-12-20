"""가짜 엔진 시나리오 스위치(M1-02) 검사: python -B -m unittest discover -s tests -p test_fake_scenarios.py -q"""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import FAKE_STATUSES, LargeRequest, SmallRequest, fake_large, fake_small  # noqa: E402

META = {"contractVersion": 2, "batchId": "2026-W50", "asOf": "2026-12-12T09:00:00+09:00",
        "variant": "D0", "timeMode": "STRICT"}
# 기본 상태가 COMPARABLE·DATA_INSUFFICIENT·JUDGMENT_DEFERRED·MINIMUM_CONDITION_FAILED인 기업이 모두 섞이도록 고른다
COMPANIES = ["005930", "000660", "035420", "005380", "051910", "006400", "068270", "105560", "055550", "012330"]


def default_status(company_id):
    return FAKE_STATUSES[sum(map(ord, company_id)) % len(FAKE_STATUSES)]


def run_week():
    """Small을 돌리고, 실패한 Small은 runStatus FAILED로 Large에 넘긴다(평가 서비스가 하는 것처럼)."""
    os.environ["GMS_KEY"] = ""  # 문구 채우기는 test_fake_gms_text.py가 본다
    entries = []
    for company_id in COMPANIES:
        entry = {"companyId": company_id, "expectedEvaluationId": f"EV-{company_id}",
                 "expectedSnapshotId": f"SN-{company_id}"}
        try:
            evaluation = fake_small(SmallRequest(meta=META, companyId=company_id, evaluationId=f"EV-{company_id}",
                                                 snapshotId=f"SN-{company_id}", snapshot={}))
            entry |= {"runStatus": "COMPLETED", "evaluation": evaluation}
        except Exception:
            entry |= {"runStatus": "FAILED", "evaluation": None}
        entries.append(entry)
    return entries, fake_large(LargeRequest(meta=META, selectionId="SEL-1", entries=entries))


class FakeScenarioTest(unittest.TestCase):

    def test_companies_cover_every_default_status(self):
        self.assertEqual(set(FAKE_STATUSES), {default_status(c) for c in COMPANIES})

    def test_without_a_scenario_the_fake_engine_selects_as_before(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FAKE_SCENARIO", None)
            entries, result = run_week()
        self.assertTrue(all(e["runStatus"] == "COMPLETED" for e in entries))
        self.assertEqual("SELECTED", result["batchResult"])
        self.assertTrue(result["publishable"])

    def test_no_candidates_makes_a_normal_zero_week(self):
        with patch.dict(os.environ, {"FAKE_SCENARIO": "NO_CANDIDATES"}):
            entries, result = run_week()
        self.assertTrue(all(e["runStatus"] == "COMPLETED" for e in entries))
        self.assertEqual(("FULL", "NO_CANDIDATES_AMONG_COMPARED"), (result["completion"], result["batchResult"]))
        self.assertTrue(result["normalZeroCandidates"])
        self.assertFalse(result["publishable"])
        self.assertEqual([], result["candidates"])
        self.assertEqual(len(COMPANIES), result["counts"]["compared"])

    def test_partial_fails_some_smalls_and_keeps_candidates_unpublishable(self):
        with patch.dict(os.environ, {"FAKE_SCENARIO": "PARTIAL"}):
            entries, result = run_week()
        failed = {e["companyId"] for e in entries if e["runStatus"] == "FAILED"}
        self.assertEqual({c for c in COMPANIES if default_status(c) == "JUDGMENT_DEFERRED"}, failed)
        self.assertEqual(("PARTIAL", "SELECTED"), (result["completion"], result["batchResult"]))
        self.assertFalse(result["publishable"])
        self.assertFalse(result["normalZeroCandidates"])
        self.assertEqual(len(failed), result["counts"]["failed"])

    def test_an_unknown_scenario_is_refused(self):
        with patch.dict(os.environ, {"FAKE_SCENARIO": "NO_CANDIDATE"}):
            with self.assertRaises(ValueError):
                fake_small(SmallRequest(meta=META, companyId="005930", evaluationId="EV-1", snapshotId="SN-1",
                                        snapshot={}))


if __name__ == "__main__":
    unittest.main()
