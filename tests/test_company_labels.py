"""CompanyLabeler(A06-03) 검사. GMS는 대역으로 바꿔 네트워크 없이 돈다: python -B -m unittest discover -s tests -p test_company_labels.py -q"""

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.exceptions import RequestValidationError  # noqa: E402

import main  # noqa: E402
from main import LabelError, LabelRequest, company_labels, invalid_request, label_error  # noqa: E402

KEY = "test-key-never-logged"
REQUEST = LabelRequest(
    requestId="LB-00126380-20261211",
    company={"corpCode": "00126380", "stockCode": "005930", "name": "삼성전자", "industryCode": "264"},
    labelSet=["반도체", "휴대폰·가전"],
    evidence=[{"evidenceId": "E02", "field": None, "sourceId": "S1", "text": "DS 부문 | 111,066,000\nDX 부문 | 174,887,000"}],
)
SEGMENTS = [
    {"label": "반도체", "segmentName": "DS 부문", "revenue": "111,066,000", "unit": "백만원",
     "quote": "DS 부문 | 111,066,000", "evidenceId": "E02"},
    {"label": "휴대폰·가전", "segmentName": "DX 부문", "revenue": "174,887,000", "unit": "백만원",
     "quote": "DX 부문 | 174,887,000", "evidenceId": "E02"},
]


def gms_body(text, status="completed"):
    return {"status": status, "usage": {"input_tokens": 1200, "output_tokens": 300},
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}]}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class CompanyLabelsTest(unittest.TestCase):
    def call(self, reply=None, error=None, key=KEY):
        sent = {}

        def fake_urlopen(request, timeout):
            sent.update(url=request.full_url, timeout=timeout, auth=request.get_header("Authorization"),
                        payload=json.loads(request.data))
            if error:
                raise error
            return FakeResponse(json.dumps(reply).encode())

        env = {"GMS_KEY": key} if key else {}
        with patch.dict(os.environ, env, clear=True), patch.object(main, "urlopen", fake_urlopen):
            return company_labels(REQUEST), sent

    def assert_fails(self, code, **kwargs):
        with self.assertRaises(LabelError) as caught:
            self.call(**kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn(KEY, str(caught.exception))
        return caught.exception

    def test_labels_come_back_with_run_info(self):
        result, sent = self.call(gms_body(json.dumps({"segments": SEGMENTS, "rationale": "DS·DX 두 부문"})))
        self.assertEqual(result["segments"], SEGMENTS)
        self.assertEqual(result["rationale"], "DS·DX 두 부문")
        self.assertEqual(result["run"], {"model": "gpt-6-luna", "promptVersion": "labeler-v1",
                                         "usage": {"inputTokens": 1200, "outputTokens": 300}})
        self.assertEqual(sent["url"], "https://gms.ssafy.io/gmsapi/api.openai.com/v1/responses")
        self.assertEqual(sent["auth"], "Bearer " + KEY)
        self.assertLess(sent["timeout"], 120)
        payload = sent["payload"]
        self.assertEqual(payload["model"], "gpt-6-luna")
        self.assertFalse(payload["store"])
        schema = payload["text"]["format"]["schema"]["properties"]["segments"]["items"]["properties"]
        self.assertEqual(schema["label"]["enum"], ["반도체", "휴대폰·가전", "기타"])
        self.assertEqual(schema["evidenceId"]["enum"], ["E02"])
        self.assertIn("DS 부문 | 111,066,000", payload["input"])

    def test_missing_key_fails_without_calling(self):
        def must_not_call(*args, **kwargs):
            raise AssertionError("키가 없으면 GMS를 부르지 않는다")

        with patch.dict(os.environ, {}, clear=True), patch.object(main, "urlopen", must_not_call):
            with self.assertRaises(LabelError) as caught:
                company_labels(REQUEST)
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "LLM_UNAVAILABLE"))

    def test_unreachable_model_is_unavailable(self):
        for failure in (TimeoutError(), URLError(TimeoutError()), URLError("refused"),
                        HTTPError("u", 429, "busy", {}, io.BytesIO())):
            with self.subTest(failure=failure):
                self.assert_fails("LLM_UNAVAILABLE", error=failure)
        busy = self.assert_fails("LLM_UNAVAILABLE", error=HTTPError("u", 401, "inactive", {}, io.BytesIO()))
        self.assertIn("HTTP 401", busy.message)
        self.assert_fails("LLM_UNAVAILABLE", reply=gms_body("{}", status="incomplete"))

    def test_bad_output_is_invalid(self):
        outside = dict(SEGMENTS[0], label="자동차")
        wrong_evidence = dict(SEGMENTS[0], evidenceId="E99")
        for text in ("not json", json.dumps({"rationale": "x"}),
                     json.dumps({"segments": [outside], "rationale": "x"}),
                     json.dumps({"segments": [wrong_evidence], "rationale": "x"})):
            with self.subTest(text=text):
                error = self.assert_fails("OUTPUT_INVALID", reply=gms_body(text))
                self.assertEqual(error.status, 502)

    def test_errors_use_contract_shape(self):
        response = asyncio.run(label_error(None, LabelError(503, "LLM_UNAVAILABLE", "GMS 응답 없음")))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.body), {"error": {"code": "LLM_UNAVAILABLE", "message": "GMS 응답 없음"}})

        class Request:
            def __init__(self, path):
                self.url = type("Url", (), {"path": path})()

        invalid = RequestValidationError([{"loc": ("body", "labelSet"), "msg": "too short", "type": "too_short"}])
        response = asyncio.run(invalid_request(Request("/v1/company-labels"), invalid))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(json.loads(response.body)["error"]["code"], "INPUT_INVALID")
        other = asyncio.run(invalid_request(Request("/v1/small-evaluations"), invalid))
        self.assertIn("detail", json.loads(other.body))


if __name__ == "__main__":
    unittest.main()
