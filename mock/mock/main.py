from fastapi import FastAPI

app = FastAPI(title="mock-kinescope")


@app.get("/_health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
