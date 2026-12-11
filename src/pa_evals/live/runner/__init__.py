"""The live runner: lanes (the frozen partition), the scripted user simulator and the asyncio orchestrator.

    lanes.build_partition / lanes.fold      case variants -> logical lanes -> an agent's physical lanes
    simulator.Simulator                     reply / fallback / next turn / end, after each agent turn
    orchestrator.Orchestrator / run_live    seed, chat, listen, export, and the run folder

`evals live run|dry-run` (pa_evals.cli) wires these to config/live.yaml.
"""
