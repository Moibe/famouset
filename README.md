# famouset

API (FastAPI), puerto 8009.

```bash
python -m venv .venv
.venv/Scripts/activate
pip install -r requirements.txt
uvicorn main:app --reload --port 8009
```

- `GET /health` → `{"status": "ok"}`
- Docs: http://127.0.0.1:8009/docs
