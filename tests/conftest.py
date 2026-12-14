import threading
from contextlib import ExitStack
from http.server import ThreadingHTTPServer

import pytest
from playwright.async_api import BrowserType


@pytest.fixture
def no_shader_disk_cache(monkeypatch):
    # Keep real, isolated persistent profiles for resume tests without Chrome's shader files.
    launch = BrowserType.launch_persistent_context

    async def launch_without_cache(self, *args, **kwargs):
        kwargs["args"] = [*(kwargs.get("args") or []), "--disable-gpu-shader-disk-cache"]
        return await launch(self, *args, **kwargs)

    monkeypatch.setattr(BrowserType, "launch_persistent_context", launch_without_cache)


@pytest.fixture
def serve_http():
    with ExitStack() as servers:

        def start(handler):
            server = servers.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler))
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()
            servers.callback(thread.join)
            servers.callback(server.shutdown)
            return f"http://127.0.0.1:{server.server_port}"

        yield start
