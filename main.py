from asyncio import to_thread
from collections import Counter
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, HTTPException
import psycopg
from pydantic import BaseModel, Field

from jobs import JobRunner, PostgresJobs


@asynccontextmanager
async def lifespan(application: FastAPI):
    dsn = os.environ.get("PROCESSOR_DATABASE_URL")
    if not dsn:
        yield
        return

    jobs = PostgresJobs(dsn)
    # At most five model calls at once; lower it to respect the model's rate limit.
    runner = JobRunner(jobs, execute_job, int(os.environ.get("PROCESSOR_CONCURRENCY", JobRunner.MAX_CONCURRENCY)))
    application.state.jobs = jobs
    runner.start()
    try:
        yield
    finally:
        application.state.jobs = None
        await to_thread(runner.stop)


app = FastAPI(title="buffett-test-processor", lifespan=lifespan)
app.state.jobs = None

FAKE_STATUSES = ["COMPARABLE", "COMPARABLE", "DATA_INSUFFICIENT", "JUDGMENT_DEFERRED", "MINIMUM_CONDITION_FAILED"]
METRICS = ["PER", "PBR", "ROE", "FCF_YIELD", "NET_DEBT_TO_EBITDA"]
FAKE_DEBT_CONDITION = "최신 공시 차입금 ÷ 자본총계가 10% 이하"
FINANCIAL_ROW_PATH = "/sections/coreFinancials/rows/0"
DEBT_FIELDS = ("borrowings", "totalEquity")
COMPARABLE_PRICE_GRADES = ("ATTRACTIVE", "MIXED", "UNATTRACTIVE")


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
    conditions: list[dict] = Field(default_factory=list)


@app.get("/health")
def health():
    return {"status": "UP"}


def applicable_conditions(conditions: list[dict], company_id: str) -> list[dict]:
    return [condition for condition in conditions if condition.get("target") in ("ALL", company_id)]


def fake_financial_evidence(snapshot: dict) -> tuple[dict, list[dict]]:
    rows = snapshot.get("sections", {}).get("coreFinancials", {}).get("rows", [])
    row = rows[0] if rows else {}
    field_sources = snapshot.get("fieldSources", {})
    known_sources = {source["sourceId"] for source in snapshot.get("sources", [])}
    references = []
    for field in DEBT_FIELDS:
        if row.get(field) is None:
            continue
        path = f"{FINANCIAL_ROW_PATH}/{field}"
        source_ids = field_sources.get(path, field_sources.get(FINANCIAL_ROW_PATH, []))
        references.extend({"sourceId": source_id, "path": path}
                          for source_id in source_ids if source_id in known_sources)
    return row, references


def fake_condition_checks(req: SmallRequest, row: dict, references: list[dict]) -> list[dict]:
    # Only the debt-ratio example has a deterministic rule in the fake engine.
    referenced_fields = {ref["path"].rsplit("/", 1)[-1] for ref in references}
    borrowings, equity = (row.get(field) for field in DEBT_FIELDS)
    can_check_debt = (
        referenced_fields == set(DEBT_FIELDS)
        and req.snapshot.get("basis", {}).get("consolidation") == "CONSOLIDATED"
        and type(borrowings) is int and borrowings >= 0
        and type(equity) is int and equity > 0
    )
    checks = []
    for condition in applicable_conditions(req.conditions, req.companyId):
        result = "INSUFFICIENT"
        if can_check_debt and condition.get("criterion") == FAKE_DEBT_CONDITION:
            result = "MET" if borrowings * 10 <= equity else "VIOLATED"
        checks.append({
            "conditionId": condition.get("conditionId"),
            "result": result,
            "evidenceIds": [] if result == "INSUFFICIENT" else ["E01"],
        })
    return checks


def fake_small(req: SmallRequest) -> dict:
    status = FAKE_STATUSES[sum(map(ord, req.companyId)) % len(FAKE_STATUSES)]
    row, references = fake_financial_evidence(req.snapshot)
    condition_checks = fake_condition_checks(req, row, references)
    results = {check["result"] for check in condition_checks}
    if "VIOLATED" in results:
        status = "MINIMUM_CONDITION_FAILED"
    elif "INSUFFICIENT" in results:
        status = "DATA_INSUFFICIENT"
    referenced_paths = {ref["path"] for ref in references}
    excerpt = ", ".join(
        f"{field}: {row[field]}" for field in DEBT_FIELDS
        if f"{FINANCIAL_ROW_PATH}/{field}" in referenced_paths
    )
    period = row.get("period")
    unit = req.snapshot.get("basis", {}).get("amountUnit")
    period_unit = " · ".join(part for part in (period, unit) if part)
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
            "conditionChecks": condition_checks,
        },
        "evidence": [
            {"id": "E01", "source": "스냅샷 재무", "availability": "스냅샷 출처 참조",
             "periodUnit": period_unit or "일치하는 기간·단위 없음",
             "excerpt": excerpt or "참조할 재무 값 없음",
             "references": references}
        ],
        "run": {"model": "fake", "promptVersion": "fake", "usage": {"inputTokens": 0, "outputTokens": 0}},
    }


def conditions_match(conditions: list[dict], evaluation: dict, company_id: str) -> bool:
    expected_ids = {condition["conditionId"]
                    for condition in applicable_conditions(conditions, company_id)}
    comparability = evaluation.get("comparability") or {}
    checks = comparability.get("conditionChecks") or []
    if len(checks) != len(expected_ids) or {check.get("conditionId") for check in checks} != expected_ids:
        return False
    if comparability.get("status") != "COMPARABLE":
        return True
    evidence_ids = {item.get("id") for item in evaluation.get("evidence", []) if item.get("references")}
    return all(
        check.get("result") == "MET"
        and check.get("evidenceIds")
        and set(check["evidenceIds"]) <= evidence_ids
        for check in checks
    )


def fake_large(req: LargeRequest) -> dict:
    condition_ids = [condition.get("conditionId") for condition in req.conditions]
    valid_conditions = (
        all(isinstance(condition_id, str) and condition_id for condition_id in condition_ids)
        and len(set(condition_ids)) == len(condition_ids)
    )
    entries = req.entries if valid_conditions else []
    comparable, eligible, not_compared = [], [], []
    for e in entries:
        run_status = e.get("runStatus")
        evaluation = e.get("evaluation")
        if not isinstance(evaluation, dict):
            evaluation = {}
        status = (evaluation.get("comparability") or {}).get("status")
        price = (evaluation.get("valuation") or {}).get("priceAttractiveness")
        if run_status != "COMPLETED":
            status = run_status
        elif (
            status not in FAKE_STATUSES
            or (status == "COMPARABLE" and price not in COMPARABLE_PRICE_GRADES)
            or not conditions_match(req.conditions, evaluation, e.get("companyId"))
        ):
            status = "REVIEW_REQUIRED"

        if status == "COMPARABLE":
            comparable.append(e)
            if price in ("ATTRACTIVE", "MIXED"):
                eligible.append(e)
        else:
            not_compared.append({
                "companyId": e.get("companyId"),
                "evaluationId": e.get("expectedEvaluationId") if run_status == "COMPLETED" else None,
                "status": status,
                "reason": e.get("reviewReason") or "가짜 응답",
            })

    picked = eligible[:3]
    counts = Counter(item["status"] for item in not_compared)
    failed, not_evaluated = counts["FAILED"], counts["NOT_EVALUATED"]

    if not entries:
        completion, batch_result = "INVALID", "INVALID_INPUT"
    else:
        completion = "PARTIAL" if failed or not_evaluated or counts["REVIEW_REQUIRED"] else "FULL"
        if picked:
            batch_result = "SELECTED"
        elif comparable:
            batch_result = "NO_CANDIDATES_AMONG_COMPARED"
        else:
            batch_result = "NO_COMPARABLE"

    strict_full = req.meta.get("timeMode") == "STRICT" and completion == "FULL"
    return {
        "meta": req.meta,
        "selectionId": req.selectionId,
        "completion": completion,
        "batchResult": batch_result,
        "normalZeroCandidates": (
            strict_full and batch_result == "NO_CANDIDATES_AMONG_COMPARED"
            and not counts["DATA_INSUFFICIENT"] and not counts["JUDGMENT_DEFERRED"]
        ),
        "publishable": strict_full and bool(picked),
        "counts": {
            "total": len(entries), "compared": len(comparable), "selected": len(picked),
            "dataInsufficient": counts["DATA_INSUFFICIENT"], "judgmentDeferred": counts["JUDGMENT_DEFERRED"],
            "minimumConditionFailed": counts["MINIMUM_CONDITION_FAILED"],
            "failed": failed, "notEvaluated": not_evaluated, "reviewRequired": counts["REVIEW_REQUIRED"],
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


def execute_job(kind: str, payload: dict) -> dict:
    if kind == "small":
        return fake_small(SmallRequest.model_validate(payload))
    return fake_large(LargeRequest.model_validate(payload))


def configured_jobs() -> PostgresJobs:
    jobs = app.state.jobs
    if jobs is None:
        raise HTTPException(503, "job database unavailable")
    return jobs


def submit(kind: str, request_id: str, payload: dict, *, error: dict | None = None) -> dict:
    try:
        return configured_jobs().submit(kind, request_id, payload, error=error)
    except psycopg.Error:
        raise HTTPException(503, "job database unavailable") from None


@app.post("/v1/small-evaluations", status_code=202)
def small_evaluations(req: SmallRequest):
    return submit("small", req.evaluationId, req.model_dump(mode="json"))


@app.post("/v1/batch-selections", status_code=202)
def batch_selections(req: LargeRequest):
    error = None
    if not req.entries:
        error = {"code": "INPUT_INVALID", "message": "entries가 비어 있습니다"}
    return submit("large", req.selectionId, req.model_dump(mode="json"), error=error)


@app.get("/v1/jobs/{job_id}")
def get_job(job_id: str):
    try:
        job = configured_jobs().get(job_id)
    except psycopg.Error:
        raise HTTPException(503, "job database unavailable") from None
    if job is None:
        raise HTTPException(404, "job not found")
    return job


class LabelRequest(BaseModel):
    requestId: str
    company: dict
    labelSet: list[str] = Field(min_length=1)
    evidence: list[dict] = Field(min_length=1)


@app.post("/v1/company-labels")
def company_labels(req: LabelRequest):
    """가짜 CompanyLabeler(CompanyLabeler API 초안). 매출 숫자 없이 '기타' 하나를 원문 첫 줄 인용과 함께 준다."""
    first = req.evidence[0]
    quote = next((line for line in first.get("text", "").splitlines() if line.strip()), "")
    label = "기타" if "기타" in req.labelSet else req.labelSet[0]
    return {
        "segments": [{"label": label, "segmentName": req.company.get("name"), "revenue": None, "unit": None,
                      "quote": quote, "evidenceId": first.get("evidenceId")}],
        "rationale": "가짜 구현",
        "run": {"model": "fake", "promptVersion": "fake", "usage": {"inputTokens": 0, "outputTokens": 0}},
    }
