"""
API de famouset.

Arranca con:        uvicorn main:app --reload --port 8009
Docs interactivas:  http://127.0.0.1:8009/docs
"""

from fastapi import FastAPI

app = FastAPI(title="famouset")


@app.get("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8009, reload=True)
