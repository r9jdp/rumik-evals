"""The world's tools served over MCP (streamable HTTP on 127.0.0.1)."""

import json
import socket
import threading
import time
from typing import Callable

import uvicorn
from mcp.server.fastmcp import FastMCP

from pa_evals.world.gateway import ToolGateway
from pa_evals.world.tools import TOOLS, args_signature, describe


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wrapper(gateway: ToolGateway, name: str) -> Callable:
    def tool(**kwargs):
        out = gateway.call(name, kwargs)
        if not out["ok"]:
            raise RuntimeError(out["error"])
        return json.dumps(out["result"], sort_keys=True)

    tool.__signature__ = args_signature(TOOLS[name]).replace(return_annotation=str)
    tool.__name__ = name
    return tool


def build_app(gateway: ToolGateway, port: int) -> FastMCP:
    mcp = FastMCP("world", host="127.0.0.1", port=port, log_level="WARNING")
    for name, fn in TOOLS.items():
        mcp.add_tool(_wrapper(gateway, name), name=name, description=describe(fn),
                     structured_output=False)
    return mcp


def start_server(gateway: ToolGateway, port: int | None = None) -> tuple[str, Callable[[], None]]:
    """Start the MCP server in a background thread; returns (url, stop)."""
    port = port or free_port()
    app = build_app(gateway, port).streamable_http_app()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline or not thread.is_alive():
            raise RuntimeError("world MCP server failed to start")
        time.sleep(0.05)

    def stop() -> None:
        server.should_exit = True
        thread.join(timeout=10)

    return f"http://127.0.0.1:{port}/mcp", stop
