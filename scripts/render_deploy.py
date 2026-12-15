"""Create (or update) the free Render deployment through the Render API, reading secrets from .env.

Secrets go straight from .env to Render's API; this script never prints them.

    python -m scripts.render_deploy            # create/update Postgres + web service, trigger deploy
    python -m scripts.render_deploy --status   # show service + latest deploy status
    python -m scripts.render_deploy --logs 100 [--grep=text] [--start=ISO] [--end=ISO]   # service logs (secrets scrubbed)
"""
from __future__ import annotations

import os
import sys
import time

import httpx
from dotenv import dotenv_values

API = "https://api.render.com/v1"
REPO = "https://github.com/swapnilbhatt-del/anchorline-pilot"
SERVICE, DB = "anchorline-pilot", "anchorline-state"
REGION = "virginia"
SECRET_KEYS = ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY", "GEMINI_API_KEY", "SENDER_EMAIL",
               "SENDER_APP_PASSWORD", "EDGAR_USER_AGENT", "OUTBOX_TOKEN", "ANTHROPIC_API_KEY", "GITHUB_DISPATCH_TOKEN"]
OPTIONAL_KEYS = {"ANTHROPIC_API_KEY", "GITHUB_DISPATCH_TOKEN"}
PLAIN = {"ALPACA_BASE_URL": "https://paper-api.alpaca.markets", "DATA_DIR": "/data", "RULES_PATH": "/data/rules.yaml",
         "REPORT_TO": "squad_1@pg27.mesaschool.co", "COMMAND_FROM": "squad_1@pg27.mesaschool.co",
         "IMAP_HOST": "imap.gmail.com", "SMTP_HOST": "smtp.gmail.com", "SMTP_PORT": "465", "HOSTING_USD_PER_DAY": "0",
         "MAIL_TRANSPORT": "outbox"}   # free Render blocks outbound SMTP; .github/workflows/mail-relay.yml sends

env = {k: v for k, v in dotenv_values(".env").items() if v}
_secret_vals = [v for k, v in env.items() if len(v) >= 6 and any(t in k for t in ("KEY", "SECRET", "PASSWORD", "EMAIL", "AGENT", "TOKEN"))]


def scrub(text: str) -> str:
    for v in _secret_vals:
        text = text.replace(v, "[REDACTED]")
    return text


def client() -> httpx.Client:
    key = env.get("RENDER_API_KEY") or os.environ.get("RENDER_API_KEY")
    if not key:
        sys.exit("RENDER_API_KEY missing in .env")
    return httpx.Client(base_url=API, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                        timeout=60)


def call(c: httpx.Client, method: str, path: str, **kw):
    r = c.request(method, path, **kw)
    if r.status_code >= 400:
        sys.exit(f"Render API {method} {path} -> {r.status_code}: {scrub(r.text)[:600]}")
    return r.json() if r.content else None


def unwrap(items, key):
    return [i.get(key, i) for i in (items or [])]


def owner_id(c) -> str:
    owners = unwrap(call(c, "GET", "/owners", params={"limit": 20}), "owner")
    if not owners:
        sys.exit("no Render workspace found")
    return owners[0]["id"]


def ensure_postgres(c, oid) -> str:
    dbs = [d for d in unwrap(call(c, "GET", "/postgres", params={"name": DB, "limit": 20}), "postgres") if d["name"] == DB]
    if dbs:
        pid = dbs[0]["id"]
        print(f"postgres {DB}: exists ({pid}, status {dbs[0].get('status')})")
    else:
        d = call(c, "POST", "/postgres", json={"name": DB, "ownerId": oid, "plan": "free", "region": REGION,
                                                "version": "16", "databaseName": "anchorline", "databaseUser": "anchorline"})
        pid = d["id"]
        print(f"postgres {DB}: created ({pid})")
    for _ in range(60):
        d = call(c, "GET", f"/postgres/{pid}")
        if d.get("status") == "available":
            break
        time.sleep(10)
    else:
        sys.exit("postgres did not become available within 10 minutes")
    info = call(c, "GET", f"/postgres/{pid}/connection-info")
    url = info.get("internalConnectionString")
    if not url:
        sys.exit("no internal connection string returned")
    _secret_vals.append(url)
    return url


def env_vars(db_url: str) -> list[dict]:
    missing = [k for k in SECRET_KEYS if k not in OPTIONAL_KEYS and not env.get(k)]
    if missing:
        sys.exit(f"missing in .env: {missing}")
    out = dict(PLAIN)
    out["LLM_MODEL"] = env.get("LLM_MODEL", "gemini-3.8-flash,gemini-3.7-flash,gemini-3.5-flash,gemini-3.5-flash-lite")
    out["DATABASE_URL"] = db_url
    for k in SECRET_KEYS:
        if env.get(k) and not env[k].startswith(("your-", "paste-")):
            out[k] = env[k]
    return [{"key": k, "value": v} for k, v in out.items()]


def find_service(c):
    svcs = [s for s in unwrap(call(c, "GET", "/services", params={"name": SERVICE, "limit": 20}), "service")
            if s["name"] == SERVICE]
    return svcs[0] if svcs else None


def ensure_service(c, oid, evs) -> dict:
    s = find_service(c)
    if s:
        call(c, "PUT", f"/services/{s['id']}/env-vars", json=evs)
        print(f"service {SERVICE}: exists ({s['id']}); env vars updated")
    else:
        s = call(c, "POST", "/services", json={
            "type": "web_service", "name": SERVICE, "ownerId": oid, "repo": REPO, "branch": "main",
            "autoDeploy": "yes", "envVars": evs,
            "serviceDetails": {"runtime": "docker", "plan": "free", "region": REGION, "healthCheckPath": "/health",
                               "envSpecificDetails": {"dockerfilePath": "./Dockerfile", "dockerContext": "."}}})
        s = s.get("service", s)
        print(f"service {SERVICE}: created ({s['id']})")
    return s


def status(c):
    s = find_service(c)
    if not s:
        print("service not found")
        return
    url = (s.get("serviceDetails") or {}).get("url")
    deps = unwrap(call(c, "GET", f"/services/{s['id']}/deploys", params={"limit": 1}), "deploy")
    d = deps[0] if deps else {}
    print(f"service {s['id']} url={url} suspended={s.get('suspended')} "
          f"latest deploy={d.get('id')} status={d.get('status')} commit={(d.get('commit') or {}).get('id', '')[:7]}")


def logs(c, n: int = 80, text: str | None = None, start: str | None = None, end: str | None = None):
    s = find_service(c)
    params = [("ownerId", owner_id(c)), ("resource", s["id"]), ("limit", str(n)), ("direction", "backward")]
    if text:
        params.append(("text", text))
    if start:
        params.append(("startTime", start))
    if end:
        params.append(("endTime", end))
    data = call(c, "GET", "/logs", params=params)
    for line in reversed(data.get("logs", [])):
        print(scrub(f"{line.get('timestamp', '')[:19]} {line.get('message', '')}")[:400])


def _opt(name: str) -> str | None:
    return next((a.split("=", 1)[1] for a in sys.argv if a.startswith(f"--{name}=")), None)


KNOWN = ("--logs", "--status", "--grep=", "--start=", "--end=")


def main():
    extra = [a for a in sys.argv[1:] if not a.isdigit() and not a.startswith(KNOWN)]
    if extra:
        print(__doc__)
        sys.exit(f"unknown argument(s): {' '.join(extra)} (nothing deployed)")
    with client() as c:
        if "--logs" in sys.argv:
            i = sys.argv.index("--logs")
            logs(c, int(sys.argv[i + 1]) if len(sys.argv) > i + 1 and sys.argv[i + 1].isdigit() else 80,
                 _opt("grep"), _opt("start"), _opt("end"))
            return
        if "--status" in sys.argv:
            status(c)
            return
        oid = owner_id(c)
        db_url = ensure_postgres(c, oid)
        s = ensure_service(c, oid, env_vars(db_url))
        url = (s.get("serviceDetails") or {}).get("url")
        if url and env.get("PUBLIC_URL") != url:
            call(c, "PUT", f"/services/{s['id']}/env-vars/PUBLIC_URL", json={"value": url})
            print(f"PUBLIC_URL set to {url}")
        call(c, "POST", f"/services/{s['id']}/deploys", json={"clearCache": "do_not_clear"})
        print("deploy triggered")
        status(c)


if __name__ == "__main__":
    main()
