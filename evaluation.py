"""Small and Large evaluation through SSAFY GMS.

The model writes judgments and prose. IDs, metadata, metric values, source links, counts and publication flags are
filled in by code, and the checks the evaluation service applies (EvaluationEngine API §4) run here first, so that a
fixable mistake is repaired instead of costing the batch its publication.
"""

from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
from socket import gaierror
import textwrap
from time import monotonic, sleep
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, ValidationError

from jobs import JobFailure

LOGGER = logging.getLogger("uvicorn.error.evaluation")  # Shown at INFO level by the server's log configuration.
GMS_URL = "https://gms.ssafy.io/gmsapi/api.openai.com/v1/responses"
SMALL_MODEL = "gpt-6-luna"
LARGE_MODEL = "gpt-6-sol"
TIMEOUT_SECONDS = 300
MAX_ATTEMPTS = 3  # Only for calls that were certainly not processed.
MAX_WAIT_SECONDS = 60
QUOTE_LENGTH = 300

METRIC_UNITS = {"PER": ("MULTIPLE", "배"), "PBR": ("MULTIPLE", "배"), "ROE": ("RATIO", "%"), "FCF_YIELD": ("RATIO", "%")}
METRIC_EVIDENCE = {name: f"E{number:02d}" for number, name in enumerate(METRIC_UNITS, 1)}
AVAILABILITY_METHODS = ("SOURCE_RECORD", "ARCHIVED_RESPONSE")
COMPARABILITY = ("COMPARABLE", "DATA_INSUFFICIENT", "JUDGMENT_DEFERRED", "MINIMUM_CONDITION_FAILED")
CONDITION_FIELDS = ("conditionId", "target", "criterion", "requiredEvidence")
COMPARABLE_PRICE_GRADES = ("ATTRACTIVE", "MIXED", "UNATTRACTIVE")
CITED_CANDIDATE_FIELDS = ("selectionReason", "priceBasis", "businessBasis", "keyRisks", "nextChecks")
# Legal guideline §4. Words such as 매수청구권 and 매도가능증권 are ordinary accounting terms.
ADVICE = re.compile(r"추천|목표 ?주가|매수(?!청구|선택)|매도(?!가능|청구)")
SHAPE_PROBLEM = "답이 지정된 JSON 스키마와 다르거나 중간에 끊겼다. 전체를 다시 작성한다."


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(Output):
    id: str
    paths: list[str]
    periodUnit: str
    excerpt: str


class Valuation(Output):
    priceAttractiveness: Literal["ATTRACTIVE", "MIXED", "UNATTRACTIVE", "UNASSESSABLE"]
    method: str
    priceRationale: str
    assumptionImpact: str


class Thesis(Output):
    businessAndEarnings: str
    financesAndCashFlow: str
    hypothesis: str
    counterEvidence: str
    nextChecks: str
    withdrawalConditions: str
    conditionalOutlook: str | None


class ConditionCheck(Output):
    conditionId: str
    result: Literal["MET", "VIOLATED", "INSUFFICIENT", "CONFLICT"]
    evidenceIds: list[str]


class Comparability(Output):
    status: Literal["COMPARABLE", "DATA_INSUFFICIENT", "JUDGMENT_DEFERRED", "MINIMUM_CONDITION_FAILED"]
    reason: str
    keyUncertainty: str
    conditionChecks: list[ConditionCheck]


class SmallOutput(Output):
    valuation: Valuation
    thesis: Thesis
    comparability: Comparability
    evidence: list[Evidence]


class Verdict(Output):
    companyId: str
    verdict: Literal["CANDIDATE", "NOT_APPLICABLE", "REVIEW_REQUIRED"]
    reason: str


class Candidate(Output):
    companyId: str
    selectionReason: str
    priceBasis: str
    businessBasis: str
    keyRisks: str
    nextChecks: str
    shareSummary: str


class LargeOutput(Output):
    summaryReason: str
    verdicts: list[Verdict]
    candidates: list[Candidate]
    boundary: str


class NoRedirect(HTTPRedirectHandler):
    """Never forward the API key to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirect())


def load_prompt(name: str) -> tuple[str, str]:
    text = (Path(__file__).parent / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    return text, f"{name}-v1-{hashlib.sha256(text.encode()).hexdigest()[:8]}"


SMALL_PROMPT, SMALL_PROMPT_VERSION = load_prompt("small")
LARGE_PROMPT, LARGE_PROMPT_VERSION = load_prompt("large")


# Model calls

def send(payload: dict) -> dict:
    key = os.environ.get("GMS_KEY", "").strip()
    if not key:
        raise JobFailure("LLM_UNAVAILABLE", "GMS_KEY가 설정되지 않았습니다")
    request = Request(GMS_URL, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
                      headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    for attempt in range(1, MAX_ATTEMPTS + 1):
        wait = 5 * 2 ** attempt
        try:
            with OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
                result = json.load(response)
            break
        except HTTPError as exc:
            exc.close()
            retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
            wait = int(retry_after) if retry_after.isdecimal() else wait
            unprocessed, reason = exc.code == 429, f"HTTP {exc.code}"
        except URLError as exc:
            unprocessed = isinstance(exc.reason, (ConnectionRefusedError, gaierror))
            reason = type(exc.reason).__name__
        except (OSError, HTTPException) as exc:
            # The request was sent, so the call may have been processed and charged. Never send it again.
            raise JobFailure("LLM_RESULT_LOST", f"GMS 응답을 받지 못했습니다: {type(exc).__name__}") from None
        except ValueError:
            raise JobFailure("LLM_RESULT_LOST", "GMS 응답이 JSON이 아닙니다") from None
        if not unprocessed or attempt == MAX_ATTEMPTS:
            raise JobFailure("LLM_UNAVAILABLE", f"GMS 호출 실패: {reason}") from None
        sleep(min(wait, MAX_WAIT_SECONDS))
    if not isinstance(result, dict) or result.get("status") not in ("completed", "incomplete"):
        raise JobFailure("LLM_UNAVAILABLE", "GMS가 응답을 끝내지 못했습니다")
    return result


class Conversation:
    """The calls of one job: same model, instructions and output shape, with the usage added up."""

    def __init__(self, model: str, instructions: str, output: type[Output]):
        self.model, self.instructions, self.output = model, instructions, output
        self.usage = Counter()
        self.calls = 0

    def ask(self, text: str) -> tuple[str, Output | None]:
        """The raw answer and its parsed form, or None when it does not match the output shape."""
        self.calls += 1
        result = send({
            "model": self.model, "instructions": self.instructions, "input": text, "store": False,
            "text": {"format": {"type": "json_schema", "name": self.output.__name__, "strict": True,
                                "schema": self.output.model_json_schema()}},
        })
        usage = result.get("usage") or {}
        self.usage.update(inputTokens=usage.get("input_tokens", 0), outputTokens=usage.get("output_tokens", 0))
        answer = "".join(
            part.get("text", "")
            for message in result.get("output") or [] if message.get("type") == "message"
            for part in message.get("content") or [] if part.get("type") == "output_text"
        )
        try:
            return answer, self.output.model_validate_json(answer)
        except ValidationError:
            return answer, None

    def run(self, prompt_version: str) -> dict:
        return {"model": self.model, "promptVersion": prompt_version,
                "usage": {"inputTokens": self.usage["inputTokens"], "outputTokens": self.usage["outputTokens"]}}


def to_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def failure_notes(problems: list[str]) -> str:
    return "\n\n# 검증 실패 사유\n\n" + "\n".join(f"- {problem}" for problem in problems) if problems else ""


# Snapshot facts

def parse_time(value) -> datetime | None:
    try:
        time = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return time if time.utcoffset() is not None else None


def is_available(source_id, sources: dict, cutoff: datetime, visited: set) -> bool:
    """Same rule as the evaluation service: a known version, available by the cutoff, through every derived input."""
    source = sources.get(source_id)
    if source is None or source_id in visited:
        return False
    visited.add(source_id)
    availability = source.get("availability") or {}
    available_by = parse_time(availability.get("availableBy"))
    if (not str(source.get("versionId") or "").strip() or availability.get("method") not in AVAILABILITY_METHODS
            or available_by is None or available_by > cutoff):
        return False
    if source.get("kind") == "DERIVED":
        inputs = source.get("inputSourceIds")
        return bool(inputs) and all(is_available(item, sources, cutoff, visited) for item in inputs)
    return True


def citable_facts(snapshot: dict, as_of: str) -> tuple[dict, dict]:
    """Scalar snapshot values by JSON Pointer, and the source IDs of each, limited to what may be cited.

    Fields without a source or with one not confirmed by the cutoff are left out, so the model cannot rest a
    judgment on them. Company news is internal and the Small text is shown in reports, so it is left out too.
    """
    cutoff = parse_time(as_of)
    field_sources = snapshot.get("fieldSources") or {}
    sources = {}
    for source in snapshot.get("sources") or []:
        sources.setdefault(source.get("sourceId"), source)
    usable = {source_id: is_available(source_id, sources, cutoff, set()) for source_id in sources}
    facts, origins = {}, {}

    def visit(value, path, mapped):
        mapped = field_sources.get(path, mapped)
        if isinstance(value, dict):
            for key, item in value.items():
                if key not in ("sourceIds", "evidenceId"):
                    visit(item, f"{path}/{key.replace('~', '~0').replace('/', '~1')}", mapped)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, f"{path}/{index}", mapped)
        elif value is not None and mapped and all(usable.get(source_id) for source_id in mapped):
            facts[path], origins[path] = value, mapped

    for name, section in (snapshot.get("sections") or {}).items():
        if name != "companyNews":
            visit(section, f"/sections/{name}", field_sources.get("/sections"))
    return facts, origins


def common_metrics(snapshot: dict, facts: dict) -> tuple[list[dict], dict[str, str]]:
    """The four common metrics from ``annualMetrics`` and the snapshot path of each available one."""
    rows = ((snapshot.get("sections") or {}).get("valuation") or {}).get("annualMetrics") or []
    metrics, paths = [], {}
    for name, (unit, shown_unit) in METRIC_UNITS.items():
        index, row = next(((i, r) for i, r in enumerate(rows) if r.get("name") == name), (None, {}))
        path = f"/sections/valuation/annualMetrics/{index}/value"
        value, formula, period = row.get("value"), row.get("formula") or "", row.get("period")
        reason = None
        if value is None:
            reason = row.get("reason") or "스냅샷에 제공된 값이 없음"
        elif path not in facts:
            reason = "기준 시점까지 가용한 출처를 확인할 수 없음"
        elif row.get("unit") != unit or not period:
            reason = "제공값의 단위나 기간이 표준 정의와 다름"
        elif name == "FCF_YIELD" and "무형" not in formula:
            reason = "제공값의 산식에 무형자산 취득액이 없어 표준 정의와 다름"
        if reason:
            metrics.append({"name": name, "value": None, "period": None, "unit": None, "scope": None,
                            "valueType": "NOT_AVAILABLE", "method": reason, "evidenceIds": []})
            continue
        shown = Decimal(str(value)) * (100 if unit == "RATIO" else 1)
        paths[name] = path
        metrics.append({"name": name, "value": float(shown.quantize(Decimal("0.01"), ROUND_HALF_UP)), "period": period,
                        "unit": shown_unit, "scope": row.get("scope"), "valueType": "PROVIDED",
                        "method": formula or "제공값", "evidenceIds": [METRIC_EVIDENCE[name]]})
    return metrics, paths


def won(amount) -> str:
    """An amount in 조 and 억 won, as the reports show it."""
    total = int((Decimal(str(amount)) / 10**8).quantize(Decimal(1), ROUND_HALF_UP))
    jo, eok = divmod(abs(total), 10**4)
    return ("-" if total < 0 else "") + " ".join([f"{jo:,}조"] * bool(jo) + [f"{eok:,}억"] * bool(eok or not jo)) + "원"


def metric_inputs(metric: dict, snapshot: dict, facts: dict, value) -> tuple[str, list[str]] | None:
    """The formula with its amounts and their paths, or None unless they reproduce the provided value.

    Large sees only the evidence, so without the amounts it cannot check a common metric.
    """
    rows = ((snapshot.get("sections") or {}).get("coreFinancials") or {}).get("rows") or []
    years = {row.get("period"): index for index, row in enumerate(rows) if row.get("periodType") == "FY"}
    name, period = metric["name"], metric["period"]
    previous = f"FY{int(period[2:]) - 1}" if re.fullmatch(r"FY\d{4}", period) else None
    own = (metric["scope"] or "").endswith("지배주주")
    income, equity = ("netIncomeControlling", "equityControlling") if own else ("netIncome", "totalEquity")
    cap_path = "/sections/valuation/marketCap"

    def at(year, field):
        return f"/sections/coreFinancials/rows/{years.get(year)}/{field}"

    paths = {"PER": [cap_path, at(period, income)], "PBR": [cap_path, at(period, equity)],
             "ROE": [at(period, income), at(previous, equity), at(period, equity)],
             "FCF_YIELD": [at(period, "cfo"), at(period, "capex"), cap_path]}[name]
    amounts = [facts.get(path) for path in paths]
    if not all(isinstance(amount, (int, float)) for amount in amounts):
        return None
    a, b, c = (*amounts, None)[:3]
    top, bottom = {"PER": lambda: (a, b), "PBR": lambda: (a, b), "ROE": lambda: (a, (b + c) / 2),
                   "FCF_YIELD": lambda: (a - b, c)}[name]()
    if not bottom or abs(top / bottom - value) > 2e-6:  # The snapshot rounds to six places.
        return None
    shown = [won(amount) for amount in amounts]
    return {"PER": "시가총액 {} ÷ {period} 순이익 {}", "PBR": "시가총액 {} ÷ {period} 기말 자본 {}",
            "ROE": "{period} 순이익 {} ÷ 기초 자본 {}과 기말 자본 {}의 평균",
            "FCF_YIELD": "({period} 영업현금흐름 {} − 유형·무형자산 취득 {}) ÷ 시가총액 {}",
            }[name].format(*shown, period=period), paths


# Citations

def split_citations(text: str) -> str:
    """Rewrite ``[E11, E12]`` as ``[E11] [E12]``, the only form the services read."""
    return re.sub(r"\[((?:[^\[\]/\s,]+/)?E\d+(?:\s*,\s*(?:[^\[\]/\s,]+/)?E\d+)+)\]",
                  lambda match: " ".join(f"[{item.strip()}]" for item in match[1].split(",")), text)


def rewrite(value):
    if isinstance(value, str):
        return split_citations(value)
    if isinstance(value, dict):
        return {key: rewrite(item) for key, item in value.items()}
    return [rewrite(item) for item in value] if isinstance(value, list) else value


def citations(text: str | None) -> list[str]:
    return re.findall(r"\[(E\d+)\]", text or "")


def company_citations(text: str) -> list[tuple[str, str]]:
    return re.findall(r"\[([^\[\]/\s]+)/(E\d+)\]", text)


def same_text(text: str) -> str:
    return " ".join(text.split())


# Small

def applicable_conditions(conditions: list[dict], company_id: str) -> list[dict]:
    return [condition for condition in conditions if condition.get("target") in ("ALL", company_id)]


def valid_conditions(conditions) -> bool:
    """Every condition has its four fields and a unique ID. One without a target would apply to nobody unnoticed."""
    return (isinstance(conditions, list)
            and all(isinstance(condition, dict) and all(isinstance(condition.get(key), str) and condition[key].strip()
                                                        for key in CONDITION_FIELDS) for condition in conditions)
            and len({condition["conditionId"] for condition in conditions}) == len(conditions))


def small_texts(document: dict) -> dict[str, str | None]:
    return {**{f"valuation.{k}": v for k, v in document["valuation"].items() if k != "priceAttractiveness"},
            **{f"thesis.{k}": v for k, v in document["thesis"].items()},
            **{f"comparability.{k}": document["comparability"][k] for k in ("reason", "keyUncertainty")}}


def drop_unused_evidence(document: dict):
    used = {item for text in small_texts(document).values() for item in citations(text)}
    used |= {item for check in document["comparability"]["conditionChecks"] for item in check["evidenceIds"]}
    document["evidence"] = [item for item in document["evidence"] if item["id"] in used]


def small_problems(document: dict, facts: dict, metric_ids: set[str], conditions: list[dict]) -> list[str]:
    """Reasons the evaluation service or the contract would not accept the document."""
    problems = []
    texts = small_texts(document)
    ids = [item["id"] for item in document["evidence"]]
    known = metric_ids | set(ids)
    for field, text in texts.items():
        if field != "thesis.conditionalOutlook" and not (text or "").strip():
            problems.append(f"{field}가 비어 있다.")
        unknown = sorted(set(citations(text)) - known)
        if unknown:
            problems.append(f"{field}가 evidence에 없는 근거 {', '.join(unknown)}을 인용했다.")
    for item in document["evidence"]:
        if not re.fullmatch(r"E\d+", item["id"]) or item["id"] in METRIC_EVIDENCE.values() or ids.count(item["id"]) > 1:
            problems.append(f"근거 ID {item['id']}가 중복되거나 형식이 다르거나 확정 지표용 ID다. E11부터 새 ID를 쓴다.")
        missing = [path for path in item["paths"] if path not in facts]
        if missing or not item["paths"]:
            problems.append(f"근거 {item['id']}의 paths가 원본 자료에 없다: {', '.join(missing) or '빈 목록'}")
        if not item["excerpt"].strip():
            problems.append(f"근거 {item['id']}의 excerpt가 비어 있다.")

    comparability = document["comparability"]
    status = comparability["status"]
    if status == "COMPARABLE":
        if document["valuation"]["priceAttractiveness"] == "UNASSESSABLE":
            problems.append("가격 매력이 UNASSESSABLE이면 COMPARABLE일 수 없다.")
        problems += [f"COMPARABLE인데 {field}에 근거 인용이 없다." for field in
                     ("valuation.priceRationale", "thesis.businessAndEarnings", "thesis.counterEvidence")
                     if not citations(texts[field])]
    checks = comparability["conditionChecks"]
    if sorted(check["conditionId"] for check in checks) != sorted(c["conditionId"] for c in conditions):
        problems.append("conditionChecks가 필수조건 목록과 일대일로 맞지 않는다.")
    for check in checks:
        if set(check["evidenceIds"]) - known or (check["result"] in ("MET", "VIOLATED") and not check["evidenceIds"]):
            problems.append(f"조건 {check['conditionId']}의 근거가 없거나 evidence에 없는 ID다.")
    results = {check["result"] for check in checks}
    if ("VIOLATED" in results) != (status == "MINIMUM_CONDITION_FAILED") or (status == "COMPARABLE" and results - {"MET"}):
        problems.append("조건 점검 결과와 status가 서로 맞지 않는다.")
    return problems


def false_quotes(document: dict, facts: dict) -> list[dict]:
    """Evidence on text fields whose excerpt is not in that text. Amounts are reworded, so they are not compared."""
    found = []
    for item in document["evidence"]:
        values = [facts.get(path) for path in item["paths"]]
        if values and all(isinstance(value, str) for value in values):
            original = same_text(" ".join(values))
            if not all(same_text(part) in original for part in re.split(r"…|\.\.\.", item["excerpt"])):
                found.append(item)
    return found


def closest_passage(item: dict, facts: dict) -> str:
    """The part of the source nearest to a false quote, so that the evidence still shows what the claim rests on."""
    def pairs(text):
        return Counter(word[i:i + 2] for word in re.findall(r"\w+", text) for i in range(len(word) - 1))

    original = "\n".join(facts[path] for path in item["paths"])
    pieces = [part for line in re.split(r"\n|(?<=[.!?])\s", original)
              for part in textwrap.wrap(same_text(line), QUOTE_LENGTH, break_on_hyphens=False)]
    wanted, common = set(pairs(item["excerpt"])), pairs(original)
    best, best_score = "", -1.0
    for start in range(len(pieces)):
        for end in range(start + 1, len(pieces) + 1):
            passage = " ".join(pieces[start:end])
            if len(passage) > QUOTE_LENGTH:
                break
            # Letter pairs match through Korean particles; a pair found all over the source says little.
            score = sum(1 / common[pair] for pair in wanted & set(pairs(passage)))
            if score > best_score or (score == best_score and len(passage) < len(best)):
                best, best_score = passage, score
    if best_score <= 0:
        best = same_text(original)[:QUOTE_LENGTH]
    whole = same_text(original)
    return ("" if whole.startswith(best) else "…") + best + ("" if whole.endswith(best) else "…")


def small_suggestions(document: dict, facts: dict, metric_paths: dict[str, str]) -> list[str]:
    """Worth a repair call, but not a reason to fail the company."""
    quotes = [f"근거 {item['id']}의 excerpt가 원문과 다르다. 글자 그대로 복사한다." for item in false_quotes(document, facts)]
    # The evaluation service recomputes a common metric only where its own evidence ID is cited.
    restated = [f"근거 {item['id']}이 확정 지표 {name}를 다시 적었다. 그 값과 경로를 빼고 본문에서 [{METRIC_EVIDENCE[name]}]로 인용한다."
                for item in document["evidence"] for name, path in metric_paths.items() if path in item["paths"]]
    return quotes + restated + [f"{field}에 투자 권유로 읽히는 표현이 있다: {match[0]}"
                                for field, text in small_texts(document).items() if (match := ADVICE.search(text or ""))]


def evaluate_small(payload: dict, conversation: Conversation) -> dict:
    meta, snapshot, company_id = payload["meta"], payload["snapshot"], payload["companyId"]
    cutoff = parse_time(meta.get("asOf"))
    if (cutoff is None or parse_time(snapshot.get("asOf")) != cutoff or snapshot.get("companyId") != company_id
            or snapshot.get("snapshotId") != payload["snapshotId"]):
        raise JobFailure("INPUT_INVALID", "스냅샷의 기업·스냅샷 ID 또는 마감이 요청과 다릅니다")
    if not valid_conditions(payload.get("conditions") or []):
        raise JobFailure("INPUT_INVALID", "승인 조건의 필드가 빠졌거나 ID가 중복됐습니다")
    facts, origins = citable_facts(snapshot, meta["asOf"])
    metrics, metric_paths = common_metrics(snapshot, facts)
    metric_ids = {METRIC_EVIDENCE[name] for name in metric_paths}
    conditions = applicable_conditions(payload.get("conditions") or [], company_id)
    given = "\n\n".join((
        to_json({"companyId": company_id, "asOf": meta["asOf"], "priceDate": snapshot.get("priceDate"),
                 "basis": snapshot.get("basis")}),
        "## 필수조건\n\n" + to_json(conditions),
        "## 확정 지표\n\n" + "\n".join(to_json(metric) for metric in metrics),
        "## 원본 자료\n\n" + "\n".join(f"{path} = {to_json(value)}" for path, value in facts.items()),
    ))

    def check(output) -> tuple[dict | None, list[str], list[str]]:
        if output is None:
            return None, [SHAPE_PROBLEM], []
        document = rewrite(output.model_dump())
        drop_unused_evidence(document)
        return document, small_problems(document, facts, metric_ids, conditions), small_suggestions(document, facts, metric_paths)

    def review(answer, problems):
        return conversation.ask(f"# 검증 입력\n\n{given}\n\n# 검증 대상 초안\n\n{answer}{failure_notes(problems)}")

    answer, output = conversation.ask(f"# 기업 평가 입력\n\n{given}")
    _, problems, suggestions = check(output)
    answer, output = review(answer, problems + suggestions)
    document, problems, suggestions = check(output)
    if problems or suggestions:
        reviewed, reviewed_problems = document, problems
        _, output = review(answer, problems + suggestions)
        document, problems, _ = check(output)
        if problems and not reviewed_problems:
            document, problems = reviewed, []  # Only the wording needed repair and the repair broke the document.
    if problems:
        raise JobFailure("OUTPUT_INVALID" if document is None else "VERIFICATION_FAILED", " ".join(problems)[:500])

    for item in false_quotes(document, facts):
        item["excerpt"] = closest_passage(item, facts)
    cited = []
    for m in metrics:
        if path := metric_paths.get(m["name"]):
            formula, inputs = metric_inputs(m, snapshot, facts, facts[path]) or (m["method"], [])
            scope = f" ({m['scope']})" if m["scope"] else ""
            cited.append({"id": METRIC_EVIDENCE[m["name"]], "paths": [path, *inputs], "periodUnit": f"{m['period']} · {m['unit']}",
                          "excerpt": f"{m['name']} {m['value']}{m['unit']} = {formula}{scope}"})
    sources = {source["sourceId"]: source for source in reversed(snapshot["sources"])}
    evidence = []
    for item in cited + document["evidence"]:
        references = [{"sourceId": source_id, "path": path}
                      for path in dict.fromkeys(item["paths"]) for source_id in origins[path]]
        used = [sources[source_id] for source_id in dict.fromkeys(ref["sourceId"] for ref in references)]
        evidence.append({
            "id": item["id"],
            "source": ", ".join(" ".join(str(s[k]) for k in ("sourceId", "kind", "reportType") if s.get(k)) for s in used),
            "availability": ", ".join(f"{s['sourceId']} {s['availability']['availableBy']}까지 가용 확인" for s in used),
            "periodUnit": item["periodUnit"], "excerpt": item["excerpt"], "references": references,
        })
    return {
        "meta": meta, "companyId": company_id, "evaluationId": payload["evaluationId"], "snapshotId": payload["snapshotId"],
        "valuation": {**document["valuation"], "valueRange": None},
        "metrics": metrics,
        "thesis": document["thesis"],
        # Every citable field was confirmed by the cutoff, so a STRICT document is verified by construction.
        "comparability": {**document["comparability"],
                          "timeStatus": "VERIFIED" if meta.get("timeMode") == "STRICT" else "UNVERIFIED"},
        "evidence": evidence,
        "run": conversation.run(SMALL_PROMPT_VERSION),
    }


# Large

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


def valid_batch(payload: dict) -> bool:
    """Complete conditions and present, unique company IDs; otherwise the whole batch is INVALID_INPUT."""
    companies = [entry.get("companyId") for entry in payload["entries"]]
    return (bool(companies) and valid_conditions(payload["conditions"])
            and all(isinstance(item, str) and item for item in companies) and len(set(companies)) == len(companies))


def same_meta(one, other) -> bool:
    """Equal metadata; the cutoff may be written in another offset."""
    if not isinstance(one, dict) or not isinstance(other, dict):
        return False
    return (parse_time(one.get("asOf")) == parse_time(other.get("asOf"))
            and {**one, "asOf": None} == {**other, "asOf": None})


def document_problem(entry: dict, meta: dict) -> str | None:
    """Why a completed Small document cannot go to the Large model (evaluation contract v2 §4), or None."""
    document = entry["evaluation"]
    if (any(document.get(key) != entry.get(expected) for key, expected in (
            ("companyId", "companyId"), ("evaluationId", "expectedEvaluationId"), ("snapshotId", "expectedSnapshotId")))
            or not same_meta(document.get("meta"), meta)):
        return "평가 문서의 기업·평가·스냅샷 ID 또는 기준 정보가 배치와 다름"
    if not (all(isinstance(document.get(key), dict) for key in ("valuation", "thesis", "comparability"))
            and all(isinstance(document.get(key), list) for key in ("metrics", "evidence"))):
        return "평가 문서의 필수 항목이 빠짐"
    comparability, linked = document["comparability"], set()
    for item in document["evidence"]:
        references = item.get("references") or []
        if not all(isinstance(ref, dict) and isinstance(ref.get("sourceId"), str) and ref["sourceId"].strip()
                   and isinstance(ref.get("path"), str) and ref["path"].startswith("/") for ref in references):
            return f"근거 {item.get('id')}의 출처 참조에 sourceId 또는 path가 없음"
        if references:
            linked.add(item.get("id"))
    comparable = comparability.get("status") == "COMPARABLE"
    if comparable and not linked:
        return "비교 가능으로 판정했지만 출처가 연결된 근거가 없음"
    if comparable and meta.get("timeMode") == "STRICT" and comparability.get("timeStatus") != "VERIFIED":
        return "비교 가능으로 판정했지만 시점 상태가 VERIFIED가 아님"
    checks = comparability.get("conditionChecks") or []
    violated = [check for check in checks if check.get("result") == "VIOLATED"]
    if bool(violated) != (comparability.get("status") == "MINIMUM_CONDITION_FAILED"):
        return "필수조건 점검 결과와 비교 상태가 서로 맞지 않음"
    if any(not check.get("evidenceIds") or not set(check["evidenceIds"]) <= linked for check in violated):
        return "필수조건 위반의 근거가 출처와 연결되지 않음"
    return None


def review_mismatched(payload: dict) -> dict:
    """The batch with each document that fails the hand-over check replaced by its review reason."""
    entries = []
    for entry in payload["entries"]:
        if entry.get("runStatus") == "COMPLETED" and isinstance(entry.get("evaluation"), dict):
            if problem := document_problem(entry, payload["meta"]):
                entry = {**entry, "evaluation": None, "reviewReason": problem}
        entries.append(entry)
    return {**payload, "entries": entries}


def not_compared_row(entry: dict, status: str, reason: str) -> dict:
    completed = entry.get("runStatus") == "COMPLETED"
    return {"companyId": entry.get("companyId"), "evaluationId": entry.get("expectedEvaluationId") if completed else None,
            "status": status, "reason": reason}


def split_entries(payload: dict) -> tuple[list[dict], list[dict]]:
    """Entries Large may compare, and the ``notCompared`` rows of the others."""
    comparable, not_compared = [], []
    for e in payload["entries"]:
        run_status = e.get("runStatus")
        evaluation = e.get("evaluation")
        if not isinstance(evaluation, dict):
            evaluation = {}
        comparability = evaluation.get("comparability") or {}
        status = comparability.get("status")
        price = (evaluation.get("valuation") or {}).get("priceAttractiveness")
        if run_status != "COMPLETED":
            status = run_status
        elif (
            status not in COMPARABILITY
            or (status == "COMPARABLE" and price not in COMPARABLE_PRICE_GRADES)
            or not conditions_match(payload["conditions"], evaluation, e.get("companyId"))
        ):
            status = "REVIEW_REQUIRED"
        if status == "COMPARABLE":
            comparable.append(e)
        else:
            reason = e.get("reviewReason") or comparability.get("reason") or f"실행 상태 {status}"
            not_compared.append(not_compared_row(e, status, reason))
    return comparable, not_compared


def selection_result(payload: dict, verdicts: list[dict], candidates: list[dict], not_compared: list[dict],
                     summary: str, boundary: str, run: dict) -> dict:
    """Counts, outcome and publication flags from the per-company outcomes (evaluation contract v2 §5)."""
    counts = Counter(item["status"] for item in not_compared)
    total = len(verdicts) + len(not_compared)
    if not total:
        completion, batch_result = "INVALID", "INVALID_INPUT"
    else:
        completion = "PARTIAL" if counts["FAILED"] + counts["NOT_EVALUATED"] + counts["REVIEW_REQUIRED"] else "FULL"
        batch_result = "SELECTED" if candidates else "NO_CANDIDATES_AMONG_COMPARED" if verdicts else "NO_COMPARABLE"
    strict_full = payload["meta"].get("timeMode") == "STRICT" and completion == "FULL"
    return {
        "meta": payload["meta"],
        "selectionId": payload["selectionId"],
        "completion": completion,
        "batchResult": batch_result,
        "normalZeroCandidates": (
            strict_full and batch_result == "NO_CANDIDATES_AMONG_COMPARED"
            and not counts["DATA_INSUFFICIENT"] and not counts["JUDGMENT_DEFERRED"]
        ),
        "publishable": strict_full and bool(candidates),
        "counts": {
            "total": total, "compared": len(verdicts), "selected": len(candidates),
            "dataInsufficient": counts["DATA_INSUFFICIENT"], "judgmentDeferred": counts["JUDGMENT_DEFERRED"],
            "minimumConditionFailed": counts["MINIMUM_CONDITION_FAILED"], "failed": counts["FAILED"],
            "notEvaluated": counts["NOT_EVALUATED"], "reviewRequired": counts["REVIEW_REQUIRED"],
        },
        "summaryReason": summary,
        "candidates": candidates,
        "verdicts": verdicts,
        "notCompared": not_compared,
        "boundary": boundary,
        "run": run,
    }


def large_problems(document: dict, evidence: dict[str, set[str]]) -> list[str]:
    problems = []
    judged = [item["companyId"] for item in document["verdicts"]]
    if sorted(judged) != sorted(evidence):
        missing, extra = sorted(set(evidence) - set(judged)), sorted(set(judged) - set(evidence))
        problems.append(f"verdicts에 모든 기업이 한 번씩 있어야 한다. 빠짐: {missing}, 입력에 없음: {extra}")
    selected = sorted(item["companyId"] for item in document["verdicts"] if item["verdict"] == "CANDIDATE")
    if selected != sorted(item["companyId"] for item in document["candidates"]):
        problems.append("candidates가 CANDIDATE로 판정한 기업과 다르다.")
    if len(selected) > 3:
        problems.append("후보는 최대 3곳이다.")
    texts = [(item["companyId"], "reason", item["reason"]) for item in document["verdicts"]]
    texts += [(item["companyId"], field, text) for item in document["candidates"]
              for field, text in item.items() if field != "companyId"]
    for company_id, field, text in texts:
        cited = company_citations(text)
        unknown = [f"{company}/{item}" for company, item in cited if item not in evidence.get(company, ())]
        if unknown:
            problems.append(f"{company_id}의 {field}가 없는 근거 {', '.join(unknown)}을 인용했다.")
        if field in CITED_CANDIDATE_FIELDS and company_id not in {company for company, _ in cited}:
            problems.append(f"{company_id}의 {field}에 해당 기업의 근거 인용이 없다.")
        if not text.strip():
            problems.append(f"{company_id}의 {field}가 비어 있다.")
        if field != "reason" and (match := ADVICE.search(text)):
            problems.append(f"{company_id}의 {field}에 투자 권유로 읽히는 표현이 있다: {match[0]}")
    if not document["summaryReason"].strip():
        problems.append("summaryReason이 비어 있다.")
    if match := ADVICE.search(document["summaryReason"]):
        problems.append(f"summaryReason에 투자 권유로 읽히는 표현이 있다: {match[0]}")
    return problems


def evaluate_large(payload: dict, conversation: Conversation) -> dict:
    if not valid_batch(payload):
        return selection_result(payload, [], [], [], "입력 목록의 기업 ID나 승인 조건이 빠졌거나 중복됐다.", "없음",
                                conversation.run(LARGE_PROMPT_VERSION))
    comparable, not_compared = split_entries(review_mismatched(payload))
    if not comparable:
        return selection_result(payload, [], [], not_compared, "비교할 수 있는 기업이 없다.", "없음",
                                conversation.run(LARGE_PROMPT_VERSION))
    evidence, documents = {}, []
    for entry in comparable:
        evaluation = entry["evaluation"]
        citable = [item for item in evaluation["evidence"] if item.get("references")]
        evidence[entry["companyId"]] = {item["id"] for item in citable}
        documents.append(to_json({
            "companyId": entry["companyId"],
            **{key: evaluation[key] for key in ("valuation", "metrics", "thesis", "comparability")},
            "evidence": [{key: value for key, value in item.items() if key != "references"} for item in citable],
        }))
    given = (f"# 선정 입력\n\n기준 시점: {payload['meta'].get('asOf')}\n\n## 승인 조건\n\n{to_json(payload['conditions'])}"
             "\n\n## 기업별 평가 문서\n\n" + "\n\n".join(documents))

    def check(output):
        if output is None:
            return None, [SHAPE_PROBLEM]
        document = rewrite(output.model_dump())
        return document, large_problems(document, evidence)

    answer, output = conversation.ask(given)
    document, problems = check(output)
    if problems:
        _, output = conversation.ask(f"{given}\n\n# 이전 답\n\n{answer}{failure_notes(problems)}")
        document, problems = check(output)
    if problems:
        raise JobFailure("OUTPUT_INVALID" if document is None else "VERIFICATION_FAILED", " ".join(problems)[:500])

    entries = {entry["companyId"]: entry for entry in comparable}
    verdicts = []
    for item in document["verdicts"]:
        entry = entries[item["companyId"]]
        if item["verdict"] == "REVIEW_REQUIRED":
            not_compared.append(not_compared_row(entry, "REVIEW_REQUIRED", item["reason"]))
        else:
            verdicts.append({**item, "evaluationId": entry["expectedEvaluationId"]})
    candidates = [{**item, "evaluationId": entries[item["companyId"]]["expectedEvaluationId"]}
                  for item in document["candidates"]]
    return selection_result(payload, verdicts, candidates, not_compared, document["summaryReason"], document["boundary"],
                            conversation.run(LARGE_PROMPT_VERSION))


def evaluate(kind: str, payload: dict) -> dict:
    """Run one job and log its cost. The log has no model input, output or key."""
    started = monotonic()
    if kind == "small":
        work, request_id = evaluate_small, payload["evaluationId"]
        conversation = Conversation(SMALL_MODEL, SMALL_PROMPT, SmallOutput)
    else:
        work, request_id = evaluate_large, payload["selectionId"]
        conversation = Conversation(LARGE_MODEL, LARGE_PROMPT, LargeOutput)
    outcome = "OUTPUT_INVALID"
    try:
        result = work(payload, conversation)
        outcome = "COMPLETED"
        return result
    except JobFailure as failure:
        outcome = failure.code
        raise
    finally:
        LOGGER.info("%s %s %s model=%s calls=%d inputTokens=%d outputTokens=%d seconds=%.1f", kind, request_id, outcome,
                    conversation.model, conversation.calls, conversation.usage["inputTokens"],
                    conversation.usage["outputTokens"], monotonic() - started)
