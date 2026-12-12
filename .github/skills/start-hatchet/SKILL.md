---
name: start-hatchet
description: Start the local Docker Desktop Hatchet Lite stack and its VEA/Brent and ASX workflow worker, then verify the UI and worker. Use when asked to start or open Hatchet in this repository.
---

# Start Hatchet

Run these steps from the repository root on Windows. Starting the services is not the same as manually triggering a workflow run; do not trigger a run unless explicitly asked.

1. Check that `docker-compose.hatchet.yml` and the private `.env.local` exist. Do not display, copy, or log `.env.local` or any token. If it is missing, report that the worker needs its private configuration rather than inventing credentials.
2. Check `docker info`. If the Docker engine is unavailable, start Docker Desktop with `Start-Process 'C:\Program Files\Docker\Docker\Docker Desktop.exe'` (after verifying that path exists). Wait up to three minutes, checking `docker info` every five seconds. If it remains unavailable, report the error and stop.
3. Start the application database, which creates the external network required by the worker: `docker compose up -d postgres`. Check that it is healthy with `docker compose ps postgres`. Do not run migrations automatically; if the worker reports missing tables, explain that the documented `uv run alembic upgrade head` is needed.
4. Start Hatchet Lite, its own PostgreSQL, and the worker with `docker compose -f docker-compose.hatchet.yml --profile worker up -d worker`. If the worker image has not been built, or the workflow code/dependencies have changed since the image was built, use `docker compose -f docker-compose.hatchet.yml --profile worker up -d --build worker`. Do not delete volumes or recreate healthy services needlessly.
5. Wait for `http://127.0.0.1:8888` to return HTTP 200, then check `docker compose -f docker-compose.hatchet.yml --profile worker ps` for the running Hatchet server, healthy Hatchet PostgreSQL, and running worker. Check recent worker logs with `docker compose -f docker-compose.hatchet.yml --profile worker logs --since 2m --tail 30 worker` for a successful worker startup and any errors. Report startup failures explicitly; a running container alone does not establish that its workflows work.
6. If a browser canvas is available, open or refresh `http://localhost:8888` and confirm it displays Hatchet (the sign-in page is expected when not authenticated). Report the URL and the actual service status. Do not enter credentials on the user's behalf.

Keep Docker Desktop running for scheduled jobs. The containers have `restart: unless-stopped`, but a powered-off computer cannot run a scheduled job; the worker's catch-up check handles the latest missed session after startup.
