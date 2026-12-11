"""Drivers: send user text to one agent chat, return the agent's messages (`Driver` in contracts.py).

A driver instance holds one chat at a time; the runner makes one instance per concurrent chat.

Error types decide the recorded status (docs/live-harness.md section 5):
- `AgentError`: the agent (product) failed. The only exception recorded as `agent_error`.
- `SetupError`: the harness or its environment failed (missing binary or key, bad command line).
  Any other exception is also treated as a setup failure: it is never the agent's fault.

Optional driver extras the runner uses when present:
- `preflight()` (sync): check the environment once before the run and fill `version`; raise SetupError.
- `drain_log() -> list[str]`: the driver's own log lines since the last call (written to driver.log).
"""


class SetupError(RuntimeError):
    """The harness or its environment failed; never recorded as an agent failure."""


class AgentError(RuntimeError):
    """The agent failed to answer (error reply, crash, refusal by the product's own runtime)."""
