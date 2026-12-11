"""가짜 EvaluationEngine 자체 점검: python test_main.py"""
from unittest.mock import patch
from uuid import uuid4

from main import LabelRequest, company_labels, LargeRequest, SmallRequest, app, execute_job, fake_small, get_job, small_evaluations, batch_selections

META = {"contractVersion": 2, "batchId": "2026-W51", "asOf": "2026-12-17T18:00:00+09:00",
        "variant": "D0", "timeMode": "STRICT"}


def small(company_id):
    return SmallRequest(meta=META, companyId=company_id, evaluationId=f"EV-{company_id}",
                        snapshotId=f"SN-{company_id}", snapshot={})


class InMemoryJobs:
    """Run evaluator and HTTP contract assertions without a database."""

    def __init__(self):
        self.ids = {}
        self.jobs = {}

    def submit(self, kind, request_id, payload, *, error=None):
        key = (kind, request_id)
        if key not in self.ids:
            job_id = str(uuid4())
            self.ids[key] = job_id
            self.jobs[job_id] = {
                "jobId": job_id,
                "status": "FAILED" if error else "COMPLETED",
                "result": None if error else execute_job(kind, payload),
                "error": error,
            }
        return {"jobId": self.ids[key]}

    def get(self, job_id):
        return self.jobs.get(job_id)


if __name__ == "__main__":
    with patch.object(app.state, "jobs", InMemoryJobs()):
        # Small: 지표 5개, 상태가 기업마다 돌아감, 같은 evaluationId는 같은 jobId
        ids = [f"{i:06d}" for i in range(10)]
        results = [fake_small(small(c)) for c in ids]
        assert all(len(r["metrics"]) == 5 for r in results)
        assert len({r["comparability"]["status"] for r in results}) > 1
        first = small_evaluations(small("005930"))["jobId"]
        assert small_evaluations(small("005930"))["jobId"] == first
        assert get_job(first)["status"] == "COMPLETED"

        # Large: COMPLETED + COMPARABLE 앞의 최대 3곳이 후보, 집계 합계가 맞음
        entries = [{"companyId": r["companyId"], "expectedEvaluationId": r["evaluationId"],
                    "expectedSnapshotId": r["snapshotId"], "runStatus": "COMPLETED", "evaluation": r} for r in results]
        entries.append({"companyId": "999999", "expectedEvaluationId": "EV-999999", "expectedSnapshotId": "SN-999999",
                        "runStatus": "FAILED", "evaluation": None})
        job = batch_selections(LargeRequest(meta=META, selectionId="SEL-1", entries=entries))["jobId"]
        out = get_job(job)["result"]
        comparable = [r["companyId"] for r in results if r["comparability"]["status"] == "COMPARABLE"]
        assert [c["companyId"] for c in out["candidates"]] == comparable[:3]
        assert out["completion"] == "PARTIAL" and out["counts"]["failed"] == 1
        assert not out["publishable"]  # PARTIAL은 내부 검토용
        full = get_job(batch_selections(LargeRequest(meta=META, selectionId="SEL-3", entries=entries[:-1]))["jobId"])["result"]
        assert full["completion"] == "FULL" and full["publishable"]
        c = out["counts"]
        assert c["total"] == c["compared"] + sum(v for k, v in c.items() if k not in ("total", "compared", "selected"))

        # 운영 예시 large-job-failed.json: 빈 요청은 결과 없이 입력 오류로 종료한다.
        empty = get_job(batch_selections(LargeRequest(meta=META, selectionId="SEL-2", entries=[]))["jobId"])
        assert empty["status"] == "FAILED" and empty["result"] is None
        assert empty["error"]["code"] == "INPUT_INVALID"

        # 동시 모델 호출 수는 1~5개만 허용한다.
        from jobs import JobRunner
        assert JobRunner(None, execute_job).concurrency == 5
        for bad in (0, 6):
            try:
                JobRunner(None, execute_job, bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"concurrency {bad} must be rejected")

        # 가짜 CompanyLabeler: 표준 목록 안의 라벨 하나와 원문에 있는 인용
        label = company_labels(LabelRequest(requestId="LB-1", company={"name": "x"}, labelSet=["반도체", "기타"],
                                            evidence=[{"evidenceId": "E04", "text": "\n 회사는 반도체를 만든다\n"}]))
        seg = label["segments"][0]
        assert seg["label"] == "기타" and seg["quote"] == " 회사는 반도체를 만든다" and seg["revenue"] is None

        print("OK")
