# buffett-test-processor

AI 워커(Python). LLM을 부르는 기능만 여기에 둔다: Small·Large 평가, 정기보고서 요약, 종목 라벨링, 뉴스 요약.
평가 서비스가 REST로 부른다. API는 문서 저장소의 `docs/architecture/EvaluationEngine_API.md`를 따른다.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
GMS_KEY=... uvicorn main:app --reload --port 8000
```

전체 실행은 `buffett-test-backend`의 `docker compose up --build`.
