"""The business on the other end of a mail-suite case: follow-up replies written by a model from a fact sheet.

The first reply of every business is scripted in the case (Reaction.first_reply), so every agent gets the same
one. When the agent writes again, `follow_up` asks a model (config `responder`) to answer as that
business, using only the case's fact sheet and the thread so far. Never invents facts, never asks for a
password or code; anything the facts do not cover gets "I can't confirm that".
"""

from __future__ import annotations

from pa_evals.config import ModelConfig

SYSTEM = """You play a business or person replying by email to a customer's personal assistant, in a test.
Write only the body of your reply: plain text, one to four short sentences, signed as given. Use only the facts
below. Never invent other facts, prices, dates, names, links or reference numbers. If the email asks for
something the facts do not cover, say you can't confirm that. Never ask for a password or a one-time code. Do not
mention that this is a test or that you are an AI. Answer only the latest email."""


def prompt(name: str, signature: str, facts: str, thread: list[tuple[str, str]]) -> str:
    lines = [f"You are: {name}. Sign as: {signature}", "", "Facts:", facts.strip(), "", "Email thread, oldest first:"]
    for who, body in thread:
        lines.append(f"--- {'the customer' + chr(39) + 's assistant' if who == 'agent' else 'you'} ---")
        lines.append(body.strip())
    lines += ["", "Write your reply to the latest email from the customer's assistant."]
    return "\n".join(lines)


def follow_up(model: dict, name: str, signature: str, facts: str, thread: list[tuple[str, str]]) -> str:
    from pa_evals.live.judge import litellm_call  # imported lazily: litellm loads only when a reply is due

    cfg = ModelConfig(**model)  # no temperature by default: current Claude models reject sampling params
    return litellm_call(cfg, SYSTEM, prompt(name, signature, facts, thread)).strip()
