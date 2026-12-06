from fastapi import FastAPI, HTTPException
import psycopg

app = FastAPI(title="CRYPTOPILOT", docs_url=None, redoc_url=None, openapi_url=None)

@app.get("/health")
def health():
    try:
        with psycopg.connect("dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3") as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database(), current_user")
                database, user = cur.fetchone()
        return {"status": "ok", "database": database, "user": user}
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Database unavailable")
