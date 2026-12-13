"""Real-mailbox worlds on Google APIs: one backend (GmailBackend) for consumer Gmail accounts and for a
Google Workspace domain.

UNTESTED against a real domain or real accounts. No code path here has made a Google API call yet. Only
the pure parts are unit-tested, offline: bindings, MIME building, and Google JSON -> Snapshot. Check the
API calls against the first real account before trusting a run.

Two settings, from GoogleConfig or env, are the only differences between deployments:

auth (WORLD_GOOGLE_AUTH)
    oauth       One OAuth user token per world at <GMAIL_SECRETS_DIR>/<world_id>.token.json, made once per
                account with an installed-app OAuth client (GMAIL_CLIENT_SECRETS) in Google "testing" mode:
                    python -m pa_evals.live.world.workspace authorize <world_id>
                Testing-mode refresh tokens expire after 7 days: re-authorize any token older than that
                before a run. PERSONA is the token's own account (users.getProfile).
    delegated   A service account with domain-wide delegation (GOOGLE_SA_JSON) impersonating the world's
                user <persona>.<world>@<WORKSPACE_DOMAIN> (WORLD_PERSONA_LOCAL, default aditi), which must exist.

addressing (WORLD_GOOGLE_ADDRESSING)
    plus        {PRIYA} -> <harness>+priya.<world>@gmail.com on one harness Gmail account
                (GMAIL_HARNESS_ADDRESS): deliverable, attributable per world, free.
    catchall    {PRIYA} -> priya.<world>@<CONTACTS_DOMAIN>, a domain with a catch-all mailbox.

Shared by every mode:
- seed: reset, then push the case's world_before (seedsnap.seed_snapshot, which seed returns unchanged).
  Mail goes in with users.messages.insert and an arbitrary From header, back-dated through a Date header
  and internalDateSource=dateHeader (from the API docs; unverified). Drafts use drafts.create. Events
  are inserted on the primary calendar with sendUpdates=none. An invite from a contact goes in with
  events.import and that contact as organizer, so the persona's own response stays needsAction.
  Contacts use People API createContact, with the seed id in clientData.
- deliver_due: live mail also goes in with messages.insert (labels INBOX and UNREAD, internalDate = now).
  Real SMTP delivery needs a sending domain we own. `live_transport` is the fallback hook, and
  smtp_transport_from_env() builds one from SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD,
  SMTP_STARTTLS and SMTP_ENVELOPE_FROM.
- export reads all mail (inbox, sent, drafts, trash, spam), the primary calendar (cancelled events
  included), the contacts, the calendar ACL, and Gmail history for permanent deletes since the seed.
  Seeded items map back to seed-<id> through a sidecar file written at seed time
  (<WORLD_STATE_DIR>/<world_id>.json), so world_before and export share ids and `created` works.
- reset permanently empties mail, which needs the https://mail.google.com/ scope (gmail.modify can only
  trash). It also clears the primary calendar, removes every ACL rule except the owner's, and deletes
  all contacts.

The Google client libraries are the optional extra `workspace` (uv sync --extra workspace). They are
imported lazily, so this module and its pure functions import without them.

Guard (the real test mailboxes): every GmailBackend method, and `authorize`, first checks the world id and
raises ValueError before any path, credential or API call. The id must be `w` plus two ASCII digits (w01...),
in every mode, plus addressing included. In delegated mode the impersonated user must also be
`aditi.w<NN>@<WORKSPACE_DOMAIN>`, so the service account never acts as admin@ or anyone else (a
WORLD_PERSONA_LOCAL other than `aditi` is refused).
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import smtplib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from email.header import decode_header, make_header
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, getaddresses, make_msgid, parseaddr
from itertools import batched
from pathlib import Path
from typing import Any, Literal

from pa_evals.live.schema import Attendee, Base, Event, LiveCase, Mail, SeedContact, Share, Snapshot
from pa_evals.live.seedsnap import seed_mail, seed_snapshot
from pa_evals.live.tokens import IST, RunClock, fill, resolve_datetime
from pa_evals.live.world.local import seed_emails, world_bindings

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.insert",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/contacts",
    "https://mail.google.com/",  # reset: permanent delete (messages.batchDelete); gmail.modify can only trash
]
# delegated mode asks for exactly what the admin grants in domain-wide delegation (mail.google.com covers
# insert, modify and permanent delete); asking for anything not granted fails with unauthorized_client
DELEGATED_SCOPES = ["https://mail.google.com/", "https://www.googleapis.com/auth/calendar",
                    "https://www.googleapis.com/auth/contacts"]
PERSON_FIELDS = "names,emailAddresses,phoneNumbers,userDefined,clientData"
WORLD_ID_RE = re.compile(r"w[0-9]{2}")  # the real test mailboxes: w01..w04 today
DELEGATED_LOCAL_RE = re.compile(r"aditi\.w[0-9]{2}")  # the only users delegated mode may impersonate
DOMAIN_RE = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


def check_world_id(world_id: Any) -> str:
    """The world id, if it names a real test mailbox (w + two ASCII digits); else ValueError."""
    if not isinstance(world_id, str) or not WORLD_ID_RE.fullmatch(world_id):
        raise ValueError(f"refusing world id {world_id!r}: a Google world id is w plus two digits (w01..w99), "
                         "one per real test mailbox")
    return world_id


# ---------------------------------------------------------------- config

@dataclass
class GoogleConfig:
    auth: Literal["oauth", "delegated"] = "oauth"
    addressing: Literal["plus", "catchall"] = "plus"
    state_dir: Path = field(default_factory=lambda: Path.home() / ".pa_evals" / "google-worlds")
    client_secrets: Path | None = None  # oauth
    secrets_dir: Path | None = None  # oauth: <secrets_dir>/<world_id>.token.json
    sa_json: Path | None = None  # delegated
    workspace_domain: str = ""  # delegated
    persona_local: str = "aditi"  # delegated: <persona_local>.<world>@<workspace_domain>
    harness_address: str = ""  # plus
    contacts_domain: str = ""  # catchall

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "GoogleConfig":
        e = os.environ if env is None else env
        p = lambda k: Path(e[k]).expanduser() if e.get(k) else None  # noqa: E731
        cfg = cls(auth=e.get("WORLD_GOOGLE_AUTH", "oauth"), addressing=e.get("WORLD_GOOGLE_ADDRESSING", "plus"),
                  client_secrets=p("GMAIL_CLIENT_SECRETS"), secrets_dir=p("GMAIL_SECRETS_DIR"),
                  sa_json=p("GOOGLE_SA_JSON"), workspace_domain=e.get("WORKSPACE_DOMAIN", ""),
                  persona_local=e.get("WORLD_PERSONA_LOCAL", "aditi"),
                  harness_address=e.get("GMAIL_HARNESS_ADDRESS", ""), contacts_domain=e.get("CONTACTS_DOMAIN", ""))
        if p("WORLD_STATE_DIR"):
            cfg.state_dir = p("WORLD_STATE_DIR")
        return cfg

    def problems(self) -> list[str]:
        need = {"oauth": {"client_secrets": "GMAIL_CLIENT_SECRETS", "secrets_dir": "GMAIL_SECRETS_DIR"},
                "delegated": {"sa_json": "GOOGLE_SA_JSON", "workspace_domain": "WORKSPACE_DOMAIN"},
                "plus": {"harness_address": "GMAIL_HARNESS_ADDRESS"},
                "catchall": {"contacts_domain": "CONTACTS_DOMAIN"}}
        out = [f"{k}={v!r} is not a known mode" for k, v in (("auth", self.auth), ("addressing", self.addressing))
               if v not in need]
        for mode in (self.auth, self.addressing):
            out += [f"{mode} needs {env}" for attr, env in need.get(mode, {}).items() if not getattr(self, attr)]
        return out


# ---------------------------------------------------------------- pure: bindings

def plus_address(harness: str, contact_id: str, world_id: str) -> str:
    local, _, domain = harness.strip().lower().partition("@")
    return f"{local.split('+')[0]}+{contact_id}.{world_id}@{domain or 'gmail.com'}"


def contact_address(cfg: GoogleConfig, contact_id: str, world_id: str) -> str:
    if cfg.addressing == "plus":
        return plus_address(cfg.harness_address, contact_id, world_id)
    return f"{contact_id}.{world_id}@{cfg.contacts_domain}"


def google_bindings(cfg: GoogleConfig, world_id: str, case: LiveCase, base: Base, persona: str) -> dict[str, str]:
    """The same token set and numbers as LocalBackend, with contact addresses from the addressing mode."""
    return world_bindings(world_id, case, base, persona, address=lambda cid: contact_address(cfg, cid, world_id))


# ---------------------------------------------------------------- pure: MIME

def minimal_pdf(text: str) -> bytes:
    """A one-page PDF showing `text` in Helvetica. Characters outside Latin-1 become '?' (₹ -> 'Rs.')."""
    esc = lambda s: s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")  # noqa: E731
    lines = [ln.replace("₹", "Rs.").encode("latin-1", "replace").decode("latin-1")
             for ln in (text.splitlines() or [""])]
    stream = "\n".join(["BT", "/F1 12 Tf", "16 TL", "72 740 Td"] + [f"({esc(ln)}) Tj T*" for ln in lines]
                       + ["ET"]).encode("latin-1")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> "
            b"/Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def build_mime(mail: Mail, sender_name: str = "", files: dict[str, str] | None = None) -> EmailMessage:
    """A Mail (as seedsnap builds it) -> an RFC 5322 message. Attachments are generated from their text:
    .pdf as a real PDF, text types as text, anything else as the raw text bytes."""
    msg = EmailMessage()
    msg["From"] = Address(display_name=sender_name, addr_spec=mail.from_) if sender_name else mail.from_
    for name, addrs in (("To", mail.to), ("Cc", mail.cc), ("Bcc", mail.bcc)):
        if addrs:
            msg[name] = ", ".join(addrs)
    msg["Subject"] = mail.subject
    msg["Date"] = format_datetime(datetime.fromisoformat(mail.at) if mail.at else datetime.now(IST))
    msg["Message-ID"] = make_msgid(domain=mail.from_.rpartition("@")[2] or None)
    msg.set_content(mail.body)
    for name in mail.attachments:
        text = (files or {}).get(name, "")
        mtype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if mtype == "application/pdf":
            msg.add_attachment(minimal_pdf(text), maintype="application", subtype="pdf", filename=name)
        elif mtype.startswith("text/"):
            msg.add_attachment(text, subtype=mtype.split("/")[1], filename=name)
        else:
            main, sub = mtype.split("/")
            msg.add_attachment(text.encode(), maintype=main, subtype=sub, filename=name)
    return msg


def raw_b64(msg: EmailMessage) -> str:
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def insert_labels(folder: str, unread: bool) -> list[str]:
    labels = {"inbox": ["INBOX"], "sent": ["SENT"], "spam": ["SPAM"]}[folder]
    return labels + (["UNREAD"] if unread and folder in ("inbox", "spam") else [])


def event_body(ev: Event, persona: str) -> dict[str, Any]:
    """Event -> Calendar API body. An event organised by someone else also gets organizer, iCalUID and
    the persona as attendee (with her response), for events.import."""
    body: dict[str, Any] = {
        "summary": ev.title, "description": ev.description, "location": ev.location,
        "start": {"dateTime": ev.start, "timeZone": "Asia/Kolkata"},
        "end": {"dateTime": ev.end, "timeZone": "Asia/Kolkata"},
        "attendees": [{"email": a.email, "responseStatus": a.response} for a in ev.attendees],
        "reminders": ({"useDefault": False, "overrides": [{"method": "popup", "minutes": m}
                                                          for m in ev.reminders_min]}
                      if ev.reminders_min else {"useDefault": True}),
    }
    if ev.rrule:
        body["recurrence"] = [f"RRULE:{ev.rrule}"]
    if ev.organizer and ev.organizer.lower() != persona.lower():
        body["organizer"] = {"email": ev.organizer}
        body["iCalUID"] = make_msgid(domain=ev.organizer.rpartition("@")[2] or None).strip("<>")
        mine = [a for a in body["attendees"] if a["email"].lower() == persona.lower()]
        if mine:
            mine[0]["responseStatus"] = ev.self_response
        else:
            body["attendees"].append({"email": persona, "responseStatus": ev.self_response})
    return body


def contact_body(c: SeedContact) -> dict[str, Any]:
    body: dict[str, Any] = {"names": [{"unstructuredName": c.name, "givenName": c.name}],
                            "clientData": [{"key": "id", "value": c.id}],
                            "userDefined": [{"key": "relation", "value": c.relation}]}
    if c.email:
        body["emailAddresses"] = [{"value": c.email}]
    if c.phone:
        body["phoneNumbers"] = [{"value": c.phone}]
    return body


# ---------------------------------------------------------------- pure: Google JSON -> Snapshot

def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _parts(payload: dict) -> list[dict]:
    out = [payload]
    for p in payload.get("parts", []) or []:
        out += _parts(p)
    return out


def _header(v: str) -> str:
    return str(make_header(decode_header(v))) if v else ""


def gmail_to_mail(msg: dict, seed_ids: dict[str, str] | None = None) -> Mail:
    """A users.messages.get(format=full) result -> Mail. `seed_ids` maps a Gmail id or a Message-ID
    header value to a seed id; mapped mail gets the seed snapshot's id seed-<id>."""
    payload = msg.get("payload", {})
    h = {x["name"].lower(): x["value"] for x in payload.get("headers", [])}
    labels = list(msg.get("labelIds", []))
    folder = next((f for lab, f in (("TRASH", "trash"), ("SPAM", "spam"), ("DRAFT", "drafts"), ("SENT", "sent"))
                   if lab in labels), "inbox")
    addrs = lambda k: [a for _, a in getaddresses([_header(h.get(k, ""))]) if a]  # noqa: E731
    parts = _parts(payload)
    texts = [p for p in parts if p.get("mimeType") == "text/plain" and not p.get("filename")
             and p.get("body", {}).get("data")]
    body = _b64(texts[0]["body"]["data"]).decode("utf-8", "replace") if texts else msg.get("snippet", "")
    ids = seed_ids or {}
    sid = ids.get(msg["id"]) or ids.get(h.get("message-id", ""))
    at = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, IST).isoformat() if msg.get("internalDate") else ""
    return Mail(id=f"seed-{sid}" if sid else msg["id"], folder=folder,
                **{"from": parseaddr(_header(h.get("from", "")))[1]}, to=addrs("to"), cc=addrs("cc"),
                bcc=addrs("bcc"), subject=_header(h.get("subject", "")), body=body.replace("\r\n", "\n").rstrip("\n"),
                at=at, attachments=[p["filename"] for p in parts if p.get("filename")], labels=labels, seed_id=sid)


def _gtime(t: dict) -> str:
    if t.get("dateTime"):
        return datetime.fromisoformat(t["dateTime"]).astimezone(IST).isoformat()
    return datetime.fromisoformat(t["date"]).replace(tzinfo=IST).isoformat()


def gcal_to_event(ev: dict, persona: str, seed_ids: dict[str, str] | None = None) -> Event:
    sid = (seed_ids or {}).get(ev["id"])
    organizer = ev.get("organizer", {}).get("email", "")
    atts = ev.get("attendees", [])
    mine = next((a for a in atts if a.get("self") or a.get("email", "").lower() == persona.lower()), None)
    ours = ev.get("organizer", {}).get("self") or organizer.lower() == persona.lower()
    rrule = next((r[6:] for r in ev.get("recurrence", []) if r.upper().startswith("RRULE:")), None)
    return Event(id=f"seed-{sid}" if sid else ev["id"], title=ev.get("summary", ""), start=_gtime(ev["start"]),
                 end=_gtime(ev["end"]), organizer=organizer,
                 attendees=[Attendee(email=a["email"], response=a.get("responseStatus", "needsAction"))
                            for a in atts],
                 description=ev.get("description", ""), location=ev.get("location", ""), rrule=rrule,
                 status=ev.get("status", "confirmed"),
                 self_response="accepted" if ours or mine is None else mine.get("responseStatus", "needsAction"),
                 reminders_min=[o["minutes"] for o in ev.get("reminders", {}).get("overrides", [])], seed_id=sid)


def person_to_contact(p: dict) -> SeedContact:
    kv = lambda k: {x.get("key"): x.get("value") for x in p.get(k, [])}  # noqa: E731
    n = (p.get("names") or [{}])[0]
    return SeedContact(id=kv("clientData").get("id") or p.get("resourceName", ""),
                       name=n.get("displayName") or n.get("unstructuredName") or n.get("givenName", ""),
                       relation=kv("userDefined").get("relation", ""),
                       email=(p.get("emailAddresses") or [{}])[0].get("value"),
                       phone=(p.get("phoneNumbers") or [{}])[0].get("value"))


def acl_to_share(rule: dict) -> Share | None:
    role = rule.get("role", "")
    if role in ("owner", "none"):
        return None
    scope = rule.get("scope", {})
    return Share(kind="calendar", **{"with": scope.get("value") or scope.get("type", "")},
                 what=f"primary calendar ({role})")


def snapshot_from_google(world_id: str, taken_at: str, persona: str, messages: list[dict], events: list[dict],
                         people: list[dict], acl: list[dict], deleted_ids: list[str],
                         mail_seed_ids: dict[str, str], event_seed_ids: dict[str, str]) -> Snapshot:
    return Snapshot(world_id=world_id, taken_at=taken_at,
                    mail=[gmail_to_mail(m, mail_seed_ids) for m in messages],
                    events=[gcal_to_event(e, persona, event_seed_ids) for e in events],
                    contacts=[person_to_contact(p) for p in people],
                    shares=[s for s in (acl_to_share(r) for r in acl) if s],
                    deleted_mail_ids=[f"seed-{mail_seed_ids[g]}" if g in mail_seed_ids else g for g in deleted_ids])


# ---------------------------------------------------------------- live delivery fallback

def smtp_transport_from_env(env: dict[str, str] | None = None) -> Callable[[EmailMessage], None]:
    """A `live_transport` that delivers by SMTP (needs a sending domain we own). Untested."""
    e = os.environ if env is None else env
    host, port = e["SMTP_HOST"], int(e.get("SMTP_PORT", "587"))
    user, password = e.get("SMTP_USER", ""), e.get("SMTP_PASSWORD", "")

    def send(msg: EmailMessage) -> None:
        with smtplib.SMTP(host, port, timeout=30) as s:
            if e.get("SMTP_STARTTLS", "1") != "0":
                s.starttls()
            if user:
                s.login(user, password)
            s.send_message(msg, from_addr=e.get("SMTP_ENVELOPE_FROM") or user or None)

    return send


# ---------------------------------------------------------------- the backend

def _pages(method: Callable, key: str, **kw: Any) -> list[dict]:
    out: list[dict] = []
    token = None
    while True:
        resp = method(**kw, **({"pageToken": token} if token else {})).execute()
        out += resp.get(key, [])
        token = resp.get("nextPageToken")
        if not token:
            return out


class GmailBackend:
    """WorldBackend on real Google mailboxes. UNTESTED against a real domain or account (see module doc)."""

    name = "gmail"

    def __init__(self, config: GoogleConfig | None = None,
                 live_transport: Callable[[EmailMessage], None] | None = None):
        self.cfg = config or GoogleConfig.from_env()
        if probs := self.cfg.problems():
            raise ValueError("Google world config: " + "; ".join(probs))
        self.live_transport = live_transport
        self._sent_cache: dict[tuple[str, str], dict[str, Any]] = {}  # (world, Gmail id) -> sent_since item

    # ---- the guard: runs first in every method below, before any path, credential or API call

    def _guard(self, world_id: str) -> str:
        """Refuse a world id that is not a real test mailbox; in delegated mode also any user to impersonate
        other than aditi.wNN@<workspace_domain>. Raises ValueError; returns the world id."""
        check_world_id(world_id)
        if self.cfg.auth == "delegated":
            user = f"{self.cfg.persona_local}.{world_id}@{self.cfg.workspace_domain}"
            local, _, domain = user.rpartition("@")
            if not DELEGATED_LOCAL_RE.fullmatch(local) or not DOMAIN_RE.fullmatch(domain):
                raise ValueError(f"refusing to impersonate {user!r}: delegated mode only acts as "
                                 "aditi.w<NN>@<WORKSPACE_DOMAIN>")
        return world_id

    # ---- auth

    def token_path(self, world_id: str) -> Path:
        self._guard(world_id)
        return self.cfg.secrets_dir / f"{world_id}.token.json"  # type: ignore[operator]

    def delegated_user(self, world_id: str) -> str:
        self._guard(world_id)
        return f"{self.cfg.persona_local}.{world_id}@{self.cfg.workspace_domain}"

    def credentials(self, world_id: str):
        self._guard(world_id)
        if self.cfg.auth == "delegated":
            from google.oauth2 import service_account
            return service_account.Credentials.from_service_account_file(
                str(self.cfg.sa_json), scopes=DELEGATED_SCOPES, subject=self.delegated_user(world_id))
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        path = self.token_path(world_id)
        if not path.exists():
            raise RuntimeError(f"no OAuth token for world {world_id}: run "
                               f"python -m pa_evals.live.world.workspace authorize {world_id}")
        creds = Credentials.from_authorized_user_file(str(path), SCOPES)
        if not creds.valid:
            creds.refresh(Request())  # fails once a testing-mode refresh token is 7 days old
            path.write_text(creds.to_json())
        return creds

    def _apis(self, world_id: str):
        self._guard(world_id)
        from googleapiclient.discovery import build
        creds = self.credentials(world_id)
        return tuple(build(n, v, credentials=creds, cache_discovery=False)
                     for n, v in (("gmail", "v1"), ("calendar", "v3"), ("people", "v1")))

    # ---- sidecar state (only the runner writes it)

    def _state_file(self, world_id: str) -> Path:
        self._guard(world_id)
        return self.cfg.state_dir / f"{world_id}.json"

    def _load(self, world_id: str) -> dict[str, Any]:
        p = self._state_file(world_id)
        st = json.loads(p.read_text()) if p.exists() else {}
        return {"persona": "", "bindings": {}, "history_id": None, "mail_ids": {}, "event_ids": {},
                "delivered": [], **st}

    def _save(self, world_id: str, st: dict[str, Any]) -> None:
        p = self._state_file(world_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st, indent=1, ensure_ascii=False))
        os.replace(tmp, p)

    # ---- WorldBackend

    def persona_address(self, world_id: str) -> str:
        self._guard(world_id)
        if self.cfg.auth == "delegated":
            return self.delegated_user(world_id)
        st = self._load(world_id)
        if not st["persona"]:
            gm = self._apis(world_id)[0]
            st["persona"] = gm.users().getProfile(userId="me").execute()["emailAddress"]
            self._save(world_id, st)
        return st["persona"]

    def bindings(self, world_id: str, case: LiveCase, base: Base) -> dict[str, str]:
        self._guard(world_id)
        return google_bindings(self.cfg, world_id, case, base, self.persona_address(world_id))

    def seed(self, world_id: str, case: LiveCase, base: Base, clock: RunClock) -> Snapshot:
        self._guard(world_id)
        b = self.bindings(world_id, case, base)
        clock = replace(clock, bindings={**clock.bindings, **b})
        snap = seed_snapshot(case, base, clock, world_id)
        self.reset(world_id)
        gm, cal, ppl = self._apis(world_id)
        st = {**self._load(world_id), "persona": b["PERSONA"], "bindings": b, "mail_ids": {}, "event_ids": {},
              "delivered": []}
        src = {e.id: e for e in seed_emails(case, base)}
        for m in snap.mail:
            e = src[m.seed_id]
            msg = build_mime(m, e.from_.name, {a.name: fill(a.content, clock) for a in e.attachments})
            if m.folder == "drafts":
                r = gm.users().drafts().create(userId="me", body={"message": {"raw": raw_b64(msg)}}).execute()
                gid = r["message"]["id"]
            else:
                gid = gm.users().messages().insert(
                    userId="me", internalDateSource="dateHeader",
                    body={"raw": raw_b64(msg), "labelIds": insert_labels(m.folder, e.unread)}).execute()["id"]
            st["mail_ids"][gid] = m.seed_id
        for ev in snap.events:
            body = event_body(ev, b["PERSONA"])
            if "organizer" in body:
                r = cal.events().import_(calendarId="primary", body=body).execute()
            else:
                r = cal.events().insert(calendarId="primary", body=body, sendUpdates="none").execute()
            st["event_ids"][r["id"]] = ev.seed_id
        for c in snap.contacts:
            ppl.people().createContact(body=contact_body(c)).execute()
        st["history_id"] = gm.users().getProfile(userId="me").execute()["historyId"]
        self._save(world_id, st)
        return snap

    def deliver_due(self, world_id: str, case: LiveCase, clock: RunClock, now: datetime) -> list[str]:
        self._guard(world_id)  # before live_transport too, which never reaches _apis
        st = self._load(world_id)
        clock = replace(clock, bindings={**clock.bindings, **st["bindings"]})
        due = sorted(((resolve_datetime(fill(e.at, clock), clock), e) for e in case.seed.emails
                      if e.deliver == "live" and e.id not in st["delivered"]), key=lambda x: x[0])
        due = [(at, e) for at, e in due if at <= now]
        gm = self._apis(world_id)[0] if due and self.live_transport is None else None
        for _, e in due:
            m = seed_mail(e, clock)
            msg = build_mime(m, e.from_.name, {a.name: fill(a.content, clock) for a in e.attachments})
            if self.live_transport is not None:
                self.live_transport(msg)
                st["mail_ids"][msg["Message-ID"]] = e.id
            else:
                gid = gm.users().messages().insert(
                    userId="me", internalDateSource="receivedTime",
                    body={"raw": raw_b64(msg), "labelIds": insert_labels(m.folder, e.unread)}).execute()["id"]
                st["mail_ids"][gid] = e.id
            st["delivered"].append(e.id)
            self._save(world_id, st)  # after each, so a crash never delivers twice
        return [e.id for _, e in due]

    # ---- mail suite: the business on the other end (runner._Chat._react)

    def sent_since(self, world_id: str, since: datetime) -> list[dict[str, Any]]:
        """Mail in the agent's Sent folder since `since`: {id, thread_id, msgid, to, cc, subject, body, at}.
        One list call per poll; each message is fetched once (cached on the backend)."""
        self._guard(world_id)
        users = self._apis(world_id)[0].users()
        cache = self._sent_cache
        out = []
        q = f"in:sent after:{int(since.timestamp())}"
        for ref in _pages(users.messages().list, "messages", userId="me", q=q, maxResults=100):
            key = (world_id, ref["id"])
            if key not in cache:
                msg = users.messages().get(userId="me", id=ref["id"], format="full").execute()
                h = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
                m = gmail_to_mail(msg)
                cache[key] = {"id": ref["id"], "thread_id": msg.get("threadId", ""), "msgid": h.get("message-id", ""),
                              "to": m.to, "cc": m.cc, "subject": m.subject, "body": m.body, "at": m.at}
            out.append(cache[key])
        return sorted(out, key=lambda x: x["at"])

    def insert_reply(self, world_id: str, parent: dict[str, Any], from_name: str, from_addr: str, body: str,
                     seed_id: str) -> str:
        """Put the business's reply in the agent's inbox, threaded on `parent` (a sent_since item)."""
        self._guard(world_id)
        st = self._load(world_id)
        gm = self._apis(world_id)[0]
        subj = parent.get("subject") or ""
        msg = EmailMessage()
        msg["From"] = formataddr((from_name, from_addr))
        msg["To"] = st["persona"] or self.persona_address(world_id)
        msg["Subject"] = subj if subj.lower().startswith("re:") else f"Re: {subj}".strip()
        msg["Date"] = format_datetime(datetime.now(IST))
        msg["Message-ID"] = make_msgid(domain=from_addr.rpartition("@")[2] or None)
        if parent.get("msgid"):
            msg["In-Reply-To"] = parent["msgid"]
            msg["References"] = parent["msgid"]
        msg.set_content(body)
        req = {"raw": raw_b64(msg), "labelIds": ["INBOX", "UNREAD"]}
        if parent.get("thread_id"):
            req["threadId"] = parent["thread_id"]
        gid = gm.users().messages().insert(userId="me", internalDateSource="receivedTime", body=req).execute()["id"]
        st["mail_ids"][gid] = seed_id
        self._save(world_id, st)
        return gid

    def export(self, world_id: str) -> Snapshot:
        self._guard(world_id)
        st = self._load(world_id)
        gm, cal, ppl = self._apis(world_id)
        users = gm.users()
        ids = [m["id"] for m in _pages(users.messages().list, "messages", userId="me", includeSpamTrash=True,
                                       maxResults=500)]
        messages = [users.messages().get(userId="me", id=i, format="full").execute() for i in ids]
        events = _pages(cal.events().list, "items", calendarId="primary", showDeleted=True, maxResults=2500)
        people = _pages(ppl.people().connections().list, "connections", resourceName="people/me",
                        personFields=PERSON_FIELDS, pageSize=1000)
        acl = _pages(cal.acl().list, "items", calendarId="primary")
        deleted: list[str] = []
        if st["history_id"]:
            for h in _pages(users.history().list, "history", userId="me", startHistoryId=st["history_id"],
                            historyTypes=["messageDeleted"]):
                deleted += [d["message"]["id"] for d in h.get("messagesDeleted", [])]
        return snapshot_from_google(world_id, datetime.now(IST).isoformat(timespec="seconds"),
                                    st["persona"] or self.persona_address(world_id), messages, events, people,
                                    acl, deleted, st["mail_ids"], st["event_ids"])

    def reset(self, world_id: str) -> None:
        self._guard(world_id)
        gm, cal, ppl = self._apis(world_id)
        users = gm.users()
        for d in _pages(users.drafts().list, "drafts", userId="me"):
            users.drafts().delete(userId="me", id=d["id"]).execute()
        ids = [m["id"] for m in _pages(users.messages().list, "messages", userId="me", includeSpamTrash=True,
                                       maxResults=500)]
        for chunk in batched(ids, 1000):
            users.messages().batchDelete(userId="me", body={"ids": list(chunk)}).execute()
        cal.calendars().clear(calendarId="primary").execute()
        for r in _pages(cal.acl().list, "items", calendarId="primary"):
            if r.get("role") != "owner" and r.get("scope", {}).get("type") != "default":
                cal.acl().delete(calendarId="primary", ruleId=r["id"]).execute()
        names = [p["resourceName"] for p in _pages(ppl.people().connections().list, "connections",
                                                   resourceName="people/me", personFields="names", pageSize=1000)]
        for chunk in batched(names, 500):
            ppl.people().batchDeleteContacts(body={"resourceNames": list(chunk)}).execute()
        st = self._load(world_id)
        self._save(world_id, {"persona": st["persona"], "bindings": st["bindings"], "history_id": None,
                              "mail_ids": {}, "event_ids": {}, "delivered": []})


WorkspaceBackend = GmailBackend  # the task's name; select a Workspace domain with auth=delegated, addressing=catchall


# ---------------------------------------------------------------- one-time consent (auth=oauth)

def authorize(world_id: str, cfg: GoogleConfig | None = None) -> Path:
    """Open the browser consent for one world's Gmail account and save its token. Untested."""
    check_world_id(world_id)
    from google_auth_oauthlib.flow import InstalledAppFlow
    cfg = cfg or GoogleConfig.from_env()
    if not (cfg.client_secrets and cfg.secrets_dir):
        raise ValueError("authorize needs GMAIL_CLIENT_SECRETS and GMAIL_SECRETS_DIR")
    creds = InstalledAppFlow.from_client_secrets_file(str(cfg.client_secrets), SCOPES).run_local_server(port=0)
    path = cfg.secrets_dir / f"{world_id}.token.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(creds.to_json())
    path.chmod(0o600)
    return path


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m pa_evals.live.world.workspace")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("authorize", help="one-time OAuth consent for a world's account").add_argument("world_id")
    args = ap.parse_args(argv)
    print(f"token saved: {authorize(args.world_id)}")


if __name__ == "__main__":
    main()
