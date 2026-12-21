"""GMS 키 여러 개(GMS_KEY=키1,키2): GMS가 거절하면 다음 키로 넘어가고, 넘어간 키를 계속 쓴다.
python -B -m unittest discover -s tests -p test_gms_keys.py -q"""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import evaluation  # noqa: E402
from jobs import JobFailure  # noqa: E402
import main  # noqa: E402
from test_company_labels import FakeResponse, REQUEST, SEGMENTS, gms_body  # noqa: E402
from test_llm_evaluation import gms, http_error, small_draft, small_request  # noqa: E402

KEYS = "first-key-never-logged, second-key-never-logged"


class keyed_gms(gms):
    """test_llm_evaluation의 GMS 대역에 보낸 키 기록을 더한다."""

    def __init__(self, *replies):
        super().__init__(*replies, key=KEYS)
        self.keys = []

    def open(self, request, timeout):
        self.keys.append(request.get_header("Authorization").removeprefix("Bearer "))
        return super().open(request, timeout)


class EvaluationKeysTest(unittest.TestCase):
    def setUp(self):
        evaluation.GMS_KEY_INDEX[0] = 0

    def evaluate(self, *replies):
        with keyed_gms(*replies) as model, self.assertLogs("uvicorn.error.evaluation", "INFO") as logs:
            try:
                evaluation.evaluate("small", small_request())
                code = "COMPLETED"
            except JobFailure as failure:
                code = failure.code
        self.assertFalse(model.replies)
        for key in ("first-key-never-logged", "second-key-never-logged"):
            self.assertNotIn(key, "\n".join(logs.output))
        return code, model

    def test_a_refused_key_moves_to_the_next_and_stays_there(self):
        code, model = self.evaluate(http_error(402), small_draft(), small_draft())
        self.assertEqual(code, "COMPLETED")
        self.assertEqual(model.keys, ["first-key-never-logged"] + ["second-key-never-logged"] * 2)
        self.assertEqual(model.slept, [])
        _, model = self.evaluate(small_draft(), small_draft())
        self.assertEqual(model.keys, ["second-key-never-logged"] * 2)

    def test_rate_limits_switch_before_waiting(self):
        code, model = self.evaluate(http_error(429, "7"), small_draft(), small_draft())
        self.assertEqual((code, model.slept), ("COMPLETED", []))

    def test_when_every_key_is_refused_the_call_is_unavailable(self):
        code, model = self.evaluate(http_error(401), http_error(403))
        self.assertEqual((code, len(model.sent)), ("LLM_UNAVAILABLE", 2))

    def test_calls_that_may_have_been_charged_never_switch(self):
        for reply in (http_error(502), http_error(504), TimeoutError()):
            with self.subTest(reply):
                evaluation.GMS_KEY_INDEX[0] = 0
                code, model = self.evaluate(reply)
                self.assertEqual((code, model.keys), ("LLM_RESULT_LOST", ["first-key-never-logged"]))


class LabelKeysTest(unittest.TestCase):
    def setUp(self):
        evaluation.GMS_KEY_INDEX[0] = 0

    def label(self, *replies):
        keys, queue = [], list(replies)

        def fake_urlopen(request, timeout):
            keys.append(request.get_header("Authorization").removeprefix("Bearer "))
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return FakeResponse(main.json.dumps(reply).encode())

        with patch.dict(os.environ, {"GMS_KEY": KEYS}), patch.object(main, "urlopen", fake_urlopen):
            try:
                main.company_labels(REQUEST)
                return "OK", keys
            except main.LabelError as error:
                self.assertNotIn("never-logged", str(error))
                return error.code, keys

    def test_a_refused_key_moves_to_the_next_and_stays_there(self):
        answer = gms_body(main.json.dumps({"segments": SEGMENTS, "rationale": "두 부문"}))
        self.assertEqual(self.label(http_error(402), answer),
                         ("OK", ["first-key-never-logged", "second-key-never-logged"]))
        self.assertEqual(self.label(answer), ("OK", ["second-key-never-logged"]))

    def test_when_every_key_is_refused_the_call_is_unavailable(self):
        self.assertEqual(self.label(http_error(401), http_error(401)),
                         ("LLM_UNAVAILABLE", ["first-key-never-logged", "second-key-never-logged"]))

    def test_a_network_failure_does_not_switch(self):
        self.assertEqual(self.label(URLError("down")), ("LLM_UNAVAILABLE", ["first-key-never-logged"]))


if __name__ == "__main__":
    unittest.main()
