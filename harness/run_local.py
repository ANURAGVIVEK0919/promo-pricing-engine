"""Run the whole thing WITHOUT Docker: a throw-away Postgres (pgserver, from the project venv),
two real uvicorn replicas of the app, then the live harness against both.

    .venv\\Scripts\\python -m harness.run_local [harness args...]

Used for development on machines without Docker.  The official way to run is `docker compose up`.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

import httpx
import pgserver


def main() -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    srv = pgserver.get_server(tempfile.mkdtemp(prefix="promo_pg_"), cleanup_mode="stop")
    env = dict(os.environ, DATABASE_URL=srv.get_uri(), ADMIN_TOKEN="dev-admin-token")
    ports = [8001, 8002]
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "--factory", "promo.app:app_factory", "--port", str(p),
             "--log-level", "error"],
            cwd=root, env=env,
        )
        for p in ports
    ]
    try:
        for p in ports:
            for _ in range(60):
                try:
                    if httpx.get(f"http://127.0.0.1:{p}/readyz", timeout=2).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.5)
            else:
                print("replica did not start on", p)
                return 2
        bases = ",".join(f"http://127.0.0.1:{p}" for p in ports)
        return subprocess.call([sys.executable, "-m", "harness.run_harness", "--bases", bases, *sys.argv[1:]], cwd=root)
    finally:
        for pr in procs:
            pr.terminate()
        for pr in procs:
            try:
                pr.wait(10)
            except subprocess.TimeoutExpired:
                pr.kill()
        srv.cleanup()


if __name__ == "__main__":
    sys.exit(main())
