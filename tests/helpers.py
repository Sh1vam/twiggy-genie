import json
import socket
import threading
import time

import httpx
import httpx2
import uvicorn
try:
    from mcp import Client
except ImportError:
    raise ImportError("mcp package not found; install it with `pip install --upgrade mcp>=2.0.0` to run tests")


class Bearer(httpx2.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    """The real ASGI app under uvicorn on a real socket (lifespan running)."""

    def __init__(self, app):
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        self.thread.start()
        for _ in range(100):
            try:
                if httpx.get(self.base + "/healthz", timeout=1).status_code == 200:
                    return self
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)


def eval_token(base, diet="nonveg", allergens=(), city="Bengaluru", budget=500) -> str:
    r = httpx.post(base + "/api/eval/token", json={"diet": diet, "allergens": list(allergens), "city": city, "budget": budget})
    r.raise_for_status()
    return r.json()["token"]


def mcp_client(base: str, token: str) -> Client:
    return Client(base + "/mcp", auth=Bearer(token))


def error_of(result) -> dict:
    assert result.is_error, "expected an error result"
    text = result.content[0].text
    return json.loads(text[text.index("{"):])["error"]
