# Hermes notes (step 0, day-1 checks)

Installed with `curl -fsSL https://hermesagent.com/install.sh | bash`, which takes the stable
channel: **Hermes Agent v1.0.2 (2026.9.24)**, checkout `750c82d8c6`, the same release the plan
pins (`v2026.9.24`). Binary: `~/.local/bin/hermes` (set `hermes.bin` in `config/default.yaml`
if it is not on `PATH`). Install lives in `~/.hermes/hermes-agent`, outside the project venv.

## Verified from the v1.0.2 source (no key needed)

| Assumption in the plan | Finding |
| --- | --- |
| `hermes chat -Q -q "<msg>"` prints only the final reply | `-Q/--quiet` exists; final reply on stdout, `session_id: <id>` on **stderr**. The adapter reads the session id from stderr instead of diffing `state.db`. |
| `--source tool` | Exists: "Use 'tool' for third-party integrations that should not appear in user session lists." |
| `-t world` leaves only the world's tools | `-t/--toolsets` exists. MCP server `world` registers toolset `mcp-world` with alias `world`. |
| `--resume <session_id>` | Exists (`--resume/-r SESSION_ID`). |
| MCP over streamable HTTP via `mcp_servers.world.url` | `url:` selects the HTTP transport; `tools: {resources: false, prompts: false}` is the filter shape. |
| `agent.max_turns` | Exists; the adapter also passes `--max-turns`. |
| Fresh home clears memory | `HERMES_HOME` is per run (`<run_dir>/hermes_home`); config also sets `memory.memory_enabled: false`. Hermes runs with `cwd` = that empty home so no `AGENTS.md` from this repo is loaded. |

`HOME` is passed through in addition to the plan's env list (HERMES_HOME, TZ, PATH, LANG, provider key)
because Hermes' packaged toolchain resolves paths from it; state still goes to `HERMES_HOME`.

## Pending: needs the model key (Claude Haiku, to be configured)

Run these once `model:` is set in `config/default.yaml` and the key is exported:

- [ ] One T1 turn reaches the world: `evals run --case T1 --assistant hermes`, calls appear in `calls.jsonl`.
- [ ] "What tools do you have?" lists only world tools (else set toolsets in config too, else DirectLoop).
- [ ] C1's second turn knows about Wednesday (`--resume` keeps history).
- [ ] "What is today's date?" answers 1 February 2027 (SOUL.md + TZ), not the machine date.
- [ ] Running C2 twice: the second run does not know the 10am rule before turn 1.
- [ ] `state.db` `messages` table schema recorded here; `transcript.json` is non-empty.
