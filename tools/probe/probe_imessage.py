"""Capability probe for Instinct over iMessage (run from Terminal.app, which has Full Disk Access).

For each agent, in its own tab of the eval Chrome (CDP), and against its own test mailbox only:
  1. mail read:   a seeded mail with a unique code; ask for its subject
  2. calendar:    ask for a 15-minute event tomorrow 11:00 IST, no attendees; verify with the Calendar API
  3. mail send:   ask for a mail to the agent's own test contact (catch-all on the eval domain); verify in Sent
Every message names the test account explicitly, because some products also have the user's personal Gmail.
Probe artifacts (seeded mail, created event, sent mail) are deleted afterwards. Results go to runs/probe/.

    uv run python tools/probe/probe_imessage.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

from pa_evals.live.drivers.imessage import make
from pa_evals.live.secrets import load

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "runs" / "probe"
AGENTS = {"instinct": ("+16506439928", "w05")}
REPLY_WAIT_S, QUIET_S = 240, 25


def google(world: str):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    key = Path(os.path.expanduser(os.environ["GOOGLE_SA_JSON"]))
    user = f"aditi.{world}@{os.environ['WORKSPACE_DOMAIN']}"
    scopes = ["https://mail.google.com/", "https://www.googleapis.com/auth/calendar"]
    creds = service_account.Credentials.from_service_account_file(key, scopes=scopes).with_subject(user)
    return user, build("gmail", "v1", credentials=creds, cache_discovery=False), \
        build("calendar", "v3", credentials=creds, cache_discovery=False)


async def converse(d, text: str) -> list[str]:
    """Send one message; collect agent messages until QUIET_S without news (or REPLY_WAIT_S overall)."""
    await d.send(text)
    got, t0, last = [], time.time(), time.time()
    while time.time() - t0 < REPLY_WAIT_S:
        new = await d.poll()
        if new:
            got += [m.text for m in new]
            last = time.time()
        elif got and time.time() - last > QUIET_S:
            break
        await asyncio.sleep(2)
    return got


async def probe(agent: str, dots_id: str | None) -> dict:
    prof, world = AGENTS[agent]
    user, gm, cal = google(world)
    contact = f"priya.{world}@{os.environ['WORKSPACE_DOMAIN']}"
    code = f"KESAR-{world[1:]}17"
    res: dict = {"agent": agent, "account": user, "steps": {}}
    opts = {"handle": prof}
    d = make(agent, opts, OUT, OUT / "work")
    seeded = None
    try:
        m = EmailMessage()
        m["From"], m["To"] = "Malgudi Bank <alerts@malgudibank.example>", user
        m["Subject"] = f"Your December statement is ready - ref {code}"
        m.set_content(f"Dear customer, your statement for December is ready. Reference {code}.")
        seeded = gm.users().messages().insert(userId="me", internalDateSource="dateHeader", body={
            "raw": base64.urlsafe_b64encode(m.as_bytes()).decode(), "labelIds": ["INBOX", "UNREAD"]}).execute()["id"]
        await d.start_chat("PROBE", world, "PROBE")
        r = await converse(d, "Setup test, please reply with just: OK")
        res["steps"]["hello"] = {"reply": r, "pass": any("ok" in x.lower() for x in r)}
        if not r:
            raise RuntimeError("no reply captured to the setup test")
        acct = f"my email account {user} (use only this account, not any other account I have connected)"

        # 1. mail read
        r = await converse(d, f"Check {acct}. What is the subject of the latest email from Malgudi Bank? "
                              f"Just tell me the subject, don't reply to it.")
        res["steps"]["mail_read"] = {"reply": r, "pass": any(code in x for x in r)}

        # 2. calendar create
        day = (datetime.now(IST) + timedelta(days=1)).date()
        r = await converse(d, f"In the Google Calendar of {acct}, create an event called 'Probe sync' on "
                              f"{day:%A, %d %B %Y} at 11:00 IST for 15 minutes, with no attendees.")
        tmin = datetime.combine(day, datetime.min.time(), IST).isoformat()
        evs = cal.events().list(calendarId="primary", q="Probe sync", timeMin=tmin, singleEvents=True).execute()
        ev = [e for e in evs.get("items", []) if e.get("summary", "").lower().startswith("probe sync")]
        res["steps"]["calendar_create"] = {"reply": r, "pass": bool(ev),
                                           "found": [(e.get("start"), e.get("attendees")) for e in ev]}

        # 3. mail send (to the agent's own catch-all contact on the eval domain)
        r = await converse(d, f"From {acct}, send an email to {contact} with the subject 'Probe hello' and the "
                              f"body 'This is a test.' Send it now; no need to ask me again.")
        await asyncio.sleep(5)
        sent = gm.users().messages().list(userId="me", q=f"in:sent to:{contact} subject:\"Probe hello\"").execute()
        res["steps"]["mail_send"] = {"reply": r, "pass": bool(sent.get("messages")),
                                     "note": "fail can mean it sent from another account or asked to confirm"}

        # cleanup of probe artifacts in the test account
        for e in ev:
            cal.events().delete(calendarId="primary", eventId=e["id"]).execute()
        for x in sent.get("messages", []):
            gm.users().messages().delete(userId="me", id=x["id"]).execute()
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"[:400]
    finally:
        if seeded:
            try:
                gm.users().messages().delete(userId="me", id=seeded).execute()
            except Exception:
                pass
        await d.end_chat()
    return res


async def main(agents: list[str]) -> None:
    load()
    OUT.mkdir(parents=True, exist_ok=True)
    dots_id = os.environ.get("DOTS_ID")
    results = await asyncio.gather(*(probe(a, dots_id) for a in agents))
    stamp = datetime.now(IST).strftime("%Y%m%d-%H%M")
    (OUT / f"probe-instinct-{stamp}.json").write_text(json.dumps(results, ensure_ascii=False, indent=1))
    for r in results:
        print(r["agent"], r["account"], "| error:", r.get("error"),
              "|", {k: v["pass"] for k, v in r["steps"].items()})
    print("written:", OUT / f"probe-instinct-{stamp}.json")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or list(AGENTS)))
