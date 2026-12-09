from fastapi import FastAPI

app = FastAPI(title="buffett-test-processor")


@app.get("/health")
def health():
    return {"status": "UP"}
