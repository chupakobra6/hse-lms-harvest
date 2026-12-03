import threading
from contextlib import ExitStack
from http.server import ThreadingHTTPServer

import pytest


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
