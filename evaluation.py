"""Small and Large evaluation through SSAFY GMS.

The model writes judgments and prose. IDs, metadata, metric values, source links, counts and publication flags are
filled in by code, and the checks the evaluation service applies (EvaluationEngine API §4) run here first, so that a
fixable mistake is repaired instead of costing the batch its publication.
"""

from collections import Counter
from datetime import date, datetime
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
NO_UPSTREAM_ANSWER = (502, 504)  # The gateway forwarded the call, so the model may have processed and charged it.
GMS_KEY_INDEX = [0]  # The key in use (GMS_KEY=key1,key2). Moves on when GMS refuses a key and stays there until restart.


def gms_keys() -> list[str]:
    return [key.strip() for key in os.environ.get("GMS_KEY", "").split(",") if key.strip()]


def next_gms_key(keys: list[str], refused: int) -> None:
    """Switch to the next key after GMS refused the current one. A refused call was not processed, so it is not charged."""
    GMS_KEY_INDEX[0] = (GMS_KEY_INDEX[0] + 1) % len(keys)
    LOGGER.warning("GMS refused key %d (HTTP %d), switching to key %d", (GMS_KEY_INDEX[0] - 1) % len(keys) + 1,
                   refused, GMS_KEY_INDEX[0] + 1)
QUOTE_LENGTH = 300

METRIC_UNITS = {"PER": ("MULTIPLE", "배"), "PBR": ("MULTIPLE", "배"), "ROE": ("RATIO", "%"), "FCF_YIELD": ("RATIO", "%")}
METRIC_EVIDENCE = {name: f"E{number:02d}" for number, name in enumerate(METRIC_UNITS, 1)}
AVAILABILITY_METHODS = ("SOURCE_RECORD", "ARCHIVED_RESPONSE")
COMPARABILITY = ("COMPARABLE", "DATA_INSUFFICIENT", "JUDGMENT_DEFERRED", "MINIMUM_CONDITION_FAILED")
CONDITION_FIELDS = ("conditionId", "target", "criterion", "requiredEvidence")
UNCONFIRMED_BOUNDARY = "선정 경계 확인 불가"
COMPARABLE_PRICE_GRADES = ("ATTRACTIVE", "MIXED", "UNATTRACTIVE")
# Distinguish investor instructions from disclosures about transactions and governance.
ADVICE = re.compile(
    r"목표\s*주가|(?:매수|매도|(?:종목|주식|이 회사|이 기업)(?:에|을|를)?\s*(?:투자|보유|매입|매각))"
    r"(?:을|를|하는\s*것을)?\s*(?:강력\s*)?"
    r"(?:추천|권유|권장|권합|권하|하세요|하십시오|하시기\s*바|하라|해야|합시다|적기|기회)"
    r"|(?:종목|주식|이 기업|이 회사)(?:을|를)?\s*추천|추천\s*(?:종목|주식|기업)"
    r"|(?:지금|즉시|당장)\s*(?:사세요|파세요|매수|매도|(?:사도|팔아도)\s*(?:좋|괜찮))"
    r"|(?:^|[.!?]\s*|지금\s*|투자\s*|보유\s*|종목\s*|주식\s*)비중을?\s*(?:확대|축소)할\s*(?:시점|때)"
    r"|투자(?:하세요|하십시오|하시기\s*바|를?\s*(?:추천|권합))"
    r"|(?:매수|매도|투자)(?:할\s*만\s*(?:하다|합니다)|(?:할\s*만한|하기\s*좋은)\s*(?:종목|기업|주식|회사|가격|시점|때))"
    r"|(?<!공개)(?:매수|매도)\s*의견"
)
AMBIGUOUS = re.compile(
    r"(?<![가-힣])(?<!자사주 )(?<!자기주식 )(?<!장내 )(?<!장외 )매[수도](?!가능|청구|선택)"
    r"|(?<![가-힣])추천(?!위원회)|비교\s*대상|(?<![가-힣])투자해야"
)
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
    keys = gms_keys()
    if not keys:
        raise JobFailure("LLM_UNAVAILABLE", "GMS_KEY가 설정되지 않았습니다")
    attempt, untried = 0, len(keys) - 1
    while True:
        attempt += 1
        wait = 5 * 2 ** attempt
        request = Request(GMS_URL, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
                          headers={"Content-Type": "application/json",
                                   "Authorization": "Bearer " + keys[GMS_KEY_INDEX[0] % len(keys)]})
        try:
            with OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
                body = response.read()
            break
        except HTTPError as exc:
            exc.close()
            if exc.code in NO_UPSTREAM_ANSWER:
                raise JobFailure("LLM_RESULT_LOST", f"GMS 응답을 받지 못했습니다: HTTP {exc.code}") from None
            if untried:
                untried, attempt = untried - 1, attempt - 1
                next_gms_key(keys, exc.code)
                continue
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
            # The header could not be built, so nothing was sent.
            raise JobFailure("LLM_UNAVAILABLE", "GMS_KEY의 형식이 잘못됐습니다") from None
        if not unprocessed or attempt == MAX_ATTEMPTS:
            raise JobFailure("LLM_UNAVAILABLE", f"GMS 호출 실패: {reason}") from None
        wait = min(wait, MAX_WAIT_SECONDS)
        LOGGER.warning("GMS %s, attempt %d/%d, retry in %ds", reason, attempt, MAX_ATTEMPTS, wait)
        sleep(wait)
    try:
        result = json.loads(body)
    except ValueError:
        raise JobFailure("LLM_RESULT_LOST", "GMS 응답이 JSON이 아닙니다") from None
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
        self.usage.update(inputTokens=usage.get("input_tokens") or 0, outputTokens=usage.get("output_tokens") or 0)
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


REPORT_NAMES = {"FY": "사업보고서", "ANNUAL": "사업보고서", "H1": "반기보고서", "Q1": "1분기보고서", "Q3": "3분기보고서"}
REPORT_MENTION = re.compile(r"(?:사업|분기|반기)\s*보고서")


def report_name(source: dict) -> str | None:
    """A periodic report as readers know it, or None when the source does not say which one it is."""
    name, end = REPORT_NAMES.get(source.get("reportType")), source.get("periodEnd")
    return f"{name}({end} 기준)" if source.get("kind") == "DART_REPORT" and name and end else None


def excerpt_reports(facts: dict, origins: dict, sources: dict) -> dict[str, str]:
    """The reports each text excerpt was taken from. The excerpts stand in for report summaries, unchanged."""
    reports = {}
    for path, value in facts.items():
        if path.endswith(DOCUMENT_FIELDS) and isinstance(value, str):
            names = [report_name(sources[source_id]) for source_id in origins[path]]
            if names and all(names):
                reports[path] = ", ".join(dict.fromkeys(names))
    return reports


def with_report(period_unit: str, report: str) -> str:
    """The period label led by the report's name, in place of whatever report the model named."""
    rest = [part.strip() for part in re.split(r"\s·\s", period_unit) if part.strip() and not REPORT_MENTION.search(part)]
    return " · ".join([report, *rest])


def split_valueless_rows(facts: dict) -> tuple[dict, list[str]]:
    """Facts without the list rows that hold only a period, and a label for each of those rows.

    Such a row says that a value is missing. Quoted as evidence it would show the reader a bare period.
    """
    rows = {}
    for path in facts:
        row, _, key = path.rpartition("/")
        if row.rpartition("/")[2].isdecimal():
            rows.setdefault(row, set()).add(key)
    empty = {row for row, keys in rows.items() if keys <= {"period", "periodType"}}
    return ({path: value for path, value in facts.items() if path.rpartition("/")[0] not in empty},
            [f"{row} ({facts.get(row + '/period', '기간 없음')})" for row in rows if row in empty])


COMPANY_TYPES = {"GENERAL": "일반", "CYCLICAL": "사이클", "BANK_INSURANCE": "은행·보험",
                 "CAPITAL_MARKETS": "증권·자본시장", "HOLDING": "지주"}


def calendar_date(value) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def reference_context(snapshot: dict, facts: dict, cutoff: datetime, screening=None) -> str:
    """What helps to read the material but has no source to cite: separate statements, the company type, the sector and
    its search period.

    Only known codes and formats pass, rewritten in our words. A correction filed after the cutoff must not even be
    hinted at, so every other issue is dropped without a trace.
    """
    issues, outlook = snapshot.get("issues"), (snapshot.get("sections") or {}).get("sectorOutlook")
    separate = set()
    for issue in issues if isinstance(issues, list) else []:
        if isinstance(issue, dict) and issue.get("code") == "SEPARATE_FALLBACK":
            if match := re.fullmatch(r"fnlttSinglAcntAll (\d{4})\.(0[1-9]|1[0-2])", str(issue.get("data"))):
                separate.add((int(match[1]), int(match[2])))
    lines = []
    history = {facts.get(path.removesuffix("consolidation") + "period"): value for path, value in facts.items()
               if re.fullmatch(r"/sections/valuation/annualHistory/\d+/consolidation", path)}
    if history:
        # An annual report also fills the years before it, so its date does not tell which years are separate. The rows do.
        separate = {(year, month) for year, month in separate if month != 12}
        if (snapshot.get("basis") or {}).get("consolidation") == "CONSOLIDATED":
            lines = [f"- {period} 자료는 별도 재무" for period in sorted(filter(None, history)) if history[period] == "SEPARATE"]
    lines += [f"- {year}년 {month}월 자료는 별도 재무" for year, month in sorted(separate)]
    company_type = screening.get("companyType") if isinstance(screening, dict) else None
    if isinstance(company_type, str) and company_type in COMPANY_TYPES:
        lines.append(f"- 기업 유형(사전 선별의 분류): {COMPANY_TYPES[company_type]}")
    outlook = outlook if isinstance(outlook, dict) else {}
    sector, period = outlook.get("sector"), outlook.get("period")
    if isinstance(sector, str) and re.fullmatch(r"[가-힣A-Za-z0-9·&/ ]{1,20}", sector):
        lines.append(f"- 업종(잠정 분류): {sector}")
    start, end = (calendar_date(period.get(key)) for key in ("from", "to")) if isinstance(period, dict) else (None, None)
    if start and end and start <= end <= cutoff.date():
        lines.append(f"- 업종 동향 조회 기간: {start} ~ {end}")
    return "\n".join(lines)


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


def cash_flow_scope_note(snapshot: dict, facts: dict) -> str:
    """The limit of FCF_YIELD on consolidated statements: group cash flow over the parent's market cap.

    The minority share of equity only hints at the size of the gap. It is never applied to the cash flow.
    """
    if (snapshot.get("basis") or {}).get("consolidation") != "CONSOLIDATED":
        return ""
    rows = ((snapshot.get("sections") or {}).get("coreFinancials") or {}).get("rows") or []
    years = {row["period"]: index for index, row in enumerate(rows) if row.get("periodType") == "FY" and row.get("period")}
    label, share = "자본 기준 비지배지분 비율(참고값)", "확인 불가"
    if years:
        year = max(years)  # An older year never stands in for the latest one.
        if rows[years[year]].get("consolidation") == "SEPARATE":  # The metric then rests on separate statements too.
            return ""
        total, own = (facts.get(f"/sections/coreFinancials/rows/{years[year]}/{key}")
                      for key in ("totalEquity", "equityControlling"))
        if type(total) is int and type(own) is int and total > 0:
            label = f"{year} {label}"
            share = f"{(Decimal(total - own) * 100 / total).quantize(Decimal('0.1'), ROUND_HALF_UP)}%"
    return ("\n\n주의: FCF_YIELD는 연결 전체 기준이며 비지배주주 몫이 분리되지 않았다(연결 전체 현금흐름 ÷ 모회사 시가총액).\n"
            f"{label}: {share}. 이 비율은 현금흐름 귀속 비율이 아니다. FCF_YIELD에 곱하거나 빼서 값을 고치지 않는다.")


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


TAG = re.compile(r"\[(?:[^\[\]/\s]+/)?E\d+\]")
INTERNAL = re.compile(
    r"\b(?:Small|Large|COMPARABLE|REVIEW_REQUIRED|NOT_APPLICABLE|DATA_INSUFFICIENT|"
    r"JUDGMENT_DEFERRED|MINIMUM_CONDITION_FAILED|PARTIAL|FULL|CANDIDATE)(?![A-Za-z_])"
    r"|스냅샷|/sections/|평가\s*배치|배치\s*결과|비교\s*대상\s*중\s*일부가?\s*(?:제외|빠)"
    r"|(?:평가|비교)에서\s*(?:빠진|제외)|예상\s*수익률|적정\s*주가"
    r"|(?:평가|비교)(?:한|한 전체| 대상(?:인)?)\s*\d+\s*(?:곳|개사|개 기업|개 종목)"
    r"|(?:평가|비교)한\s*기업(?:은|이| 수는)?\s*(?:총\s*)?\d+\s*(?:곳|개사|개)"
    r"|\d+\s*(?:곳|개사|개 기업|개 종목)(?:을|를| 중| 가운데)?\s*(?:평가|비교)"
)
CURRENT_METRIC_FIELDS = ("priceRationale", "priceBasis", "shareSummary")
METRIC_CLAIM = re.compile(
    r"(?<![A-Za-z_])(PER|PBR|ROE|FCF_YIELD|FCF 수익률)(?:은|는|이|가)?\s*[:=]?\s*"
    r"(?:약\s*)?([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(배|%)?"
)

# A figure of the latest four quarters (or quarter end, for PBR) says so right before its name, right before its number
# or in parentheses after it. Anything looser may qualify another word, such as the income that moved an annual PER.
RECENT_LABELS = {"PER": "최근 4분기 PER", "PBR": "최근 분기 말 PBR", "ROE": "최근 4분기 ROE"}
RECENT_BASIS = (r"(?:TTM|최근\s*(?:4|네)\s*개?\s*분기|최근\s*분기(?:\s*말)?)"
                r"(?:\s*(?:\([^()]*\)|순이익|이익|실적|기준|현재|누적|합산|계산한|산출한|으로|로|의|은|는))*\s*")
RECENT_BEFORE = re.compile(RECENT_BASIS + "$")
RECENT_AFTER = re.compile(r"\s*\((?:[^()배%]*[,·\s])?" + RECENT_BASIS + r"\)")
RECENT_FIGURE = re.compile(RECENT_BASIS + r"\)?\s*(?:은|는|이|가)?\s*(?:약\s*)?([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(배|%)"
                           r"(?!\s*(?:증가|감소|상승|하락|개선|성장|늘|줄))")
LIST_JOIN = re.compile(r"\s*(?:\[[^\[\]]*\]\s*)*(?:이고|이며|와|과|및)?\s*[,·/]?\s*")
METRIC_WORD = re.compile(r"(?<![A-Za-z_])(?:PER|PBR|ROE|ROIC|FCF)|[가-힣]+[률율]")


def has_body(text: str) -> bool:
    return any(char.isalpha() for char in TAG.sub("", text))


def reader_problems(field: str, text: str) -> list[str]:
    if match := ADVICE.search(text) or INTERNAL.search(text):
        return [f"{field}에 이용자에게 노출할 수 없는 표현이 있다: {match[0]}"]
    return []


def wording_suggestions(fields: dict[str, str | None]) -> list[str]:
    return [f"{field}의 '{match[0]}'가 투자 권유나 내부 용어로 읽히지 않도록 뜻을 분명히 한다."
            for field, text in fields.items() if text and (match := AMBIGUOUS.search(text))
            and not ADVICE.search(text) and not INTERNAL.search(text)]


def other_metric_context(text: str, match: re.Match, period: str | None, recent: bool = False) -> bool:
    """Scope qualifiers to this figure so a prior-year comparison or a scenario cannot mask a current claim.

    ``recent`` is for a figure already known to be of the latest quarters: only what follows the previous figure
    qualifies it, and a quarter outside its period makes it a past one.
    """
    sentence = re.split(r"[.!?](?!\d)|현재|올해|이번|확정", text[:match.start()])[-1]
    before = re.split(r"[,;]|보다|대비", sentence)[-1][-24:]
    after = re.split(r"[.!?,;]|이며|이고|지만|\[|PER|PBR|ROE|FCF", text[match.end():], maxsplit=1)[0][:30]
    if recent:
        before = re.split(r"\d\s*[배%]", before)[-1]
        if any(quarter not in (period or "") for quarter in re.findall(r"\d{4}Q\d", before + match[0] + after)):
            return True
    elif re.search(r"TTM|분기", before):
        return True
    if re.search(r"추정|가정|과거|평균|정상화|예상|동종|업종|경쟁|타사|전년|작년|지난해|전기(?:\s|말)|\d년 전|향후|내년", before):
        return True
    years = re.findall(r"FY(\d{4})|(\d{4})년", before)
    if years and period and "".join(years[-1]) not in period:
        return True
    scenario = r"(?<![반측화표국전방])면(?=[\s,]|$)|경우|가정|전제|더라도|[할될질] 때|(?:감소|증가|하락|상승|둔화|악화|초과|미달|지속)\s*시(?:에|\s|$)"
    return bool(re.search(scenario, sentence)
                or re.search(scenario + r"|시에는|철회 조건|는지|여부|적이? 있|목표|^\s*보다|^\s*(?:이상\s*)?(?:높|낮)은", after))


def agrees(value: Decimal, expected: Decimal, rest: str) -> bool:
    """Whether a written figure, or the limit it is when ``rest`` goes on with 이하 and the like, fits the exact value."""
    comparison = re.match(r"\s*(미만|이하|이상|초과)", rest)
    if comparison:
        return {"미만": expected < value, "이하": expected <= value,
                "이상": expected >= value, "초과": expected > value}[comparison[1]]
    return abs(value - expected) <= Decimal("0.5").scaleb(value.as_tuple().exponent)


def is_recent(text: str, match: re.Match) -> bool:
    """Whether a ``METRIC_CLAIM`` is written as a figure of the latest quarters instead of the fixed annual one."""
    basis = RECENT_BEFORE.search(text[:match.start()]) or RECENT_AFTER.match(text[match.end():])
    # A single quarter's income is not the four-quarter basis of PER and ROE.
    return bool(basis) and match[1] in RECENT_LABELS and (
        match[1] == "PBR" or bool(re.search(r"TTM|최근\s*(?:4|네)", basis[0])))


def listed_after_recent(text: str, match: re.Match) -> bool:
    """Whether a claim directly continues a list opened as recent, as ROE does in "최근 4분기 PER 5배, ROE 12%"."""
    listed = False
    previous = None
    for claim in METRIC_CLAIM.finditer(text, 0, match.end()):
        listed = bool(previous and (listed or is_recent(text, previous))
                      and LIST_JOIN.fullmatch(text, previous.end(), claim.start()))
        if claim.start() == match.start():
            return listed
        previous = claim
    return False


def recent_metrics(snapshot: dict, facts: dict) -> dict[str, dict]:
    """The provided PER and ROE of the latest four quarters and PBR of the latest quarter end, as far as citable."""
    rows = ((snapshot.get("sections") or {}).get("valuation") or {}).get("screeningMetrics") or []
    found = {}
    for index, row in enumerate(rows):
        name = row.get("name")
        path = f"/sections/valuation/screeningMetrics/{index}/value"
        if (name in RECENT_LABELS and name not in found and isinstance(facts.get(path), (int, float))
                and row.get("periodType") == ("QUARTER" if name == "PBR" else "TTM") and row.get("unit") == METRIC_UNITS[name][0]):
            shown = Decimal(str(facts[path])) * (100 if row["unit"] == "RATIO" else 1)
            found[name] = {"value": shown, "shown": measure(facts[path], row["unit"]), "period": row.get("period"),
                           "unit": METRIC_UNITS[name][1], "path": path}
    return found


def recent_suggestions(fields: dict[str, str | None], recent: dict[str, dict]) -> list[str]:
    """Figures written as TTM or of the latest quarters that differ from the provided ones. Never a reason to fail."""
    found = []
    for field, text in fields.items():
        claims = [(m[1], m[2], m[3], m) for m in METRIC_CLAIM.finditer(text or "") if is_recent(text, m)]
        for m in RECENT_FIGURE.finditer(text or ""):  # "PER은 연간 10배, TTM 9배": the name came earlier.
            names = METRIC_WORD.findall(re.split(r"[.!?](?!\d)", text[:m.start()])[-1])
            if names:
                claims.append((names[-1], m[1], m[2], m))
        for name, number, unit, match in claims:
            metric = recent.get(name)
            if (not metric or (unit and unit != metric["unit"])
                    or other_metric_context(text, match, metric["period"], recent=True)
                    or agrees(Decimal(number.replace(",", "")), metric["value"], text[match.end():])):
                continue
            found.append(f"{field}의 {RECENT_LABELS[name]} {number}{unit or ''}: 원본 자료의 값 {metric['shown']}({metric['period']})로 고치고 "
                         f"{metric['path']}를 근거로 인용한다. 추정·가정·과거·다른 기업의 값이면 그 뜻이 드러나게 쓴다.")
    return found


def metric_mismatches(field: str, text: str, metrics: list[dict], company: str = "",
                      recent: dict[str, dict] | None = None) -> list[tuple[bool, str]]:
    """Explicit figures of a fixed metric that differ from it (True) or lack its citation (False).

    A figure listed after a recent one passes only as the provided value in ``recent``. Without ``recent``, as in
    Large, it cannot be compared and is never a reason to fail.
    """
    found = []
    for match in METRIC_CLAIM.finditer(text):
        name, number, unit = match.groups()
        if name == "FCF 수익률":
            name = "FCF_YIELD"
        metric = next((m for m in metrics if m.get("name") == name), None)
        if not metric or metric.get("value") is None:
            continue
        if is_recent(text, match) or other_metric_context(text, match, metric.get("period")):
            continue
        value = Decimal(number.replace(",", ""))
        expected = Decimal(str(metric["value"]))
        tags = [f"[{company}{item}]" for item in metric.get("evidenceIds", [])]
        if (unit and unit != metric["unit"]) or not agrees(value, expected, text[match.end():]):
            listed = listed_after_recent(text, match)
            latest = (recent or {}).get(name)
            if (listed and latest and (not unit or unit == latest["unit"])
                    and agrees(value, latest["value"], text[match.end():])):
                continue
            found.append((not listed or recent is not None, f"{field}의 {name} {match[2]}{unit or ''}: 현재 값이면 확정값 {expected}{metric['unit']}로 고친다. "
                                "가정·과거·다른 기업의 값이면 계산은 남기고 그 뜻이 드러나게 쓴다."))
        elif not field.endswith("shareSummary") and not any(tag in text for tag in tags):
            found.append((False, f"{field}의 {name}에는 해당 지표의 근거 {' '.join(tags)}를 인용한다."))
    return found


def metric_problems(field: str, text: str, metrics: list[dict], company: str = "",
                    recent: dict[str, dict] | None = None) -> list[str]:
    """Only a wrong current figure in the price judgment or the public one-liner is a reason to fail."""
    if field.rpartition(".")[2] not in CURRENT_METRIC_FIELDS:
        return []
    return [message for wrong, message in metric_mismatches(field, text, metrics, company, recent) if wrong]


def metric_suggestions(fields: dict[str, str | None], metrics: list[dict], company: str = "",
                       recent: dict[str, dict] | None = None) -> list[str]:
    """Wording cannot always tell a scenario from a current figure, so other mismatches are only sent back."""
    return [message for field, text in fields.items() if text
            for wrong, message in metric_mismatches(field, text, metrics, company, recent)
            if not (wrong and field.rpartition(".")[2] in CURRENT_METRIC_FIELDS)]


# Small

REFERENCE_GUIDE = (
    "자료의 범위와 한계를 이해하는 데만 쓴다. 출처가 연결되지 않아 evidence의 paths나 excerpt에 넣을 수 없고, "
    "이것만으로 주장·등급·판정을 정하지 않는다. 별도 재무로 적힌 기간은 연결 기간과 범위가 달라, 그 기간이 든 비교나 "
    "여러 해 지표는 어긋날 수 있다. 업종과 기업 유형은 잠정 분류라 사업 내용은 원본 자료로 확인한다.")
FINANCIAL_FIELDS = {
    "revenue": "매출액", "operatingIncome": "영업이익", "netIncome": "순이익",
    "netIncomeControlling": "지배주주 순이익", "equityControlling": "지배주주 자본",
    "totalAssets": "자산총계", "totalEquity": "자본총계", "totalLiabilities": "부채총계",
    "borrowings": "차입금", "cash": "현금", "cfo": "영업현금흐름", "cfi": "투자현금흐름",
    "cff": "재무현금흐름", "capex": "유형·무형자산 취득",
}
BALANCE_FIELDS = ("equityControlling", "totalAssets", "totalEquity", "totalLiabilities", "borrowings", "cash")
MARKET_FIELDS = {"/sections/valuation/marketCap": "시가총액", "/sections/valuation/close": "종가"}
DOCUMENT_FIELDS = ("/summary", "/relatedTransactions", "/internalControlOpinion", "/convertibles", "/title")


# What each screening metric measures; the snapshot names them by code and gives the unit.
SCREENING_LABELS = {
    "PER": "최근 4분기 PER", "PBR": "최근 분기 말 PBR", "ROE": "최근 4분기 순이익 기준 ROE",
    "OPERATING_INCOME": "최근 4분기 영업이익", "NET_INCOME_TO_OPERATING_INCOME": "최근 4분기 영업이익 대비 순이익",
    "TOTAL_EQUITY": "자본총계", "DEBT_RATIO": "부채비율", "DEBT_RATIO_CHANGE": "부채비율 변화(직전 사업연도 말 대비)",
    "INTEREST_COVERAGE": "영업이익 ÷ 이자 지급액", "ANNUAL_YEARS": "연간 재무가 있는 사업연도 수",
    "PER_NORMALIZED_5Y": "5개 연도 평균 순이익 기준 PER", "ROIC_5Y_AVG": "5개 연도 평균 ROIC",
    "OPERATING_MARGIN_5Y_AVG": "5개 연도 평균 영업이익률", "OPERATING_MARGIN_RANGE_5Y": "5개 연도 영업이익률 최고·최저 차이",
    "OPERATING_MARGIN_PERCENTILE_5Y": "5개 연도 중 영업이익률이 최근 4분기 이하인 연도 비율",
    "ROE_5Y_AVG": "5개 연도 평균 ROE", "ROE_RANGE_5Y": "5개 연도 ROE 최고·최저 차이",
    "OPERATING_PROFIT_YEARS_5Y": "5개 연도 중 영업이익 흑자 연수", "NET_INCOME_POSITIVE_YEARS_5Y": "5개 연도 중 순이익 흑자 연수",
    "FCF_POSITIVE_YEARS_5Y": "5개 연도 중 투자 후 현금흐름 흑자 연수",
    "CFO_TO_NET_INCOME_5Y": "5개 연도 순이익 합계 대비 영업현금흐름 합계",
    "CFO_NEGATIVE_LAST2": "최근 2개 사업연도 중 영업현금흐름 적자 연수",
    "OPERATING_MARGIN_CHANGE_YOY": "분기 영업이익률 변화(전년 동기 대비)", "REVENUE_GROWTH_YOY": "분기 매출 증가율(전년 동기 대비)",
    "IMPROVED_QUARTERS_4Q": "최근 4분기 중 영업이익이 전년 동기보다 늘어난 분기 수",
    "DECLINED_QUARTERS_4Q": "최근 4분기 중 영업이익이 전년 동기보다 줄어든 분기 수",
    "PROFITABLE_QUARTERS_4Q": "최근 4분기 중 영업이익 흑자 분기 수",
}
ANNUAL_LABELS = {"PER": "PER", "PBR": "PBR", "ROE": "ROE", "ROIC": "ROIC", "FCF_YIELD": "FCF 수익률"}
POINT_METRICS = ("DEBT_RATIO_CHANGE", "OPERATING_MARGIN_RANGE_5Y", "ROE_RANGE_5Y", "OPERATING_MARGIN_CHANGE_YOY")
DIVIDEND_FIELDS = {"perShare": ("주당 배당금", "원"), "total": ("배당금 총액", "KRW"),
                   "yield": ("공시 배당수익률", "RATIO"), "payoutRatio": ("배당성향", "RATIO")}
LABEL_KEYS = ("/period", "/periodType", "/scope", "/unit", "/name", "/formula",
              "/attribution", "/consolidation", "/yearsUsed", "/excludedYears", "/reasonCode", "/field")
RAW_WON = re.compile(r"(?<![\d,.])-?\d[\d,]{8,}원")


def round_won(text: str) -> str:
    """Amounts of 1억 won or more written out to the won, in 조 and 억."""
    def shorten(match):
        amount = int(match[0][:-1].replace(",", ""))
        return won(amount) if abs(amount) >= 10**8 else match[0]
    return RAW_WON.sub(shorten, text)


def measure(value, unit: str) -> str | None:
    """A snapshot number in the form readers see, or None for a unit without one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if unit in ("KRW", "원"):
        return won(value) if unit == "KRW" and abs(value) >= 10**8 else f"{value:,}원"
    suffix = {"MULTIPLE": "배", "RATIO": "%", "POINT": "%포인트", "COUNT": ""}.get(unit)
    if suffix is None:
        return None
    shown = (Decimal(str(value)) * (100 if unit in ("RATIO", "POINT") else 1)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    text = f"{shown:,.2f}".rstrip("0").rstrip(".")
    return ("0" if text == "-0" else text) + suffix


def known_figure(path: str, facts: dict, snapshot: dict) -> tuple[str, str, str, str] | None:
    """Period, label with value, unit and scope of one snapshot value whose meaning is fixed."""
    value = facts.get(path)
    basis = snapshot.get("basis") or {}
    in_won = basis.get("currency", "KRW") == "KRW" and basis.get("amountUnit", "WON") == "WON"
    scope = {"CONSOLIDATED": "연결", "SEPARATE": "별도"}.get(basis.get("consolidation"), "범위 확인 불가")
    if path in MARKET_FIELDS:
        shown, label = measure(value, "원" if path.endswith("/close") else "KRW"), MARKET_FIELDS[path]
        return (snapshot["priceDate"], f"{label} {shown}", "원", scope) if in_won and shown and snapshot.get("priceDate") else None
    row, _, key = path.rpartition("/")
    period, period_type = facts.get(row + "/period"), facts.get(row + "/periodType")
    if not period:
        return None
    if re.fullmatch(r"/sections/(?:coreFinancials/rows|valuation/annualHistory)/\d+", row):
        kind = {"CUMULATIVE": " 누계", "QUARTER": " 단일 분기", "FY": ""}.get(period_type)
        if key not in FINANCIAL_FIELDS or kind is None or not in_won or type(value) is not int:
            return None
        if key in BALANCE_FIELDS and kind:
            kind = " 말"
        # A consolidated company's row may come from separate statements. Older snapshots do not say.
        scope = {"CONSOLIDATED": "연결", "SEPARATE": "별도"}.get(facts.get(row + "/consolidation"), scope)
        return period + kind, f"{FINANCIAL_FIELDS[key]} {measure(value, 'KRW')}", "원", scope
    if re.fullmatch(r"/sections/shareholderReturns/dividends/\d+", row):
        kind = {"CUMULATIVE": " 누계", "FY": ""}.get(period_type)
        if key not in DIVIDEND_FIELDS or kind is None:
            return None
        label, unit = DIVIDEND_FIELDS[key]
        shown = measure(value, unit)
        if not shown or (unit in ("KRW", "원") and not in_won):
            return None
        period = f"FY{period}" if re.fullmatch(r"\d{4}", period) else period
        return period + kind, f"{label} {shown}", {"원": "원/주", "KRW": "원"}.get(unit, "%"), ""
    if match := re.fullmatch(r"/sections/valuation/(screening|annual)Metrics/\d+", row):
        name, unit = facts.get(row + "/name"), facts.get(row + "/unit")
        label = (SCREENING_LABELS if match[1] == "screening" else ANNUAL_LABELS).get(name)
        years = facts.get(row + "/yearsUsed")
        if label and type(years) is int:  # Years without a comparable value are left out of the five.
            label = label.replace("5개 연도", f"{years}개 연도" if years else "여러 연도")
        row_scope = facts.get(row + "/scope") or ""
        if label and key == "reason" and isinstance(value, str):
            return period, f"{label} 산출 불가: {round_won(value)}", "산출 불가", row_scope
        shown = measure(value, "POINT" if name in POINT_METRICS and unit == "RATIO" else unit) if key == "value" else None
        if label and shown:
            return period, f"{label} {shown}", {"KRW": "원", "MULTIPLE": "배", "RATIO": "%", "COUNT": "개"}[unit], row_scope
    return None


def known_excerpt(paths: list[str], facts: dict, snapshot: dict) -> tuple[str, str] | None:
    """The excerpt and period of evidence that rests only on figures of fixed meaning, written from the source.

    Paths of the same rows' periods and names may come along. Never guess a missing row or scale.
    """
    figures = [known_figure(path, facts, snapshot) for path in dict.fromkeys(paths) if not path.endswith(LABEL_KEYS)]
    if not figures or None in figures:
        return None
    figures = list(dict.fromkeys(figures))  # The latest years are in coreFinancials and in annualHistory.
    if len({scope.startswith("별도") for *_, scope in figures if scope}) > 1:  # Say which of the figures it is.
        figures = [(period, f"{text}(별도)" if scope.startswith("별도") else text, unit, scope)
                   for period, text, unit, scope in figures]
    periods, texts, units, scopes = zip(*figures)
    return (" · ".join(f"{period} {text}" for period, text in zip(periods, texts)),
            " · ".join(", ".join(dict.fromkeys(filter(None, part))) for part in (periods, units, scopes) if any(part)))


FIGURE = re.compile(r"(?P<sign>(?<![\w.)])[-−+])?(?P<number>(?:\d[\d,]*(?:\.\d+)?\s*[조억만]\s*)+(?:\d[\d,]*(?=\s*[원주]))?|\d[\d,]*(?:\.\d+)?)\s*(?P<percent>%)?")
PERIOD_WORDS = re.compile(r"FY\d{4}|\d{4}Q\d|\d{4}[-./]\d{1,2}(?:[-./]\d{1,2})?|\d{4}년|\d{1,2}월|\d{1,2}일|\d분기|\d+개\s*(?:사업)?연도")
DECREASE = re.compile(r"적자|손실|감소|하락|축소|유출|낮|줄")
SCALES = {"조": 10**12, "억": 10**8, "만": 10**4, "": 1}


def written_size(number: str) -> tuple[Decimal, Decimal]:
    """A written number and the size of its last digit: 1조 2,345억 is 1234500000000 and 100000000."""
    shown, step = Decimal(0), Decimal(1)
    for digits, scale in re.findall(r"(\d[\d,]*(?:\.\d+)?)\s*([조억만]?)", number):
        value = Decimal(digits.replace(",", ""))
        shown += value * SCALES[scale]
        step = Decimal(1).scaleb(value.as_tuple().exponent) * SCALES[scale]
    return shown, step


def unsupported_figures(item: dict, facts: dict) -> list[str]:
    """Numbers in the model's own wording that none of the evidence's source values gives."""
    values = [facts.get(path) for path in item["paths"]]
    amounts = [Decimal(str(value)) for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]
    written = {number.replace(",", "") for value in values if isinstance(value, str)
               for number in re.findall(r"\d[\d,]*(?:\.\d+)?", value)}
    text, found = PERIOD_WORDS.sub(" ", item["excerpt"]), []
    for match in FIGURE.finditer(text):
        shown, step = written_size(match["number"])
        if match["number"].replace(",", "").strip() in written:
            continue
        factor = 100 if match["percent"] else 1
        near = [amount for amount in amounts if -step / 2 <= abs(amount) * factor - shown < step]  # Rounded or cut off.
        signs = [amount for amount in near if (amount >= 0 and match["sign"] not in ("-", "−"))
                 or (amount < 0 and (match["sign"] in ("-", "−") or DECREASE.search(text)))]
        if not signs:
            found.append(match[0].strip())
    return found


AMOUNT = re.compile(r"(?:\d[\d,]*(?:\.\d+)?\s*조\s*)?\d[\d,]*(?:\.\d+)?\s*억\s*원")
CALCULATED = re.compile(r"더하|더한|합하|합한|합계|빼|뺀|차감|차액|차이|÷|나누|나눈|가정")


def source_amounts(paths: list[str], facts: dict) -> list[Decimal]:
    """Every amount in won the source values may stand for. A table does not say which of its numbers are in which unit."""
    found = []
    for value in (facts.get(path) for path in paths):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            found.append(abs(Decimal(str(value))))
        elif isinstance(value, str):
            found += [written_size(match[0])[0] for match in AMOUNT.finditer(value)]
            found += [Decimal(number.replace(",", "")) * unit for number in re.findall(r"\d[\d,]*(?:\.\d+)?", value)
                      for unit in (1, 10**3, 10**6, 10**8)]
    return found


def citation_suggestions(document: dict, facts: dict, inputs: dict[str, list[str]]) -> list[str]:
    """Amounts whose citation does not hold them although the snapshot does, so the citation is the likely mistake.

    An amount found nowhere may be calculated, and a sentence that calculates may meet another value by chance.
    """
    paths = {**inputs, **{item["id"]: item["paths"] for item in document["evidence"]}}
    amounts = {item: source_amounts(listed, facts) for item, listed in paths.items()}
    figures = {path: abs(Decimal(value)) for path, value in facts.items() if type(value) is int
               and (path in MARKET_FIELDS or path.rpartition("/")[2] in (*FINANCIAL_FIELDS, "value", "total"))}
    found = {}
    for field, text in small_texts(document).items():
        for claim, tags in re.findall(r"((?:(?!\[E\d+\])[^\n])+)((?:\[E\d+\]\s*)+)", text or ""):
            cited = citations(tags)
            if CALCULATED.search(claim) or any(item not in amounts for item in cited):
                continue
            for match in AMOUNT.finditer(claim):
                shown, step = written_size(match[0])

                def holds(values):
                    return any(-step / 2 <= value - shown < step for value in values)  # Rounded or cut off.

                if step > 10**8 or holds(value for item in cited for value in amounts[item]):
                    continue
                others = [item for item, values in amounts.items() if holds(values)]
                sources = [path for path, value in figures.items() if holds([value])]
                hint = (f"같은 값이 있는 근거는 {' '.join(f'[{item}]' for item in others[:3])}이다." if others else
                        f"원본의 {', '.join(sources[:3])}에 같은 값이 있다." if sources else None)
                if hint:
                    found.setdefault((field, hint), {})[match[0]] = None
    return [f"{field}의 {', '.join(shown)}이 바로 뒤에 인용한 근거에 없다. {hint} 뜻과 기간이 맞는 근거로 고치거나 새로 만든다."
            for (field, hint), shown in found.items()]


def applicable_conditions(conditions: list[dict], company_id: str) -> list[dict]:
    return [condition for condition in conditions if condition.get("target") in ("ALL", company_id)]


def valid_conditions(conditions) -> bool:
    """Every condition has its four fields and a unique ID. One without a target would apply to nobody unnoticed."""
    return (isinstance(conditions, list)
            and all(isinstance(condition, dict) and all(isinstance(condition.get(key), str) and condition[key].strip()
                                                        for key in CONDITION_FIELDS) for condition in conditions)
            and len({condition["conditionId"] for condition in conditions}) == len(conditions))


def condition_conflict(conditions: list[dict], checks: list[dict], metrics: list[dict]) -> bool:
    """Only compare unambiguous single-metric thresholds. Free-form criteria stay with the reviewers."""
    by_id = {c["conditionId"]: c["criterion"].strip() for c in conditions}
    for check in checks:
        if check.get("result") not in ("MET", "VIOLATED"):
            continue
        match = re.fullmatch(
            r"(PER|PBR|ROE|FCF_YIELD)\s*(?:(<=|>=|<|>)\s*)?([+-]?\d+(?:\.\d+)?)\s*(배|%)?\s*(이하|이상|미만|초과)?",
            by_id.get(check.get("conditionId"), ""))
        if not match:
            continue
        name, symbol, number, unit, word = match.groups()
        if bool(symbol) == bool(word) or (unit or "배") != METRIC_UNITS[name][1]:
            continue
        metric = next((m for m in metrics if m.get("name") == name), None)
        if not metric or metric.get("value") is None or not set(metric.get("evidenceIds") or []).intersection(
                check.get("evidenceIds") or []):
            return True
        op = symbol or {"이하": "<=", "이상": ">=", "미만": "<", "초과": ">"}[word]
        value, limit = Decimal(str(metric["value"])), Decimal(number)
        met = {"<": value < limit, ">": value > limit, "<=": value <= limit, ">=": value >= limit}[op]
        if met != (check["result"] == "MET"):
            return True
    return False


def small_texts(document: dict) -> dict[str, str | None]:
    return {**{f"valuation.{k}": v for k, v in document["valuation"].items() if k != "priceAttractiveness"},
            **{f"thesis.{k}": v for k, v in document["thesis"].items()},
            **{f"comparability.{k}": document["comparability"][k] for k in ("reason", "keyUncertainty")}}


def drop_unused_evidence(document: dict):
    used = {item for text in small_texts(document).values() for item in citations(text)}
    used |= {item for check in document["comparability"]["conditionChecks"] for item in check["evidenceIds"]}
    document["evidence"] = [item for item in document["evidence"] if item["id"] in used]


def small_problems(document: dict, facts: dict, metrics: list[dict], conditions: list[dict],
                   recent: dict[str, dict]) -> list[str]:
    """Reasons the evaluation service or the contract would not accept the document."""
    problems = []
    texts = small_texts(document)
    ids = [item["id"] for item in document["evidence"]]
    metric_ids = {item for metric in metrics for item in metric["evidenceIds"]}
    known = metric_ids | set(ids)
    for field, text in texts.items():
        if text is None:
            continue
        if not has_body(text) or company_citations(text):
            problems.append(f"{field}에 설명 문장과 기업 ID 없는 인용 형식이 필요하다.")
        problems.extend(reader_problems(field, text))
        problems.extend(metric_problems(field, text, metrics, recent=recent))
        unknown = sorted(set(citations(text)) - known)
        if unknown:
            problems.append(f"{field}가 evidence에 없는 근거 {', '.join(unknown)}을 인용했다.")
    for item in document["evidence"]:
        if not re.fullmatch(r"E\d+", item["id"]) or item["id"] in METRIC_EVIDENCE.values() or ids.count(item["id"]) > 1:
            problems.append(f"근거 ID {item['id']}가 중복되거나 형식이 다르거나 확정 지표용 ID다. E11부터 새 ID를 쓴다.")
        missing = [path for path in item["paths"] if path not in facts]
        if missing or not item["paths"]:
            problems.append(f"근거 {item['id']}의 paths가 원본 자료에 없다: {', '.join(missing) or '빈 목록'}")
        if not item["excerpt"].strip() or not item["periodUnit"].strip():
            problems.append(f"근거 {item['id']}의 excerpt 또는 periodUnit이 비어 있다.")
        paths = item["paths"]
        if (any(p.endswith(DOCUMENT_FIELDS) and isinstance(facts.get(p), str) for p in paths)
                and any(isinstance(facts.get(p), (int, float)) for p in paths)):
            problems.append(f"근거 {item['id']}의 문장 발췌와 숫자 경로를 별도 근거로 분리한다.")

    comparability = document["comparability"]
    status = comparability["status"]
    price_ids = {METRIC_EVIDENCE[name] for name in ("PER", "PBR", "FCF_YIELD")} & metric_ids
    price_ids.update(item["id"] for item in document["evidence"]
                     if any(path in MARKET_FIELDS and type(facts.get(path)) is int and facts[path] > 0
                            for path in item["paths"]))
    if document["valuation"]["priceAttractiveness"] != "UNASSESSABLE" and not (
            price_ids & set(citations(document["valuation"]["priceRationale"]))):
        problems.append("priceRationale에 기준 시점 종가·시가총액 또는 확정 PER·PBR·FCF_YIELD 근거가 필요하다. "
                        "가격 근거를 확보할 수 없으면 UNASSESSABLE로 고친다.")
    if status == "COMPARABLE":
        if document["valuation"]["priceAttractiveness"] == "UNASSESSABLE":
            problems.append("가격 매력이 UNASSESSABLE이면 COMPARABLE일 수 없다.")
        problems += [f"COMPARABLE인데 {field}에 근거 인용이 없다." for field in
                     ("valuation.priceRationale", "thesis.businessAndEarnings", "thesis.counterEvidence")
                     if not citations(texts[field])]
    checks = comparability["conditionChecks"]
    if condition_conflict(conditions, checks, metrics):
        problems.append("필수조건 판정이 확정 지표 값 또는 근거 ID와 다르다. 기준과 단위를 확인한다.")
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
    """Omissions may skip source text, never reverse it or reuse the same span twice."""
    found = []
    for item in document["evidence"]:
        values = [facts.get(path) for path in item["paths"]]
        if values and all(isinstance(value, str) for value in values):
            remaining = same_text(" ".join(values))
            parts = [same_text(p) for p in re.split(r"…|\.\.\.", item["excerpt"]) if p.strip()]
            if not parts:
                found.append(item)
            for part in parts:
                _, matched, remaining = remaining.partition(part)
                if not matched:
                    found.append(item)
                    break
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


def small_suggestions(document: dict, metrics: list[dict], metric_paths: dict[str, str],
                      recent: dict[str, dict], facts: dict, inputs: dict[str, list[str]]) -> list[str]:
    """Worth a repair call, but not a reason to fail the company."""
    # The evaluation service recomputes a common metric only where its own evidence ID is cited.
    restated = [f"근거 {item['id']}이 확정 지표 {name}를 다시 적었다. 그 값과 경로를 빼고 본문에서 [{METRIC_EVIDENCE[name]}]로 인용한다."
                for item in document["evidence"] for name, path in metric_paths.items() if path in item["paths"]]
    texts = small_texts(document)
    return (restated + citation_suggestions(document, facts, inputs) + wording_suggestions(texts)
            + metric_suggestions(texts, metrics, recent=recent) + recent_suggestions(texts, recent))


def evaluate_small(payload: dict, conversation: Conversation) -> dict:
    meta, snapshot, company_id = payload["meta"], payload["snapshot"], payload["companyId"]
    cutoff = parse_time(meta.get("asOf"))
    if (cutoff is None or parse_time(snapshot.get("asOf")) != cutoff or snapshot.get("companyId") != company_id
            or snapshot.get("snapshotId") != payload["snapshotId"]):
        raise JobFailure("INPUT_INVALID", "스냅샷의 기업·스냅샷 ID 또는 마감이 요청과 다릅니다")
    if not valid_conditions(payload.get("conditions") or []):
        raise JobFailure("INPUT_INVALID", "승인 조건의 필드가 빠졌거나 ID가 중복됐습니다")
    try:
        # Everything read from the snapshot's structure, before a call is paid for.
        sources = {source["sourceId"]: source for source in reversed(snapshot["sources"])}
        if not isinstance(snapshot["sections"], dict) or not isinstance(snapshot["fieldSources"], dict):
            raise TypeError("sections and fieldSources must be objects")
        facts, origins = citable_facts(snapshot, meta["asOf"])
        facts, missing = split_valueless_rows(facts)
        metrics, metric_paths = common_metrics(snapshot, facts)
        recent = recent_metrics(snapshot, facts)
        reports = excerpt_reports(facts, origins, sources)
        scope_note = cash_flow_scope_note(snapshot, facts)
        inputs = {METRIC_EVIDENCE[m["name"]]: (metric_inputs(m, snapshot, facts, facts[path]) or ("", []))[1]
                  for m in metrics if (path := metric_paths.get(m["name"]))}
        context = reference_context(snapshot, facts, cutoff, payload.get("screeningContext"))
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise JobFailure("INPUT_INVALID", f"스냅샷의 구조가 계약과 다릅니다: {type(exc).__name__}") from None
    conditions = applicable_conditions(payload.get("conditions") or [], company_id)
    given = "\n\n".join((
        to_json({"companyId": company_id, "asOf": meta["asOf"], "priceDate": snapshot.get("priceDate"),
                 "basis": snapshot.get("basis")}),
        "## 필수조건\n\n" + to_json(conditions),
        "## 확정 지표\n\n" + "\n".join(to_json(metric) for metric in metrics) + scope_note,
        "## 원본값 자동 발췌 가능 항목\n\n" + ", ".join([*FINANCIAL_FIELDS, "marketCap", "close", "screeningMetrics의 value·reason",
                                                     *(f"dividends의 {key}" for key in DIVIDEND_FIELDS),
                                                     *["annualHistory(연도별 실적)의 재무 금액"] * any(
                                                         path.startswith("/sections/valuation/annualHistory/") for path in facts)]),
        "## 값이 제공되지 않은 항목\n\n" + ("\n".join(missing) or "없음"),
        "## 문장 자료의 출처\n\n" + ("\n".join(f"{path}: {report}" for path, report in reports.items()) or "없음"),
        f"## 참고 맥락(근거로 인용 불가)\n\n{REFERENCE_GUIDE}\n\n{context or '없음'}",
        "## 원본 자료\n\n" + "\n".join(f"{path} = {to_json(value)}" for path, value in facts.items()),
    ))

    written = set()  # Evidence of the last checked answer whose excerpt came from the source, not from the model.

    def misquoted(document):
        return [item for item in false_quotes(document, facts) if item["id"] not in written]

    def check(output) -> tuple[dict | None, list[str], list[str]]:
        written.clear()
        if output is None:
            return None, [SHAPE_PROBLEM], []
        document = rewrite(output.model_dump())
        drop_unused_evidence(document)
        problems = []
        for item in document["evidence"]:
            rendered = known_excerpt(item["paths"], facts, snapshot)
            if rendered:
                item["excerpt"], item["periodUnit"] = rendered
                written.add(item["id"])
                continue
            named = list(dict.fromkeys(reports[path] for path in item["paths"] if path in reports))
            if named and item["periodUnit"].strip():
                item["periodUnit"] = with_report(item["periodUnit"], ", ".join(named))
            item["excerpt"] = re.sub(r"^\s*원본값\s*[:：]\s*", "", item["excerpt"])
            if item["excerpt"].strip() == "원본값":
                problems.append(f"근거 {item['id']}은 자동 발췌할 수 없다. 원본을 직접 인용한다.")
            elif item["paths"] and all(path.endswith(LABEL_KEYS) for path in item["paths"]):
                problems.append(f"근거 {item['id']}의 paths에 기간이나 이름만 있고 값의 경로가 없다.")
            elif any(not isinstance(facts.get(path), str) for path in item["paths"]):
                if wrong := unsupported_figures(item, facts):
                    problems.append(f"근거 {item['id']}의 숫자 {', '.join(wrong)}가 paths의 원본 값과 다르다. 발췌와 그에 의존한 주장을 함께 고친다.")
                item["excerpt"] = round_won(item["excerpt"])
        problems.extend(small_problems(document, facts, metrics, conditions, recent))
        for item in misquoted(document):
            problems.append(f"근거 {item['id']}가 원문과 다르다. 발췌와 그에 의존한 주장·판정을 함께 고친다."
                            + (" 표의 행이나 칸을 건너뛴 자리에 …를 넣는다." if "|" in item["excerpt"] else ""))
        return document, problems, small_suggestions(document, metrics, metric_paths, recent, facts, inputs)

    def review(answer, document, problems):
        # Passage candidates are for review only. Never expose them in a failure message or patch a final claim.
        if document is not None:
            answer = to_json(document)
            problems = problems + [f"{item['id']} 원문 후보: {to_json(closest_passage(item, facts))}"
                                   for item in misquoted(document)]
        return conversation.ask(f"# 검증 입력\n\n{given}\n\n# 검증 대상 초안\n\n{answer}{failure_notes(problems)}")

    answer, output = conversation.ask(f"# 기업 평가 입력\n\n{given}")
    document, problems, suggestions = check(output)
    answer, output = review(answer, document, problems + suggestions)
    document, problems, suggestions = check(output)
    if problems or suggestions:
        reviewed, reviewed_problems = document, problems
        _, output = review(answer, document, problems + suggestions)
        document, problems, _ = check(output)
        if problems and not reviewed_problems:
            document, problems = reviewed, []  # Only the wording needed repair and the repair broke the document.
    if problems:
        raise JobFailure("OUTPUT_INVALID" if document is None else "VERIFICATION_FAILED", " ".join(problems)[:500])

    cited = []
    for m in metrics:
        if path := metric_paths.get(m["name"]):
            formula, amounts = metric_inputs(m, snapshot, facts, facts[path]) or (m["method"], [])
            scope = f" ({m['scope']})" if m["scope"] else ""
            cited.append({"id": METRIC_EVIDENCE[m["name"]], "paths": [path, *amounts], "periodUnit": f"{m['period']} · {m['unit']}",
                          "excerpt": f"{m['name']} {m['value']}{m['unit']} = {formula}{scope}"})
    evidence = []
    for item in cited + document["evidence"]:
        references = [{"sourceId": source_id, "path": path}
                      for path in dict.fromkeys(item["paths"]) for source_id in origins[path]]
        used = [sources[source_id] for source_id in dict.fromkeys(ref["sourceId"] for ref in references)]
        evidence.append({
            "id": item["id"],
            "source": ", ".join(f"{s['sourceId']} {report_name(s)}" if report_name(s) else
                                " ".join(str(s[k]) for k in ("sourceId", "kind", "reportType") if s.get(k)) for s in used),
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
    applicable = applicable_conditions(conditions, company_id)
    expected_ids = {condition["conditionId"] for condition in applicable}
    comparability = evaluation.get("comparability") or {}
    checks = comparability.get("conditionChecks") or []
    if len(checks) != len(expected_ids) or {check.get("conditionId") for check in checks} != expected_ids:
        return False
    if condition_conflict(applicable, checks, evaluation["metrics"]):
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
    if comparability.get("status") == "COMPARABLE":
        for section, schema in (("valuation", Valuation), ("thesis", Thesis)):
            for field in schema.model_fields:
                if field == "conditionalOutlook":
                    continue
                value = document[section].get(field)
                if not isinstance(value, str) or not has_body(value):
                    return f"비교 가능한 문서의 {section}.{field} 설명이 빠짐"
    for item in document["evidence"]:
        if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key].strip()
                                             for key in ("id", "periodUnit", "excerpt")):
            return "근거 ID·기간과 단위·발췌 중 빠진 항목이 있음"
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


def large_suggestions(document: dict, evidence: dict[str, set[str]], metrics: dict[str, list[dict]]) -> list[str]:
    """Keep invalid internal citations out of the result even when the repair fails."""
    suggestions = wording_suggestions({"summaryReason": document["summaryReason"]})
    for candidate in document["candidates"]:
        company_id = candidate["companyId"]
        texts = {f"{company_id}.{field}": text for field, text in candidate.items() if field != "companyId"}
        suggestions.extend(wording_suggestions(texts))
        suggestions.extend(metric_suggestions(texts, metrics.get(company_id, []), company_id + "/"))
    for row in document["verdicts"]:
        company_id = row["companyId"]
        suggestions.extend(metric_suggestions({f"{company_id}.reason": row["reason"]}, metrics.get(company_id, []), company_id + "/"))
    selected = {row["companyId"] for row in document["verdicts"] if row["verdict"] == "CANDIDATE"}
    rejected = {row["companyId"] for row in document["verdicts"] if row["verdict"] == "NOT_APPLICABLE"}
    if not selected or not rejected:
        document["boundary"] = "없음"
        return suggestions
    boundary = document["boundary"]
    refs = company_citations(boundary)
    companies = {company for company, _ in refs}
    if (not has_body(boundary) or not companies & selected or not companies & rejected
            or not companies <= selected | rejected or citations(boundary)
            or any(item not in evidence.get(company, ()) for company, item in refs)):
        suggestions.append("boundary에 선정·미선정 기업 양쪽의 유효한 인용과 판단을 가른 차이가 필요하다.")
        document["boundary"] = UNCONFIRMED_BOUNDARY
    return suggestions


def large_problems(document: dict, evidence: dict[str, set[str]], metrics: dict[str, list[dict]]) -> list[str]:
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
        if field == "shareSummary":
            if TAG.search(text):
                problems.append(f"{company_id}의 shareSummary에는 인용을 넣지 않는다.")
        elif citations(text) or {company for company, _ in cited} != {company_id}:
            problems.append(f"{company_id}의 {field}에는 해당 기업의 근거만 하나 이상 인용한다.")
        if not has_body(text):
            problems.append(f"{company_id}의 {field}에 인용 외의 설명이 필요하다.")
        if field != "reason":
            problems.extend(reader_problems(f"{company_id}의 {field}", text))
        problems.extend(metric_problems(f"{company_id}.{field}", text, metrics.get(company_id, []), company_id + "/"))
    summary = document["summaryReason"]
    if not selected and re.search(r"골랐|선정했|선정하였|뽑았", summary):
        problems.append("후보가 없으므로 선정했다는 표현을 뺀다.")
    if selected and re.search(r"후보(?:가|는)?\s*(?:없|0곳)", summary):
        problems.append("선정한 후보가 있으므로 후보가 없다는 표현을 뺀다.")
    if not has_body(summary) or TAG.search(summary):
        problems.append("summaryReason은 인용 없는 설명 문장이어야 한다.")
    problems.extend(reader_problems("summaryReason", summary))
    return problems


def evaluate_large(payload: dict, conversation: Conversation) -> dict:
    if not valid_batch(payload):
        return selection_result(payload, [], [], [], "입력 목록의 기업 ID나 승인 조건이 빠졌거나 중복됐다.", "없음",
                                conversation.run(LARGE_PROMPT_VERSION))
    comparable, not_compared = split_entries(review_mismatched(payload))
    if not comparable:
        return selection_result(payload, [], [], not_compared, "비교할 수 있는 기업이 없다.", "없음",
                                conversation.run(LARGE_PROMPT_VERSION))
    evidence, documents, metrics = {}, [], {}
    for entry in comparable:
        evaluation = entry["evaluation"]
        metrics[entry["companyId"]] = evaluation["metrics"]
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
            return None, [SHAPE_PROBLEM], []
        document = rewrite(output.model_dump())
        return document, large_problems(document, evidence, metrics), large_suggestions(document, evidence, metrics)

    answer, output = conversation.ask(given)
    document, problems, suggestions = check(output)
    if problems or suggestions:
        if not problems:
            suggestions.append("기존 기업별 판정과 후보는 그대로 두고 지적한 부분만 고친다.")
        _, output = conversation.ask(f"{given}\n\n# 이전 답\n\n{answer}{failure_notes(problems + suggestions)}")
        repaired, errors, _ = check(output)
        if problems:
            document, problems = repaired, errors
        elif not errors:
            # A wording or boundary repair must never reverse a valid investment decision.
            original = {row["companyId"]: row["verdict"] for row in document["verdicts"]}
            if original == {row["companyId"]: row["verdict"] for row in repaired["verdicts"]}:
                document = repaired
    if problems:
        raise JobFailure("OUTPUT_INVALID" if document is None else "VERIFICATION_FAILED", " ".join(problems)[:500])

    if document["boundary"] == UNCONFIRMED_BOUNDARY:
        # The job still completes, so log it apart to count such selections.
        LOGGER.warning("large %s boundary=UNCONFIRMED", payload["selectionId"])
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
