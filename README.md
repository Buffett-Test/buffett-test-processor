# buffett-test-processor

AI 워커(Python). LLM을 부르는 기능만 여기에 둔다: Small·Large 평가, 정기보고서 요약, 종목 라벨링, 뉴스 요약.
평가 서비스가 REST로 부른다. API는 문서 저장소의 `docs/architecture/EvaluationEngine_API.md`를 따른다.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
GMS_KEY=... uvicorn main:app --reload --port 8000
```

지금은 가짜 구현(M1)이다. `/v1/small-evaluations`, `/v1/batch-selections`, `/v1/jobs/{jobId}`가 LLM 없이 고정 JSON을 돌려주고, 작업은 접수 즉시 `COMPLETED`가 된다. 자체 점검은 `python test_main.py`.

전체 실행은 `buffett-test-backend`의 `docker compose up --build`.
