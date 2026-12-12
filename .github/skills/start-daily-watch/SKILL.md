---
name: start-daily-watch
description: Start or reopen the local Daily Watch Streamlit dashboard and its PostgreSQL database in this repository. Use when asked to start, run, or open Daily Watch, including its VEA/Brent and ASX 200 pages.
---

# Start Daily Watch

Run from the repository root on Windows. Do not fetch, ingest, migrate, or change database settings as part of routine startup.

1. Check `dashboards\daily_watch_dashboard.py` exists. Read the effective database endpoint without displaying credentials:

   ```powershell
   uv run python -c "from asx_financials.config import Settings; from sqlalchemy.engine import make_url; u=make_url(Settings().database_url); print(u.host, u.port, u.database)"
   ```

   `Settings` reads `.env` and allows environment overrides; `.env.local` is not read by this dashboard. Do not print the full `DATABASE_URL`. The local Compose database maps its internal port 5432 to the host port specified by `POSTGRES_PORT` (default 5432); this host port must match the effective `DATABASE_URL`.
2. Check `docker info`. If the engine is unavailable, run `docker desktop start`, then wait up to three minutes for `docker info` to succeed. If Docker Desktop cannot start, stop and report the blocker. Set `$env:POSTGRES_PORT` to the effective database URL's host port **in the same PowerShell command** as `docker compose up -d postgres`; each tool command starts in a fresh shell. Check `docker compose ps postgres` for a healthy container and a binding to the expected host port. Do not recreate the service, delete volumes, substitute a different database, or change `.env` silently to work around a port conflict.
3. Connect using `Settings().database_url` with a short timeout and verify `select current_database()` succeeds. Read `select version_num from alembic_version` and compare with `uv run alembic heads` if migration status is in doubt. Do not run `alembic upgrade head` without an explicit request; report missing/outdated migrations rather than claiming the dashboard works.
4. Check `http://127.0.0.1:8501/_stcore/health`. If it responds, verify the port's owning process is this repository's `streamlit run dashboards\daily_watch_dashboard.py` before reusing it. If another application owns 8501, stop and report the conflict; do not kill that process. If Daily Watch is not running, start `uv run streamlit run dashboards\daily_watch_dashboard.py --server.headless true --server.port 8501` using an attached background command or, when it must remain available after the turn, a detached command. Do not start a duplicate. Wait briefly for the health endpoint to return HTTP 200; inspect command output if it exits early.
5. Open or refresh `http://localhost:8501/` in the browser canvas when available. Confirm that the Daily Watch page renders. If the user was on a specific page, navigate back to it and confirm its content loads without a PostgreSQL error; HTTP 200 from Streamlit alone does not prove that the database-backed page works. Report the URL and actual status, or the specific blocker.
