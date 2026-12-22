# buffett-test-processor

Python AI 워커. 평가 서비스가 REST로 호출하며 API는 아키텍처 저장소의 `docs/architecture/EvaluationEngine_API.md`를 따른다. Small·Large는 `PROCESSOR_ENGINE`에 따라 가짜 모델(기본값 `fake`) 또는 SSAFY GMS의 실제 모델(`gms`)을 실행한다. Processor는 접수 및 조회·복구용 상태와 결과를 보관한다. 공식 평가·선정·게시 이력은 Backend가 관리한다.

## PostgreSQL 및 실행

마이그레이션 권한으로 대상 PostgreSQL 19 데이터베이스에 한 번 적용한다. 다음 명령은 `PGHOST`·`PGDATABASE` 등 대상과 인증이 설정된 환경에서 실행한다.

```bash
psql -X -v ON_ERROR_STOP=1 --single-transaction -f migrations/V001__processor_jobs.sql
```

접속 전용 로그인 역할(예: `processor_app`)을 만들고 팀의 비밀 주입 방식으로 인증을 설정한다. 스키마와 테이블의 소유자는 마이그레이션 역할로 유지한다. 공유 DB `buffett`에서 런타임 역할에 부여할 권한은 아래와 같다.

```sql
GRANT CONNECT ON DATABASE buffett TO processor_app;
GRANT USAGE ON SCHEMA processor TO processor_app;
GRANT SELECT, INSERT, UPDATE ON processor.jobs TO processor_app;
```

런타임 역할의 PostgreSQL 접속 문자열을 `PROCESSOR_DATABASE_URL`로 주입한 뒤 기존 venv에서 실행한다.

```bash
python -m pip install -r requirements.txt
python -m uvicorn main:app --port 8000
```

접수 트랜잭션이 커밋되면 HTTP 202와 `jobId`를 반환한다. 호출 전 중단 작업은 기존 ID로 다시 실행하고 호출 시작 여부가 불명확하거나 결과를 잃은 작업은 `FAILED / LLM_RESULT_LOST`로 기록한다.

### 동시 실행

실행 관리자는 DB 전체에서 하나만 동작하지만, 그 안에서 모델 호출은 최대 5개까지 동시에 실행한다. 주간 Small 30건이 한 건씩 차례로 처리되지 않게 하기 위해서다. `PROCESSOR_CONCURRENCY`(기본 5, 1~5)로 줄일 수 있으며, 실제 모델의 호출 한도에 맞춘다. 작업 꺼내기·호출 시작 표시·결과 저장은 관리자 잠금을 쥔 세션 하나에서 차례로 실행하고, 모델 호출만 병렬로 돈다. 따라서 그 세션을 잃으면 진행 중이던 호출들의 늦은 결과는 하나도 기록되지 않고, 다음 관리자가 호출을 시작한 작업을 모두 `FAILED / LLM_RESULT_LOST`로 기록한다.

### 실제 모델 평가

`PROCESSOR_ENGINE=gms`이면 Small은 `gpt-6-luna`, Large는 `gpt-6-sol`을 GMS Responses API로 부른다. 키는 `GMS_KEY`로만 받는다. 값이 `fake`·`gms`가 아니면 서버가 뜨지 않는다. `GMS_KEY`에는 키를 쉼표로 여러 개 넣을 수 있다(`GMS_KEY=키1,키2`). GMS가 HTTP 오류로 거절하면(크레딧 부족 등) 같은 요청을 다음 키로 한 번 더 보내고, 이후 호출은 그 키로 계속한다(재시작하면 첫 키부터). 거절된 요청은 처리되지 않아 과금되지 않는다. 처리됐을 수 있는 502·504와 연결 끊김·시간 초과는 키를 바꾸지 않는다. 키는 로그에 남기지 않고 몇 번째 키인지만 남긴다. 라벨링과 가짜 엔진 문구도 같은 규칙이다. 프롬프트는 `prompts/`에 있고 `run.promptVersion`에 내용 해시가 붙는다.

- Small은 초안, 원본 대조, 필요할 때 수정 1회로 기업당 2~3회 호출한다. Large는 1회이고 검증에 걸리면 1회 더 부른다.
- ID, 공통 지표 값, 출처 연결, 집계, 게시 플래그는 코드가 채운다. 근거 발췌 중 재무 금액(5년 연간 실적 `valuation.annualHistory` 포함), 종가·시가총액, 선별 지표, 배당도 코드가 원본 값으로 쓴다. 연결과 별도 값을 한 근거에 함께 쓰면 별도 값에 `(별도)`를 붙인다. 나머지 숫자 근거는 원본 값과 다르면 거절한다. 마감까지 가용했음을 확인할 수 없는 자료와 기업 뉴스는 모델 입력에서 뺀다.
- HTTP 429와 연결 전 실패만 최대 3회까지 다시 보낸다. 응답을 받지 못했거나(시간 초과·연결 끊김·HTTP 502·504) 응답을 읽을 수 없는 호출은 이미 처리됐을 수 있어 다시 보내지 않고 `LLM_RESULT_LOST`로 끝낸다. 스냅샷의 구조나 ID·마감, 승인 조건이 잘못된 Small 요청은 모델을 부르기 전에 `INPUT_INVALID`로 끝낸다. 그 밖의 거절은 `LLM_UNAVAILABLE`, 형식 오류는 `OUTPUT_INVALID`, 근거·상태 검증 실패는 `VERIFICATION_FAILED`다.
- 작업마다 결과 코드, 호출 수, 토큰, 시간을 로그에 남기고, 429와 연결 실패로 기다린 것도 남긴다. 실패한 작업의 사용량은 이 로그에만 있다. 응답을 잃은 호출의 토큰은 알 수 없어 합계에서 빠진다. 입력과 출력 본문, 키는 남기지 않는다.
- 출처가 연결되지 않은 정보 중 별도 재무로 대체된 기간, 잠정 업종명, 업종 동향 조회 기간, 요청의 `screeningContext.companyType`(기업 유형)은 `참고 맥락(근거로 인용 불가)`으로만 모델에 알려 준다. 연결 스냅샷이면 확정 지표 아래에 `FCF_YIELD`의 범위와 자본 기준 비지배지분 비율(참고값)을 적는다.
- 본문이 TTM·최근 4분기로 적은 PER·ROE와 최근 분기 말로 적은 PBR은 연간 확정 지표가 아니라 스냅샷 `screeningMetrics`의 값과 비교한다. 다르면 수정 요청으로만 돌려보내고 기업을 실패시키지는 않는다.
- 본문의 조·억 원 금액이 바로 뒤에 인용한 근거에 없고 같은 값이 다른 근거나 스냅샷에 있으면, 인용이 틀린 것으로 보고 수정 요청으로만 돌려보낸다. 스냅샷 어디에도 없는 금액과 계산을 설명하는 문장은 계산값일 수 있어 묻지 않으므로, 잘못 옮겨 적은 금액은 이 검사로 찾지 못한다.
- 보고서 요약은 만들지 않고 스냅샷의 원문 발췌를 그대로 쓴다(결정 기록 46절). 발췌마다 실린 정기보고서를 모델에 알려 주고, 근거의 `periodUnit`과 `source`에 보고서 이름과 기준일을 코드가 적는다(예: `3분기보고서(2026-09-30 기준)`).

### 종목 라벨링

`POST /v1/company-labels`는 SSAFY GMS(Responses API, `gpt-6-luna`)를 동기로 부른다(CompanyLabeler API 초안, 결정 기록 37절). 키는 `GMS_KEY` 환경 변수로만 받고 로그에 남기지 않는다. 키가 없어도 서버는 뜨고 이 호출만 실패한다. 대기 시간 제한은 90초로, 데이터 서비스의 120초보다 짧다. 실패는 `{"error": {"code", "message"}}`로 준다: 키 없음·연결 실패·시간 초과는 `503 LLM_UNAVAILABLE`, 형식이 다른 LLM 출력은 `502 OUTPUT_INVALID`, 잘못된 요청은 `422 INPUT_INVALID`.

이 호출은 작업 큐 밖이라 `PROCESSOR_CONCURRENCY`가 적용되지 않는다. 350곳 일괄 실행은 주간 평가(일요일 09:00) 시간대를 피한다.

## Backend 공유 환경 인계

1. PostgreSQL 준비를 확인한 뒤 위 V001과 전용 역할 권한을 적용한다. 마이그레이션과 권한 부여를 마친 후 Processor를 기동한다. PostgreSQL의 `service_healthy`는 DB 접속 준비만 확인한다.
2. Backend Compose의 `processor` 서비스에 `PROCESSOR_DATABASE_URL`을 비밀 설정으로 전달한다. 접속 대상은 `postgres:5432/buffett`, 계정은 Processor 전용 역할이다. 평가 서비스의 `PROCESSOR_URL`은 내부 주소 `http://processor:8000`을 사용한다. 연결 문자열은 커밋과 공유 로그에서 제외한다.
3. Backend 담당자가 공유 테스트 환경에서 `docker compose up -d --build processor`로 기동한다. `GET /health`의 200은 HTTP 생존 확인이다. 가짜 Small·Large 요청을 각각 제출해 202와 `jobId`를 받고 `GET /v1/jobs/{jobId}`가 최종 결과를 반환하는지 확인한다. 같은 종류의 요청 ID로 같은 작업이 조회되는지, Processor 재시작 후 저장된 결과가 유지되는지도 확인한다. 계약용 JSON은 승인된 아키텍처 저장소의 `docs/architecture/examples/`를 참조한다.
4. M1 공동 검증에서 Backend가 게시 조건을 독립적으로 재계산한다. 유효한 STRICT·FULL 후보 1~3개는 같은 `selectionId`의 리포트 링크가 붙는 게시, 정상 0개는 링크 없는 공지, PARTIAL은 게시 요청 차단을 증빙한다. 이 검증에는 Backend의 배치·게시·리포트 경로와 팀에서 승인한 테스트 채널이 필요하다.

### 실행 관리자 연결 유실

대기 관리자가 있으면 기존 DB 잠금 해제 후 작업을 인계할 수 있다. 단일 관리자의 DB 세션이 유실되면 관리자 스레드는 종료되지만 HTTP 프로세스는 계속 응답할 수 있다. 로컬에서 `/health` 200과 신규 요청 202를 재현했으며, 새 작업은 `QUEUED`에 머물렀다. 이 경우 `Processor runner stopped on a database error` 로그를 확인하고, DB 연결이 정상화되면 Backend 담당자가 `docker compose restart processor`로 복구한다. 기존 ID로 다시 조회해 대기 작업의 진행, 중단 작업의 상태, 완료 결과 보존을 확인한다.

공유 Compose의 현재 Processor에는 재시작 정책이 없다. Docker 헬스체크는 상태를 표시하며 재시작 정책은 컨테이너 종료에 반응한다. 자동 복구가 필요하면 관리자 치명 오류를 애플리케이션의 실패 종료로 연결하고 Backend가 `restart: on-failure`를 적용한 뒤, 단일 관리자의 세션 유실에서 실제 재기동과 상태 복구를 함께 검증한다. 이 변경과 공유 환경 검증은 대기 중이다. [Compose 재시작 정책](https://docs.docker.com/reference/compose-file/services/#restart)

## 로컬 검증

`python -B test_main.py` 및 `python -B -m unittest discover -s tests -p test_evaluation_contract.py -q`로 스모크와 고정 운영 계약을 검사한다. 라벨링은 `python -B -m unittest discover -s tests -p test_company_labels.py -q`로, 실제 모델 평가는 `-p test_llm_evaluation.py -q`로 GMS 없이 검사한다. 가짜 엔진 시나리오와 문구 채우기는 `-p "test_fake_*.py" -q`로 검사한다. 계약 원본은 형제 `buffett-test-architecture` 저장소의 고정 커밋(`tests/test_evaluation_contract.py`의 `APPROVED_COMMIT`)이며, 체크아웃 상태와 무관하게 Git에서 직접 읽는다. 고정 커밋 뒤에 바뀐 계약 파일이 있으면 `NOTE`로 알린다. 다른 위치는 `BUFFETT_CONTRACT_ROOT`로 지정한다.

B01의 복구 검증은 별도의 `postgres:19` 컨테이너에서 실행한다. 테스트 전용 데이터베이스 `processor_b01_test`와 역할 `b01_owner`(마이그레이션 및 세션 종료를 수행하는 테스트 관리자), `b01_app`(위 런타임 권한)을 사용한다. 임시 데이터 디렉터리와 `127.0.0.1`의 별도 포트(5432 초과)를 사용한다. 마이그레이션 및 권한 적용 후 로컬 테스트 환경에만 각각 `PROCESSOR_TEST_ADMIN_DATABASE_URL`과 `PROCESSOR_TEST_DATABASE_URL`을 설정한다. URL은 해당 테스트 포트와 두 역할을 각각 명시한다.

```bash
python -B -m unittest discover -s tests -p test_job_recovery.py -q
```

격리 DB 설정이 빠져 검사가 스킵되면 B01 검증 증거로 사용할 수 없다.

동시 실행 변경(2026-12-11) 뒤 로컬 검증: 스모크 통과, 운영 계약 11건, PostgreSQL 19 복구 10건(동시 실행 상한 5, 동시 호출의 재시작 유실 처리, 세션 유실 시 동시 호출의 늦은 결과 차단 포함) 통과, 필수 스킵 0건. 복구 테스트는 3회 반복해 모두 통과했다.

B01 로컬 승인 근거는 스모크 통과, 운영 계약 11건과 PostgreSQL 19.0 복구 7건 통과(필수 스킵 0건)다. 단일 관리자 장애에서 수동 재시작 복구도 로컬에서 확인했다. 공유 Compose 기동, 자동 재시작 및 M1의 게시·공지·차단 통합은 실행 대기 중이다.

## 가짜 엔진 시나리오 (M1-02 검증용)

환경변수 `FAKE_SCENARIO`로 가짜 Small 결과를 바꿔 게시 결정의 두 경우를 실제 흐름에서 재현한다. 비우면 기존 가짜 엔진이고, 다른 값이면 Small이 실패한다. 실제 모델로 바꾼 뒤에도 시연이 끝날 때까지 남긴다.

| 값 | 결과 |
| --- | --- |
| `NO_CANDIDATES` | 모든 기업이 비교 가능·가격 매력 낮음 → `FULL`·`NO_CANDIDATES_AMONG_COMPARED`, 정상 0개(링크 없는 공지) |
| `PARTIAL` | 기본 상태가 `JUDGMENT_DEFERRED`인 기업의 Small이 실패 → `PARTIAL`·`SELECTED`, 게시하지 않음 |

## 가짜 엔진 문구 채우기 (시연용)

`GMS_KEY`가 있으면 가짜 엔진의 판정·상태·근거는 그대로 두고 문구만 GMS(`gpt-6-luna`, `fake-text-v1`)로 채운다.

- Small: 기본 상태가 `COMPARABLE`인 기업만 스냅샷 요약(사업 개요·부문·경영진 설명 앞부분, 최근 재무, 가치 지표, 수익률)을 읽고 가격 판단·논지·비교 이유를 쓴다.
- Large: 뽑힌 후보(최대 3곳)마다 Small 문서를 읽고 후보 이유·가격·사업 근거·위험·다음 확인·한 줄 요약을 쓴다.
- 모델이 쓴 대괄호 인용은 지우고 계약 형식(`[E01]`, `[기업ID/E01]`)만 붙인다. 키가 없거나 GMS가 실패하면 기존 "가짜 응답" 문구를 쓴다.
- 근거 발췌는 `차입금: 15.8조 원, 자본총계: 309.1조 원`처럼 조·억 원 단위로 쓴다.
