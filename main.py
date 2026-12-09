import uuid

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="buffett-test-processor")

# ponytail: 메모리 저장. 재시작하면 작업이 사라짐. 실제 AI 연결(B06) 때 필요하면 DB로.
JOBS: dict[str, dict] = {}
JOB_BY_REQUEST_ID: dict[str, str] = {}

FAKE_STATUSES = ["COMPARABLE", "COMPARABLE", "DATA_INSUFFICIENT", "JUDGMENT_DEFERRED", "MINIMUM_CONDITION_FAILED"]
METRICS = ["PER", "PBR", "ROE", "FCF_YIELD", "NET_DEBT_TO_EBITDA"]


class SmallRequest(BaseModel):
    meta: dict
    companyId: str
    evaluationId: str
    snapshotId: str
    snapshot: dict
    conditions: list = []


class LargeRequest(BaseModel):
    meta: dict
    selectionId: str
    entries: list[dict]


@app.get("/health")
def health():
    return {"status": "UP"}


def fake_small(req: SmallRequest) -> dict:
    status = FAKE_STATUSES[sum(map(ord, req.companyId)) % len(FAKE_STATUSES)]
    return {
        "meta": req.meta,
        "companyId": req.companyId,
        "evaluationId": req.evaluationId,
        "snapshotId": req.snapshotId,
        "valuation": {
            "priceAttractiveness": "MIXED" if status == "COMPARABLE" else "UNASSESSABLE",
            "method": "가짜 구현",
            "priceRationale": "가짜 응답 [E01]",
            "assumptionImpact": "가짜 응답",
            "valueRange": None,
        },
        "metrics": [
            {"name": m, "value": None, "period": None, "unit": None, "scope": None,
             "valueType": "NOT_AVAILABLE", "method": "가짜 구현", "evidenceIds": []}
            for m in METRICS
        ],
        "thesis": {
            "businessAndEarnings": "가짜 응답 [E01]",
            "financesAndCashFlow": "가짜 응답",
            "hypothesis": "가짜 응답",
            "counterEvidence": "가짜 응답",
            "nextChecks": "가짜 응답",
            "withdrawalConditions": "가짜 응답",
            "conditionalOutlook": None,
        },
        "comparability": {
            "status": status,
            "timeStatus": "VERIFIED",
            "reason": "가짜 응답",
            "keyUncertainty": "가짜 응답",
            "conditionChecks": [
                {"conditionId": c.get("conditionId"), "result": "MET", "evidenceIds": ["E01"]}
                for c in req.conditions
            ],
        },
        "evidence": [
            {"id": "E01", "source": "가짜", "availability": "가짜", "periodUnit": "가짜", "excerpt": "가짜"}
        ],
        "run": {"model": "fake", "promptVersion": "fake", "usage": {"inputTokens": 0, "outputTokens": 0}},
    }


def fake_large(req: LargeRequest) -> dict:
    comparable, not_compared = [], []
    for e in req.entries:
        ev = e.get("evaluation") or {}
        status = (ev.get("comparability") or {}).get("status")
        if e.get("runStatus") == "COMPLETED" and status == "COMPARABLE":
            comparable.append(e)
        else:
            run_status = e.get("runStatus")
            not_compared.append({
                "companyId": e.get("companyId"),
                "evaluationId": e.get("expectedEvaluationId") if run_status == "COMPLETED" else None,
                "status": status if run_status == "COMPLETED" else run_status,
                "reason": "가짜 응답",
            })

    picked = comparable[:3]
    count = lambda s: sum(1 for n in not_compared if n["status"] == s)
    failed, not_evaluated = count("FAILED"), count("NOT_EVALUATED")

    if not req.entries:
        completion, batch_result = "INVALID", "INVALID_INPUT"
    else:
        completion = "PARTIAL" if failed or not_evaluated or count("REVIEW_REQUIRED") else "FULL"
        batch_result = "SELECTED" if picked else "NO_COMPARABLE"

    return {
        "meta": req.meta,
        "selectionId": req.selectionId,
        "completion": completion,
        "batchResult": batch_result,
        "normalZeroCandidates": False,
        # 계약 v2 5절: 유효한 STRICT·FULL 배치에 후보 1~3곳일 때만 게시 가능
        "publishable": req.meta.get("timeMode") == "STRICT" and completion == "FULL" and 1 <= len(picked) <= 3,
        "counts": {
            "total": len(req.entries), "compared": len(comparable), "selected": len(picked),
            "dataInsufficient": count("DATA_INSUFFICIENT"), "judgmentDeferred": count("JUDGMENT_DEFERRED"),
            "minimumConditionFailed": count("MINIMUM_CONDITION_FAILED"),
            "failed": failed, "notEvaluated": not_evaluated, "reviewRequired": count("REVIEW_REQUIRED"),
        },
        "summaryReason": "가짜 응답",
        "candidates": [
            {"companyId": e["companyId"], "evaluationId": e["expectedEvaluationId"],
             "selectionReason": f"가짜 응답 [{e['companyId']}/E01]", "priceBasis": "가짜 응답",
             "businessBasis": "가짜 응답", "keyRisks": "가짜 응답", "nextChecks": "가짜 응답",
             "shareSummary": "가짜 응답"}
            for e in picked
        ],
        "verdicts": [
            {"companyId": e["companyId"], "evaluationId": e["expectedEvaluationId"],
             "verdict": "CANDIDATE" if e in picked else "NOT_APPLICABLE", "reason": "가짜 응답"}
            for e in comparable
        ],
        "notCompared": not_compared,
        "boundary": "가짜 응답",
        "run": {"model": "fake", "promptVersion": "fake", "usage": {"inputTokens": 0, "outputTokens": 0}},
    }


def submit(request_id: str, make_result) -> dict:
    # 같은 evaluationId·selectionId면 기존 jobId를 돌려준다 (중복 방지)
    if request_id not in JOB_BY_REQUEST_ID:
        job_id = str(uuid.uuid4())
        JOBS[job_id] = {"jobId": job_id, "status": "COMPLETED", "result": make_result(), "error": None}
        JOB_BY_REQUEST_ID[request_id] = job_id
    return {"jobId": JOB_BY_REQUEST_ID[request_id]}


@app.post("/v1/small-evaluations", status_code=202)
def small_evaluations(req: SmallRequest):
    return submit(req.evaluationId, lambda: fake_small(req))


@app.post("/v1/batch-selections", status_code=202)
def batch_selections(req: LargeRequest):
    return submit(req.selectionId, lambda: fake_large(req))


@app.get("/v1/jobs/{job_id}")
def get_job(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(404, "job not found")
    return JOBS[job_id]
