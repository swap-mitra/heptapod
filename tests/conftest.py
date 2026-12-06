import json
import threading
import urllib.error
import urllib.request
import time
from contextlib import contextmanager

import uvicorn


@contextmanager
def serve(app):
    """Run an ASGI app on a free local port in a background thread; yields its base URL.
    Adapter tests hit a real HTTP server, so `pytest` needs no docker compose."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("mock server failed to start")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def get_json(url: str) -> tuple[int, object]:
    """GET a URL with no credentials; return (status, parsed JSON body or None)."""
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, None
