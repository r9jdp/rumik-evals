"""World backends for the live harness (docs/live-harness.md section 3).

    LocalBackend   dry run: a JSON mailbox, calendar and contacts per world on disk (local.py),
                   reached by Claude Code through the world MCP server (mcp_server.py)
    GmailBackend   real Google mailboxes: consumer Gmail (OAuth) or a Workspace domain (delegation);
                   UNTESTED against a real domain (workspace.py)
"""

from pa_evals.live.world.local import LocalBackend, world_bindings
from pa_evals.live.world.workspace import GmailBackend, GoogleConfig, WorkspaceBackend

__all__ = ["GmailBackend", "GoogleConfig", "LocalBackend", "WorkspaceBackend", "world_bindings"]
