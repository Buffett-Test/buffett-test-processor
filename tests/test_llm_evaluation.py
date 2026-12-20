"""실제 Small·Large 평가 검사. GMS는 대역이라 네트워크 없이 돈다:
python -B -m unittest discover -s tests -p test_llm_evaluation.py -q"""

from copy import deepcopy
from email.message import Message
from http.client import RemoteDisconnected
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import evaluation  # noqa: E402
import main  # noqa: E402
from jobs import JobFailure, JobRunner  # noqa: E402

KEY = "test-key-never-logged"
META = {"contractVersion": 2, "batchId": "2026-W51", "asOf": "2026-12-19T09:00:00+09:00",
        "variant": "D0", "timeMode": "STRICT"}
REVENUE = "/sections/coreFinancials/rows/0/revenue"
SUMMARY = "/sections/businessOverview/summary"
MACRO = "/sections/macroIndicators/items/0/value"


def source(source_id, available_by, **extra):
    return {"sourceId": source_id, "kind": "DART_REPORT", "versionId": f"v-{source_id}",
            "availability": {"method": "SOURCE_RECORD", "availableBy": available_by}, **extra}


def snapshot(company="005930"):
    def metric(name, value, unit, formula, **extra):
        return {"name": name, "value": value, "unit": unit, "period": "FY2025", "periodType": "FY",
                "scope": "연결 지배주주", "formula": formula, **extra}
    return {
        "companyId": company, "snapshotId": f"SN-{company}", "asOf": META["asOf"], "priceDate": "2026-12-18",
        "sources": [source("S1", "2026-11-17T00:00:00+09:00"), source("S2", "2026-12-19T08:00:00+09:00"),
                    source("S8", "2026-12-19T09:03:00+09:00")],
        "fieldSources": {"/sections/coreFinancials/rows/0": ["S1"], "/sections/businessOverview": ["S1"],
                         "/sections/valuation/annualMetrics": ["S1", "S2"], "/sections/valuation/marketCap": ["S2"],
                         "/sections/macroIndicators/items/0": ["S8"], "/sections/companyNews": ["S1"]},
        "sections": {
            "coreFinancials": {"presence": "PRESENT", "rows": [{"period": "FY2025", "periodType": "FY", "revenue": 1000}]},
            "businessOverview": {"presence": "PRESENT", "sourceIds": ["S1"], "summary": "당사는 반도체와\n완제품을 판매한다."},
            "valuation": {"marketCap": 5000, "sector": "반도체", "annualMetrics": [
                metric("PER", 12.345, "MULTIPLE", "시가총액 ÷ 순이익"),
                metric("PBR", 1.005, "MULTIPLE", "시가총액 ÷ 자본"),
                metric("ROE", 0.108483, "RATIO", "순이익 ÷ 평균 자본"),
                metric("FCF_YIELD", None, "RATIO", "(영업현금흐름 − 유형·무형자산 취득) ÷ 시가총액", reason="설비투자액 없음")]},
            "macroIndicators": {"items": [{"name": "기준금리", "value": 0.0325}]},
            "companyNews": {"items": [{"title": "내부 뉴스"}]},
        },
    }


def small_request(company="005930", **changes):
    return {"meta": META, "companyId": company, "evaluationId": f"EV-{company}", "snapshotId": f"SN-{company}",
            "snapshot": snapshot(company), "conditions": [], **changes}


def small_draft():
    return {
        "valuation": {"priceAttractiveness": "MIXED", "method": "연간 이익 배수",
                      "priceRationale": "이익 대비 낮은 편이다. [E01]", "assumptionImpact": "이익이 줄면 약해진다. [E11]"},
        "thesis": {"businessAndEarnings": "두 사업이 매출을 낸다. [E11, E12]", "financesAndCashFlow": "매출 [E11]",
                   "hypothesis": "유지된다. [E11]", "counterEvidence": "매출 편중 [E12]", "nextChecks": "다음 보고서",
                   "withdrawalConditions": "매출 감소", "conditionalOutlook": None},
        "comparability": {"status": "COMPARABLE", "reason": "근거가 있다.", "keyUncertainty": "수요", "conditionChecks": []},
        "evidence": [{"id": "E11", "paths": [REVENUE], "periodUnit": "FY2025 · 원", "excerpt": "매출 1000원"},
                     {"id": "E12", "paths": [SUMMARY], "periodUnit": "2026Q3", "excerpt": "반도체와 완제품을 판매한다."}],
    }


def large_request(*companies, failed=()):
    entries = []
    for company in companies:
        with gms(small_draft(), small_draft()):
            result = evaluation.evaluate("small", small_request(company))
        entries.append({"companyId": company, "expectedEvaluationId": f"EV-{company}",
                        "expectedSnapshotId": f"SN-{company}", "runStatus": "COMPLETED", "evaluation": result})
    entries += [{"companyId": c, "expectedEvaluationId": f"EV-{c}", "expectedSnapshotId": f"SN-{c}",
                 "runStatus": "FAILED", "evaluation": None} for c in failed]
    return {"meta": META, "selectionId": "SEL-1", "conditions": [], "entries": entries}


def large_draft(selected, rejected=()):
    def cite(company):
        return f"근거가 있다. [{company}/E01]"
    return {
        "summaryReason": "사업 이익이 고른 기업을 골랐습니다.", "boundary": "이익의 지속성이 갈랐다.",
        "verdicts": [{"companyId": c, "verdict": "CANDIDATE", "reason": cite(c)} for c in selected]
        + [{"companyId": c, "verdict": "NOT_APPLICABLE", "reason": cite(c)} for c in rejected],
        "candidates": [{"companyId": c, "shareSummary": "살펴볼 만합니다.",
                        **{f: cite(c) for f in ("selectionReason", "priceBasis", "businessBasis", "keyRisks", "nextChecks")}}
                       for c in selected],
    }


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class gms:
    """Queue of replies: a draft, raw text, a full body or an exception. Records the sent payloads."""

    def __init__(self, *replies, key=KEY):
        self.replies, self.sent, self.slept = list(replies), [], []
        self.patches = [patch.dict(os.environ, {"GMS_KEY": key}), patch.object(evaluation, "sleep", self.slept.append),
                        patch.object(evaluation.OPENER, "open", self.open)]

    def open(self, request, timeout):
        self.sent.append(json.loads(request.data))
        if not self.replies:
            raise AssertionError("unexpected model call")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if not (isinstance(reply, dict) and "status" in reply):
            text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
            reply = {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 10},
                     "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}
        return Reply(json.dumps(reply).encode())

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *args):
        for p in self.patches:
            p.stop()


def http_error(code, retry_after=None):
    headers = Message()
    if retry_after:
        headers["Retry-After"] = retry_after
    return HTTPError("https://gms", code, "refused", headers, io.BytesIO())


class SmallEvaluationTests(unittest.TestCase):
    def run_small(self, *replies, request=None):
        with gms(*replies) as model:
            result = evaluation.evaluate("small", request or small_request())
        self.assertFalse(model.replies, "every queued reply must be used")
        return result, model

    def fail_small(self, code, *replies, request=None):
        with gms(*replies) as model, self.assertRaises(JobFailure) as caught:
            evaluation.evaluate("small", request or small_request())
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn(KEY, str(caught.exception))
        self.assertFalse(model.replies)
        return model

    def test_draft_then_review_fills_code_owned_fields(self):
        result, model = self.run_small(small_draft(), small_draft())
        self.assertEqual([call["model"] for call in model.sent], ["gpt-6-luna"] * 2)
        self.assertTrue(all(call["text"]["format"]["strict"] and call["store"] is False for call in model.sent))
        self.assertIn("검증 대상 초안", model.sent[1]["input"])
        for key in ("meta", "companyId", "evaluationId", "snapshotId"):
            self.assertEqual(result[key], small_request()[key])
        self.assertEqual(result["comparability"]["timeStatus"], "VERIFIED")
        self.assertIsNone(result["valuation"]["valueRange"])
        self.assertEqual(result["run"]["usage"], {"inputTokens": 200, "outputTokens": 20})
        references = {item["id"]: item["references"] for item in result["evidence"]}
        self.assertEqual(references["E11"], [{"sourceId": "S1", "path": REVENUE}])
        self.assertIn("[E11] [E12]", result["thesis"]["businessAndEarnings"])

    def test_metrics_come_from_the_snapshot(self):
        metrics = {m["name"]: m for m in self.run_small(small_draft(), small_draft())[0]["metrics"]}
        self.assertEqual({n: m["value"] for n, m in metrics.items()},
                         {"PER": 12.35, "PBR": 1.01, "ROE": 10.85, "FCF_YIELD": None})
        self.assertEqual((metrics["ROE"]["unit"], metrics["ROE"]["period"], metrics["ROE"]["scope"]),
                         ("%", "FY2025", "연결 지배주주"))
        self.assertEqual((metrics["FCF_YIELD"]["valueType"], metrics["FCF_YIELD"]["method"]),
                         ("NOT_AVAILABLE", "설비투자액 없음"))

    def test_metric_evidence_shows_the_inputs_only_when_they_reproduce_the_value(self):
        def request(**changes):
            made = small_request()
            sections, sources = made["snapshot"]["sections"], made["snapshot"]["fieldSources"]
            sections["valuation"]["marketCap"] = 2_704_921_730_720
            for metric, value in zip(sections["valuation"]["annualMetrics"], (8.974316, 0.472601, 0.052986, 0.177626)):
                metric["value"] = value
            sections["valuation"]["annualMetrics"][3]["scope"] = "연결"
            sections["coreFinancials"]["rows"] = [
                {"period": "FY2025", "periodType": "FY", "revenue": 1000, "netIncomeControlling": 301_407_000_000,
                 "equityControlling": 5_723_482_000_000, "cfo": 702_652_000_000, "capex": 222_187_000_000, **changes},
                {"period": "FY2024", "periodType": "FY", "equityControlling": 5_653_383_000_000}]
            sources["/sections/coreFinancials/rows/1"] = ["S1"]
            return made

        def evidence(made):
            return {item["id"]: item for item in self.run_small(small_draft(), small_draft(), request=made)[0]["evidence"]}

        shown = evidence(request())
        self.assertEqual([shown[f"E0{n}"]["excerpt"] for n in range(1, 5)], [
            "PER 8.97배 = 시가총액 2조 7,049억원 ÷ FY2025 순이익 3,014억원 (연결 지배주주)",
            "PBR 0.47배 = 시가총액 2조 7,049억원 ÷ FY2025 기말 자본 5조 7,235억원 (연결 지배주주)",
            "ROE 5.3% = FY2025 순이익 3,014억원 ÷ 기초 자본 5조 6,534억원과 기말 자본 5조 7,235억원의 평균 (연결 지배주주)",
            "FCF_YIELD 17.76% = (FY2025 영업현금흐름 7,027억원 − 유형·무형자산 취득 2,222억원) ÷ 시가총액 2조 7,049억원 (연결)",
        ])
        self.assertIn({"sourceId": "S2", "path": "/sections/valuation/marketCap"}, shown["E01"]["references"])
        self.assertIn({"sourceId": "S1", "path": "/sections/coreFinancials/rows/0/netIncomeControlling"}, shown["E01"]["references"])
        for other in (999, None):
            with self.subTest(net_income=other):
                kept = evidence(request(netIncomeControlling=other))["E01"]
                self.assertEqual(kept["excerpt"], "PER 8.97배 = 시가총액 ÷ 순이익 (연결 지배주주)")
                self.assertEqual({ref["path"] for ref in kept["references"]}, {"/sections/valuation/annualMetrics/0/value"})

    def test_input_leaves_out_late_unmapped_and_news_fields(self):
        _, model = self.run_small(small_draft(), small_draft())
        text = model.sent[0]["input"]
        self.assertIn(REVENUE, text)
        for hidden in (MACRO, "/sections/valuation/sector", "companyNews", "내부 뉴스", "sourceIds"):
            self.assertNotIn(hidden, text)

    def test_derived_source_needs_every_input_available(self):
        request = small_request()
        request["snapshot"]["sources"].append(source("S9", "2026-12-19T08:00:00+09:00", kind="DERIVED", inputSourceIds=["S8"]))
        request["snapshot"]["fieldSources"][REVENUE] = ["S9"]
        self.assertNotIn(REVENUE, evaluation.citable_facts(request["snapshot"], META["asOf"])[0])

    def test_a_bad_reference_is_repaired_with_the_reason(self):
        bad = small_draft()
        bad["evidence"][0]["paths"] = [MACRO]
        _, model = self.run_small(bad, bad, small_draft())
        self.assertIn(MACRO, model.sent[2]["input"].split("검증 실패 사유")[1])

    def test_an_unused_bad_evidence_item_is_dropped(self):
        draft = small_draft()
        draft["evidence"].append({"id": "E13", "paths": ["/nowhere"], "periodUnit": "", "excerpt": "x"})
        result, _ = self.run_small(draft, draft)
        self.assertNotIn("E13", [item["id"] for item in result["evidence"]])

    def test_blocking_problems_fail_after_one_repair(self):
        def change(path, value):
            draft = small_draft()
            target = draft
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            return draft
        cases = {
            "unknown citation": change(("thesis", "nextChecks"), "확인 [E99]"),
            "reserved id": change(("evidence", 0, "id"), "E01"),
            "unassessable but comparable": change(("valuation", "priceAttractiveness"), "UNASSESSABLE"),
            "no price citation": change(("valuation", "priceRationale"), "낮다."),
            "blank": change(("thesis", "hypothesis"), " "),
            "unrequested condition": change(("comparability", "conditionChecks"),
                                            [{"conditionId": "C9", "result": "MET", "evidenceIds": ["E11"]}]),
        }
        for name, draft in cases.items():
            with self.subTest(name):
                self.fail_small("VERIFICATION_FAILED", draft, draft, draft)

    def test_malformed_output_fails_after_one_repair(self):
        incomplete = {"status": "incomplete", "usage": {}, "output": []}
        self.fail_small("OUTPUT_INVALID", "{}", "not json", incomplete)

    def test_a_false_quote_is_replaced_by_the_source_text(self):
        draft = small_draft()
        draft["evidence"][1]["excerpt"] = "없는 문장"
        result, _ = self.run_small(draft, draft, draft)
        self.assertEqual(result["evidence"][-1]["excerpt"], "당사는 반도체와 완제품을 판매한다.")

    def test_a_false_quote_becomes_the_closest_passage_not_the_beginning(self):
        original = ("담보로 제공된 자산의 내역은 다음과 같습니다.\n토지 | 50,236,252,553 | (주)우리은행 |\n" + "그 밖의 약정은 없습니다.\n" * 40
                    + "사용이 제한된 예금의 내역은 다음과 같습니다.\n단기금융상품 | (주)하나은행 | 13,542,382,080 | 차입금 담보 |\n"
                    + "소송은 없습니다.\n" * 40)
        facts = {"/a": original}
        item = {"id": "E11", "paths": ["/a"], "excerpt": "사용이 제한된 단기금융상품 135억원, 차입금 담보"}
        quoted = evaluation.closest_passage(item, facts)
        self.assertIn("단기금융상품 | (주)하나은행 | 13,542,382,080 | 차입금 담보", quoted)
        self.assertNotIn("토지", quoted)
        self.assertLessEqual(len(quoted), 302)
        self.assertIn(quoted.strip("…"), evaluation.same_text(original))
        # One long line without sentence ends is still searched to its end, and no overlap falls back to the beginning.
        long = {"/a": "가나 " * 300 + "영업권 손상 " + "다라 " * 300}
        self.assertIn("영업권 손상", evaluation.closest_passage({**item, "excerpt": "영업권의 손상"}, long))
        self.assertTrue(evaluation.closest_passage({**item, "excerpt": "xyz"}, facts).startswith("담보로 제공된"))

    def test_a_common_metric_restated_as_other_evidence_is_sent_back(self):
        restated, fixed = small_draft(), small_draft()
        restated["evidence"][0]["paths"].append("/sections/valuation/annualMetrics/2/value")
        with gms(restated, restated, fixed) as calls:
            evaluation.evaluate("small", small_request())
        self.assertIn("근거 E11이 확정 지표 ROE", calls.sent[2]["input"])
        # Wording, not a wrong fact: the company is kept when the repair does not help.
        with gms(restated, restated, restated) as calls:
            result = evaluation.evaluate("small", small_request())
        self.assertEqual(3, len(calls.sent))
        self.assertEqual("COMPARABLE", result["comparability"]["status"])

    def test_conditions_must_be_answered_and_agree_with_the_status(self):
        condition = {"conditionId": "C1", "target": "ALL", "criterion": "매출이 있다", "requiredEvidence": "매출"}
        request = small_request(conditions=[condition, {**condition, "conditionId": "C2", "target": "000660"}])
        met = small_draft()
        met["comparability"]["conditionChecks"] = [{"conditionId": "C1", "result": "MET", "evidenceIds": ["E11"]}]
        result, _ = self.run_small(met, met, request=request)
        self.assertEqual(result["comparability"]["conditionChecks"], met["comparability"]["conditionChecks"])
        violated = deepcopy(met)
        violated["comparability"]["conditionChecks"][0]["result"] = "VIOLATED"
        self.fail_small("VERIFICATION_FAILED", violated, violated, violated, request=request)
        self.fail_small("VERIFICATION_FAILED", small_draft(), small_draft(), small_draft(), request=request)

    def test_mismatched_snapshot_is_rejected_without_a_call(self):
        for key, value in (("companyId", "000660"), ("snapshotId", "SN-other"), ("asOf", "2026-12-12T09:00:00+09:00")):
            with self.subTest(key):
                request = small_request()
                request["snapshot"][key] = value
                self.fail_small("INPUT_INVALID", request=request)

    def test_refusals_are_retried_but_ambiguous_calls_are_not(self):
        _, model = self.run_small(http_error(429, "7"), URLError(ConnectionRefusedError()), small_draft(), small_draft())
        self.assertEqual(model.slept[0], 7)
        self.fail_small("LLM_UNAVAILABLE", *[http_error(429)] * 3)
        self.fail_small("LLM_UNAVAILABLE", http_error(401))
        self.fail_small("LLM_UNAVAILABLE", http_error(500))
        self.fail_small("LLM_RESULT_LOST", TimeoutError())
        self.fail_small("LLM_RESULT_LOST", RemoteDisconnected())

    def test_missing_key_fails_without_a_call(self):
        with gms(key="") as model, self.assertRaises(JobFailure) as caught:
            evaluation.evaluate("small", small_request())
        self.assertEqual((caught.exception.code, model.sent), ("LLM_UNAVAILABLE", []))


class LargeEvaluationTests(unittest.TestCase):
    def test_counts_and_flags_are_computed_by_code(self):
        request = large_request("005930", "000660")
        with gms(large_draft(["005930"], ["000660"])) as model:
            result = evaluation.evaluate("large", request)
        self.assertEqual(model.sent[0]["model"], "gpt-6-sol")
        self.assertEqual((result["completion"], result["batchResult"], result["publishable"]), ("FULL", "SELECTED", True))
        self.assertEqual((result["counts"]["compared"], result["counts"]["selected"]), (2, 1))
        self.assertEqual(result["candidates"][0]["evaluationId"], "EV-005930")

    def test_one_failed_company_makes_the_batch_partial(self):
        request = large_request("005930", failed=["000660"])
        with gms(large_draft(["005930"])):
            result = evaluation.evaluate("large", request)
        self.assertEqual((result["completion"], result["publishable"], result["counts"]["failed"]), ("PARTIAL", False, 1))

    def test_normal_zero(self):
        request = large_request("005930")
        with gms(large_draft([], ["005930"])):
            result = evaluation.evaluate("large", request)
        self.assertEqual((result["normalZeroCandidates"], result["publishable"]), (True, False))

    def test_nothing_comparable_needs_no_call(self):
        with gms() as model:
            result = evaluation.evaluate("large", large_request(failed=["000660"]))
        self.assertEqual((result["batchResult"], model.sent), ("NO_COMPARABLE", []))

    def test_duplicate_companies_invalidate_the_batch_without_a_call(self):
        request = large_request("005930")
        request["entries"] *= 2
        with gms():
            result = evaluation.evaluate("large", request)
        self.assertEqual((result["completion"], result["batchResult"]), ("INVALID", "INVALID_INPUT"))

    def test_a_document_that_does_not_match_its_entry_is_reviewed_not_compared(self):
        def change(*keys, value):
            def apply(evaluation):
                target = evaluation
                for key in keys[:-1]:
                    target = target[key]
                target[keys[-1]] = value
            return apply

        check = [{"conditionId": "C1", "result": "VIOLATED", "evidenceIds": ["E11"]}]
        cases = {
            "company": change("companyId", value="035420"),
            "evaluation": change("evaluationId", value="EV-old"),
            "snapshot": change("snapshotId", value="SN-old"),
            "meta": change("meta", value={**META, "batchId": "2026-W50"}),
            "time": change("comparability", "timeStatus", value="UNVERIFIED"),
            "no evidence": change("evidence", value=[]),
            "missing evidence": lambda evaluation: evaluation.pop("evidence"),
            "missing thesis": lambda evaluation: evaluation.pop("thesis"),
            "reference without a path": change("evidence", 0, "references", value=[{"sourceId": "S1"}]),
            "reference without a source": change("evidence", 0, "references", value=[{"sourceId": "", "path": "/a"}]),
            "failed without a violated condition": change("comparability", "status", value="MINIMUM_CONDITION_FAILED"),
            "check for no approved condition": change("comparability", "conditionChecks", value=check),
        }
        for name, apply in cases.items():
            with self.subTest(name):
                request = large_request("005930", "000660")
                apply(request["entries"][1]["evaluation"])
                with gms(large_draft(["005930"])) as model:
                    result = evaluation.evaluate("large", request)
                self.assertEqual([(row["companyId"], row["status"]) for row in result["notCompared"]],
                                 [("000660", "REVIEW_REQUIRED")])
                self.assertEqual((result["completion"], result["counts"]["compared"]), ("PARTIAL", 1))
                self.assertNotIn('"companyId":"000660"', model.sent[0]["input"])

    def test_condition_results_must_rest_on_linked_evidence_before_large(self):
        condition = {"conditionId": "C1", "target": "005930", "criterion": "매출이 있다", "requiredEvidence": "매출"}

        def outcome(result, status, evidence_ids=("E11",), references=None):
            request = large_request("005930", "000660")
            request["conditions"] = [condition]
            document = request["entries"][0]["evaluation"]
            document["comparability"] |= {"status": status, "conditionChecks": [
                {"conditionId": "C1", "result": result, "evidenceIds": list(evidence_ids)}]}
            if references is not None:
                next(item for item in document["evidence"] if item["id"] == "E11")["references"] = references
            with gms(large_draft(["000660"] + ["005930"] * (status == "COMPARABLE"))):
                rows = evaluation.evaluate("large", request)
            return next((row["status"] for row in rows["notCompared"]), "COMPARED")

        self.assertEqual(outcome("MET", "COMPARABLE"), "COMPARED")
        self.assertEqual(outcome("VIOLATED", "MINIMUM_CONDITION_FAILED"), "MINIMUM_CONDITION_FAILED")
        self.assertEqual(outcome("INSUFFICIENT", "DATA_INSUFFICIENT", ()), "DATA_INSUFFICIENT")
        self.assertEqual(outcome("VIOLATED", "DATA_INSUFFICIENT"), "REVIEW_REQUIRED")
        self.assertEqual(outcome("MET", "MINIMUM_CONDITION_FAILED"), "REVIEW_REQUIRED")
        self.assertEqual(outcome("VIOLATED", "MINIMUM_CONDITION_FAILED", ("E99",)), "REVIEW_REQUIRED")
        self.assertEqual(outcome("VIOLATED", "MINIMUM_CONDITION_FAILED", references=[{"path": "/a"}]), "REVIEW_REQUIRED")

    def test_an_incomplete_condition_is_never_dropped_silently(self):
        condition = {"conditionId": "C1", "target": "ALL", "criterion": "매출이 있다", "requiredEvidence": "매출"}
        for key in condition:
            with self.subTest(key):
                broken = [{k: v for k, v in condition.items() if k != key}]
                with gms() as model:
                    result = evaluation.evaluate("large", {**large_request("005930"), "conditions": broken})
                    with self.assertRaises(JobFailure) as caught:
                        evaluation.evaluate("small", small_request(conditions=broken))
                self.assertEqual((result["batchResult"], caught.exception.code, model.sent), ("INVALID_INPUT", "INPUT_INVALID", []))

    def test_invalid_selections_are_repaired_once(self):
        request = large_request("005930", "000660")
        good = large_draft(["005930"], ["000660"])
        missing = large_draft(["005930"])
        unknown = deepcopy(good)
        unknown["candidates"][0]["priceBasis"] = "낮다. [005930/E77]"
        uncited = deepcopy(good)
        uncited["candidates"][0]["keyRisks"] = "위험"
        advice = deepcopy(good)
        advice["candidates"][0]["shareSummary"] = "매수를 추천합니다."
        split = deepcopy(good)
        split["candidates"] = []
        for name, bad in {"missing": missing, "unknown": unknown, "uncited": uncited, "advice": advice, "split": split}.items():
            with self.subTest(name):
                with gms(bad, good) as model:
                    self.assertTrue(evaluation.evaluate("large", request)["publishable"])
                self.assertIn("검증 실패 사유", model.sent[1]["input"])
                with gms(bad, bad), self.assertRaises(JobFailure) as caught:
                    evaluation.evaluate("large", request)
                self.assertEqual(caught.exception.code, "VERIFICATION_FAILED")

    def test_more_than_three_candidates_is_invalid(self):
        companies = ["000001", "000002", "000003", "000004"]
        request = large_request(*companies)
        bad = large_draft(companies)
        with gms(bad, bad), self.assertRaises(JobFailure):
            evaluation.evaluate("large", request)


class EngineTests(unittest.TestCase):
    def test_fake_engine_stays_the_default(self):
        with patch.dict(os.environ, {"GMS_KEY": KEY}), gms() as model:
            os.environ.pop("PROCESSOR_ENGINE", None)
            self.assertEqual(main.execute_job("small", small_request())["run"]["model"], "fake")
        self.assertEqual(model.sent, [])

    def test_gms_engine_is_explicit_and_unknown_names_fail(self):
        with patch.dict(os.environ, {"PROCESSOR_ENGINE": "gms"}), gms(small_draft(), small_draft()):
            self.assertEqual(main.execute_job("small", small_request())["run"]["model"], "gpt-6-luna")
        with patch.dict(os.environ, {"PROCESSOR_ENGINE": "gsm"}), self.assertRaises(ValueError):
            main.engine()

    def test_runner_keeps_the_failure_code(self):
        class Jobs:
            def finish(self, connection, job_id, *, result, error):
                self.saved = (result, error)

        for raised, code in ((JobFailure("LLM_UNAVAILABLE", "거절"), "LLM_UNAVAILABLE"), (KeyError("x"), "OUTPUT_INVALID")):
            jobs = Jobs()

            def execute(kind, payload):
                raise raised
            runner = JobRunner(jobs, execute)
            runner.slots.acquire()
            with self.assertLogs("jobs", "ERROR"):
                runner.call(None, "job", "small", {})
            self.assertEqual((jobs.saved[0], jobs.saved[1]["code"]), (None, code))


if __name__ == "__main__":
    unittest.main()
