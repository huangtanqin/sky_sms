"""Run the local workbench from PyCharm."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import sleep

import httpx


def main() -> None:
    project = Path(__file__).resolve().parents[1]
    backend = project / "backend"
    frontend = project / "frontend"
    vite = frontend / "node_modules" / "vite" / "bin" / "vite.js"
    node = shutil.which("node")
    if node is None or not vite.is_file():
        raise SystemExit("Install Node.js and run npm ci from frontend before starting the workbench.")

    windows_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.run(
        [sys.executable, "-m", "app.cli", "init-admin"],
        cwd=backend,
        stdin=subprocess.DEVNULL,
        stdout=1,
        stderr=2,
        creationflags=windows_flags,
        check=True,
    )

    services = (
        (
            "API",
            backend,
            [
                sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory",
                "--host", "127.0.0.1", "--port", "8000", "--no-access-log",
            ],
        ),
        ("Vite", frontend, [node, str(vite)]),
        ("收码后台", backend, [sys.executable, "-m", "app.worker"]),
    )
    workbench_url = "http://127.0.0.1:5173"
    ready = False
    processes = []
    try:
        for name, directory, command in services:
            print(f"Starting {name}", flush=True)
            process = subprocess.Popen(
                command,
                cwd=directory,
                stdin=subprocess.DEVNULL,
                stdout=1,
                stderr=2,
                creationflags=windows_flags,
            )
            processes.append((name, process))
        with httpx.Client(base_url=workbench_url, timeout=1.5, trust_env=False) as client:
            while True:
                for name, process in processes:
                    if process.poll() is not None:
                        raise SystemExit(f"{name} exited with code {process.returncode}.")
                if not ready:
                    try:
                        response = client.get("/api/health")
                        ready = response.status_code == 200 and response.json() == {"status": "ok"}
                    except (httpx.RequestError, ValueError):
                        pass
                    if ready:
                        print(f"Skyai SMS ready at {workbench_url}", flush=True)
                sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for _, process in reversed(processes):
            if process.poll() is None:
                process.terminate()
        for _, process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    main()
