from asyncio import to_thread
from collections import Counter
from contextlib import asynccontextmanager
import json
import logging
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import FastAPI, HTTPException
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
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
METRICS = ["PER", "PBR", "ROE", "FCF_YIELD"]
FAKE_DEBT_CONDITION = "최신 공시 차입금 ÷ 자본총계가 10% 이하"
FINANCIAL_ROW_PATH = "/sections/coreFinancials/rows/0"
DEBT_FIELDS = ("borrowings", "totalEquity")
COMPARABLE_PRICE_GRADES = ("ATTRACTIVE", "MIXED", "UNATTRACTIVE")
# M1-02 검증용(결정 기록 45절). 비우면 기존 가짜 엔진. NO_CANDIDATES: 모두 비교 가능·가격 매력 낮음(정상 0개),
# PARTIAL: 기본 상태가 JUDGMENT_DEFERRED인 기업의 Small을 실패시킴(후보는 있으나 PARTIAL)
FAKE_SCENARIOS = ("", "NO_CANDIDATES", "PARTIAL")
DEBT_LABELS = {"borrowings": "차입금", "totalEquity": "자본총계"}
# 시연용 가짜 엔진 문구(GMS_KEY가 있을 때만). 판정은 가짜 엔진, 문구만 스냅샷을 읽고 양식대로 쓴다. 실제 모델(B06)이 대체한다.
FAKE_TEXT_PROMPT_VERSION = "fake-text-v1"
THESIS_TEXT_FIELDS = ["businessAndEarnings", "financesAndCashFlow", "hypothesis", "counterEvidence", "nextChecks",
                      "withdrawalConditions"]
SMALL_TEXT_FIELDS = ["priceRationale", "assumptionImpact", *THESIS_TEXT_FIELDS, "reason", "keyUncertainty"]
LARGE_TEXT_FIELDS = ["selectionReason", "priceBasis", "businessBasis", "keyRisks", "nextChecks", "shareSummary"]
TEXT_RULES = ("주어진 자료에 있는 사실과 숫자만 쓴다. 자료에 없는 숫자·사건을 만들지 않는다. "
              "투자 권유·매수·매도·추천·목표가 표현을 쓰지 않고 '관찰 후보' 관점으로 쓴다. "
              "금액은 조 원·억 원 단위로 쓴다. 각 항목은 한국어 1~2문장. 대괄호 인용 표시는 쓰지 않는다.")
SMALL_TEXT_PROMPT = ("한국 상장사 한 곳의 공시 스냅샷 요약을 읽고 가치투자 관점의 기업 평가 문구를 채운다. "
                     "priceRationale: 현재 가격 수준을 PER·PBR 등으로 판단한 근거, assumptionImpact: 그 판단이 기대는 가정, "
                     "businessAndEarnings: 사업과 이익 흐름, financesAndCashFlow: 재무 상태와 현금흐름, hypothesis: 관찰 가설, "
                     "counterEvidence: 가설에 반하는 사실, nextChecks: 다음에 확인할 공시·지표, "
                     "withdrawalConditions: 관찰을 그만둘 조건, reason: 다른 기업과 비교 가능한 이유, "
                     "keyUncertainty: 가장 큰 불확실성. " + TEXT_RULES)
LARGE_TEXT_PROMPT = ("이번 주 관찰 후보로 뽑힌 기업 한 곳의 평가 문서를 읽고 후보 설명을 채운다. "
                     "selectionReason: 후보로 본 이유, priceBasis: 가격 판단 근거, businessBasis: 사업 근거, "
                     "keyRisks: 핵심 위험, nextChecks: 다음 확인 사항, shareSummary: 텔레그램 채널에 올릴 60자 이내 한 줄 요약. "
                     + TEXT_RULES)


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


def won(value) -> str:
    if type(value) is not int:
        return str(value)
    if abs(value) >= 10**12:
        return f"{value / 10**12:.1f}조 원"
    if abs(value) >= 10**8:
        return f"{value / 10**8:,.0f}억 원"
    return f"{value:,}원"


def snapshot_digest(company_id: str, snapshot: dict) -> dict:
    """GMS에 넘길 스냅샷 요약: 사업·부문·경영진 설명은 앞부분만, 숫자는 최근 재무·가치·수익률."""
    sections = snapshot.get("sections", {})
    summary = {name: str((sections.get(name) or {}).get("summary") or "")[:1200]
               for name in ("businessOverview", "segments", "mdna")}
    valuation = sections.get("valuation") or {}
    rows = (sections.get("coreFinancials") or {}).get("rows") or [{}]
    return {"companyId": company_id, "priceDate": snapshot.get("priceDate"), **summary,
            "latestFinancials": rows[0], "close": valuation.get("close"), "marketCap": valuation.get("marketCap"),
            "annualMetrics": valuation.get("annualMetrics"),
            "returns": (sections.get("priceHistory") or {}).get("returns")}


def gms_text(instructions: str, data: dict, fields: list[str]) -> dict | None:
    """가짜 엔진 문구를 GMS로 채운다. 키가 없거나 실패하면 None(가짜 문구 유지)."""
    if not os.environ.get("GMS_KEY", "").strip():
        return None
    schema = {"type": "object", "additionalProperties": False, "required": fields,
              "properties": {field: {"type": "string"} for field in fields}}
    payload = {"model": LABEL_MODEL, "instructions": instructions, "store": False,
               "input": json.dumps(data, ensure_ascii=False, default=str),
               "text": {"format": {"type": "json_schema", "name": "fake_text", "strict": True, "schema": schema}}}
    try:
        answer = json.loads(output_text(ask_gms(payload)))
    except (LabelError, ValueError) as exc:
        logging.getLogger(__name__).warning("Fake text from GMS skipped (%s)", type(exc).__name__)
        return None
    if not isinstance(answer, dict) or not all(isinstance(answer.get(f), str) and answer[f].strip() for f in fields):
        return None
    # 인용은 계약 형식으로만 붙인다: 모델이 쓴 대괄호는 지운다
    return {field: re.sub(r"\s*\[[^\[\]]*\]", "", answer[field]).strip() for field in fields}


def fake_small(req: SmallRequest) -> dict:
    scenario = os.environ.get("FAKE_SCENARIO", "")
    if scenario not in FAKE_SCENARIOS:
        raise ValueError(f"unknown FAKE_SCENARIO {scenario}")
    status = FAKE_STATUSES[sum(map(ord, req.companyId)) % len(FAKE_STATUSES)]
    if scenario == "PARTIAL" and status == "JUDGMENT_DEFERRED":
        raise RuntimeError("FAKE_SCENARIO=PARTIAL fails this Small")
    if scenario == "NO_CANDIDATES":
        status = "COMPARABLE"
    row, references = fake_financial_evidence(req.snapshot)
    condition_checks = fake_condition_checks(req, row, references)
    results = {check["result"] for check in condition_checks}
    if "VIOLATED" in results:
        status = "MINIMUM_CONDITION_FAILED"
    elif "INSUFFICIENT" in results:
        status = "DATA_INSUFFICIENT"
    referenced_paths = {ref["path"] for ref in references}
    excerpt = ", ".join(
        f"{DEBT_LABELS[field]}: {won(row[field])}" for field in DEBT_FIELDS
        if f"{FINANCIAL_ROW_PATH}/{field}" in referenced_paths
    )
    period = row.get("period")
    unit = req.snapshot.get("basis", {}).get("amountUnit")
    period_unit = " · ".join(part for part in (period, unit) if part)
    result = {
        "meta": req.meta,
        "companyId": req.companyId,
        "evaluationId": req.evaluationId,
        "snapshotId": req.snapshotId,
        "valuation": {
            "priceAttractiveness": ("UNATTRACTIVE" if scenario == "NO_CANDIDATES" else "MIXED")
            if status == "COMPARABLE" else "UNASSESSABLE",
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
    # 후보가 될 수 있는 기업만 GMS로 문구를 채운다(판정·근거·상태는 가짜 엔진 그대로)
    text = gms_text(SMALL_TEXT_PROMPT, snapshot_digest(req.companyId, req.snapshot), SMALL_TEXT_FIELDS) \
        if status == "COMPARABLE" else None
    if text:
        result["valuation"] |= {"priceRationale": text["priceRationale"] + " [E01]",
                                "assumptionImpact": text["assumptionImpact"]}
        result["thesis"] |= {f: text[f] for f in THESIS_TEXT_FIELDS}
        result["thesis"]["businessAndEarnings"] += " [E01]"
        result["comparability"] |= {"reason": text["reason"], "keyUncertainty": text["keyUncertainty"]}
        result["run"] = {"model": LABEL_MODEL, "promptVersion": FAKE_TEXT_PROMPT_VERSION,
                         "usage": {"inputTokens": 0, "outputTokens": 0}}
    return result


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
    candidates = []
    for e in picked:
        company_id = e["companyId"]
        evaluation = e.get("evaluation") or {}
        text = gms_text(LARGE_TEXT_PROMPT, {"companyId": company_id, "valuation": evaluation.get("valuation"),
                                            "thesis": evaluation.get("thesis"), "evidence": evaluation.get("evidence")},
                        LARGE_TEXT_FIELDS)
        row = {"companyId": company_id, "evaluationId": e["expectedEvaluationId"],
               "selectionReason": f"가짜 응답 [{company_id}/E01]", "priceBasis": "가짜 응답",
               "businessBasis": "가짜 응답", "keyRisks": "가짜 응답", "nextChecks": "가짜 응답",
               "shareSummary": "가짜 응답"}
        if text:
            row |= text
            row["selectionReason"] += f" [{company_id}/E01]"
        candidates.append(row)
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
        "candidates": candidates,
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


GMS_URL = "https://gms.ssafy.io/gmsapi/api.openai.com/v1/responses"
LABEL_MODEL = "gpt-6-luna"
LABEL_PROMPT_VERSION = "labeler-v1"
# 데이터 서비스는 120초를 기다린다. 그보다 먼저 LLM_UNAVAILABLE을 돌려준다.
LABEL_TIMEOUT_SECONDS = 90
LABEL_PROMPT = """너는 한국 상장사 정기보고서 발췌에서 사업 부문을 찾아 표준 라벨을 붙인다. 입력은 JSON(company, labelSet, evidence)이다.
- 발췌에 나온 사업 부문마다 segments 항목을 하나 만든다. 부문 구분이 없으면 회사 전체를 한 부문으로 본다. 연결조정·내부거래 제거·합계 행은 부문이 아니다.
- label은 labelSet 가운데 그 부문의 사업에 가장 맞는 것 하나다. 맞는 것이 없으면 "기타".
- revenue와 unit은 그 부문의 매출(영업수익)을 원문에 적힌 그대로 옮긴다. 기간이 여럿이면 가장 최근 기간 값이다. 계산·합산·단위 변환을 하지 않는다. 찾지 못하면 둘 다 null.
- quote는 원문 한 줄을 글자 그대로 복사한다. revenue가 있으면 그 숫자가 든 줄, 없으면 부문을 언급한 줄이다.
- evidenceId는 quote를 가져온 발췌의 evidenceId다.
- rationale에는 라벨을 그렇게 고른 근거를 두세 문장으로 적는다."""


class LabelError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@app.exception_handler(LabelError)
async def label_error(request, exc: LabelError):
    return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc: RequestValidationError):
    # 라벨링만 계약 오류 형식으로 준다. 다른 경로는 FastAPI 기본 형식 그대로다.
    if request.url.path == "/v1/company-labels":
        return JSONResponse(status_code=422, content={"error": {"code": "INPUT_INVALID", "message": "요청이 CompanyLabeler 계약과 다릅니다"}})
    return await request_validation_exception_handler(request, exc)


def label_schema(labels: list[str], evidence_ids: list[str]) -> dict:
    nullable = {"type": ["string", "null"]}
    segment = {"type": "object", "additionalProperties": False,
               "required": ["label", "segmentName", "revenue", "unit", "quote", "evidenceId"],
               "properties": {"label": {"type": "string", "enum": labels}, "segmentName": {"type": "string"},
                              "revenue": nullable, "unit": nullable, "quote": {"type": "string"},
                              "evidenceId": {"type": "string", "enum": evidence_ids}}}
    return {"type": "object", "additionalProperties": False, "required": ["segments", "rationale"],
            "properties": {"segments": {"type": "array", "items": segment}, "rationale": {"type": "string"}}}


def ask_gms(payload: dict) -> dict:
    key = os.environ.get("GMS_KEY", "").strip()
    if not key:
        raise LabelError(503, "LLM_UNAVAILABLE", "GMS_KEY가 설정되지 않았습니다")
    request = Request(GMS_URL, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
                      headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    try:
        # ponytail: 소켓 대기 시간 제한이라 응답이 조금씩 오면 더 걸릴 수 있다. Responses API는 끝난 뒤 한 번에 주므로 충분하다.
        with urlopen(request, timeout=LABEL_TIMEOUT_SECONDS) as response:
            result = json.load(response)
    except HTTPError as exc:
        exc.close()
        raise LabelError(503, "LLM_UNAVAILABLE", f"GMS 호출 실패: HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError) as exc:
        raise LabelError(503, "LLM_UNAVAILABLE", f"GMS 호출 실패: {type(exc).__name__}") from None
    except ValueError:
        raise LabelError(503, "LLM_UNAVAILABLE", "GMS 응답이 JSON이 아닙니다") from None
    if not isinstance(result, dict) or result.get("status") != "completed":
        raise LabelError(503, "LLM_UNAVAILABLE", "GMS가 응답을 끝내지 못했습니다")
    return result


def output_text(result: dict) -> str:
    parts = [part for message in result.get("output") or [] if isinstance(message, dict) and message.get("type") == "message"
             for part in message.get("content") or [] if isinstance(part, dict)]
    return "".join(part.get("text", "") for part in parts if part.get("type") == "output_text")


@app.post("/v1/company-labels")
def company_labels(req: LabelRequest):
    """CompanyLabeler API 초안. 부문마다 표준 라벨 하나와 원문 매출 숫자를 LLM이 고른다. 비중·기업 유형은 데이터 서비스가 계산한다."""
    labels = list(dict.fromkeys([*req.labelSet, "기타"]))
    evidence_ids = list(dict.fromkeys(str(item.get("evidenceId")) for item in req.evidence))
    payload = {
        "model": LABEL_MODEL, "instructions": LABEL_PROMPT, "store": False,
        "input": json.dumps({"company": req.company, "labelSet": labels, "evidence": req.evidence}, ensure_ascii=False),
        "text": {"format": {"type": "json_schema", "name": "company_labels", "strict": True,
                            "schema": label_schema(labels, evidence_ids)}},
    }
    result = ask_gms(payload)
    try:
        answer = json.loads(output_text(result))
        segments, rationale = answer["segments"], answer["rationale"]
        valid = isinstance(segments, list) and isinstance(rationale, str) and all(
            isinstance(s, dict) and s.get("label") in labels and s.get("evidenceId") in evidence_ids
            and isinstance(s.get("quote"), str) for s in segments)
    except (ValueError, TypeError, KeyError):
        valid = False
    if not valid:
        raise LabelError(502, "OUTPUT_INVALID", "LLM 출력이 계약 형식과 다릅니다")
    usage = result.get("usage") or {}
    return {
        "segments": segments,
        "rationale": rationale,
        "run": {"model": LABEL_MODEL, "promptVersion": LABEL_PROMPT_VERSION,
                "usage": {"inputTokens": usage.get("input_tokens", 0), "outputTokens": usage.get("output_tokens", 0)}},
    }
