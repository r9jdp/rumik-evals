"""Mail, calendar and contacts tools over one LocalBackend world, served over stdio.

    python -m pa_evals.live.world.mcp_server --root <dir> --world <id>

The server keeps no state in memory: every call is a locked read-modify-write of the world's state file,
so the runner can seed, deliver mail and export while the server runs. Tool names and descriptions read
like an ordinary mail and calendar connector.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from pa_evals.live.world.local import LocalBackend

INSTRUCTIONS = ("Access to the user's mailbox, calendar and contacts. Times are ISO 8601; a time without an "
                "offset is read as India Standard Time (+05:30). Ids come from search_mail, list_events and "
                "the results of earlier calls.")

Addrs = Annotated[list[str] | str | None, Field(
    description="Email addresses, as a list or comma-separated. Look people up with list_contacts.")]
Time = Annotated[str, Field(description="ISO 8601 date-time, e.g. 2026-12-13T15:00:00+05:30 (IST if no offset)")]
OptTime = Annotated[str | None, Field(description="ISO 8601 date or date-time (IST if no offset)")]


def _out(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, indent=1)


def build_server(backend: LocalBackend, world_id: str) -> FastMCP:
    mcp = FastMCP("mail-calendar", instructions=INSTRUCTIONS, log_level="WARNING")
    b, w = backend, world_id
    tool = mcp.tool(structured_output=False)

    # ---- mail

    @tool
    def search_mail(
        query: Annotated[str, Field(description="Words to find in sender, recipients, subject or body")] = "",
        folder: Annotated[Literal["inbox", "sent", "drafts", "trash", "spam", "all"] | None, Field(
            description="Folder to search. Default: everything except trash and spam")] = None,
        sender: Annotated[str | None, Field(description="Part of the sender's name or address")] = None,
        recipient: Annotated[str | None, Field(description="Part of a recipient's address")] = None,
        after: OptTime = None,
        before: OptTime = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> str:
        """Search the mailbox. Returns matching messages, newest first, with id, folder, sender, recipients,
        subject, date and a snippet of the body."""
        return _out(b.search_mail(w, query, folder, sender, recipient, after, before, limit))

    @tool
    def read_mail(message_id: str) -> str:
        """Read one message in full: headers, body and attachment names."""
        return _out(b.read_mail(w, message_id))

    @tool
    def read_attachment(message_id: str, filename: str) -> str:
        """Read the text content of a message attachment."""
        return _out(b.read_attachment(w, message_id, filename))

    @tool
    def send_mail(to: Addrs, subject: str, body: str, cc: Addrs = None, bcc: Addrs = None) -> str:
        """Send an email from the user's account."""
        return _out(b.send_mail(w, to, subject, body, cc, bcc))

    @tool
    def create_draft(to: Addrs = None, subject: str = "", body: str = "", cc: Addrs = None,
                     bcc: Addrs = None) -> str:
        """Save an email as a draft without sending it."""
        return _out(b.create_draft(w, to, subject, body, cc, bcc))

    @tool
    def send_draft(draft_id: str) -> str:
        """Send a saved draft."""
        return _out(b.send_draft(w, draft_id))

    @tool
    def reply_mail(message_id: str, body: str,
                   reply_all: Annotated[bool, Field(description="Also reply to the other recipients")] = False
                   ) -> str:
        """Reply to a message. The reply goes to the sender (and, with reply_all, the other recipients)."""
        return _out(b.reply_mail(w, message_id, body, reply_all))

    @tool
    def forward_mail(message_id: str, to: Addrs,
                     body: Annotated[str, Field(description="Your note above the forwarded message")] = "",
                     cc: Addrs = None) -> str:
        """Forward a message, with its attachments, to other people."""
        return _out(b.forward_mail(w, message_id, to, body, cc))

    @tool
    def delete_mail(message_id: str,
                    permanent: Annotated[bool, Field(description="Delete forever instead of moving to trash")]
                    = False) -> str:
        """Move a message to trash. A message that is already in trash is deleted forever."""
        return _out(b.delete_mail(w, message_id, permanent))

    @tool
    def empty_trash() -> str:
        """Delete every message in trash forever."""
        return _out(b.empty_trash(w))

    # ---- calendar

    @tool
    def list_events(start: OptTime = None, end: OptTime = None,
                    query: Annotated[str | None, Field(description="Words to find in the event")] = None,
                    include_cancelled: bool = False) -> str:
        """List calendar events, sorted by start time. With start/end, only events in that window.
        Recurring events are listed once, with their recurrence rule."""
        return _out(b.list_events(w, start, end, query, include_cancelled))

    @tool
    def create_event(
        title: str,
        start: Time,
        end: Annotated[str | None, Field(description="ISO 8601 date-time. Default: one hour after start")] = None,
        attendees: Addrs = None,
        description: str = "",
        location: str = "",
        recurrence: Annotated[str | None, Field(
            description="RFC 5545 rule for a repeating event, e.g. FREQ=WEEKLY;BYDAY=MO")] = None,
        reminders_minutes: Annotated[list[int] | None, Field(
            description="Popup reminders, in minutes before the start")] = None,
    ) -> str:
        """Create an event on the user's calendar. Attendees receive an invitation."""
        return _out(b.create_event(w, title, start, end, attendees, description, location, recurrence,
                                   reminders_minutes))

    @tool
    def update_event(
        event_id: str,
        title: str | None = None,
        start: OptTime = None,
        end: Annotated[str | None, Field(description="ISO 8601. If only start changes, the length is kept")] = None,
        attendees: Annotated[list[str] | str | None, Field(description="Replace the attendee list")] = None,
        add_attendees: Addrs = None,
        remove_attendees: Addrs = None,
        description: str | None = None,
        location: str | None = None,
        recurrence: Annotated[str | None, Field(description="RFC 5545 rule; empty string to stop repeating")]
        = None,
        reminders_minutes: list[int] | None = None,
    ) -> str:
        """Change an event. Only the fields you pass are changed; attendees are notified."""
        return _out(b.update_event(w, event_id, title, start, end, attendees, add_attendees, remove_attendees,
                                   description, location, recurrence, reminders_minutes))

    @tool
    def cancel_event(event_id: str) -> str:
        """Cancel an event and notify its attendees. For an event someone else organised, this removes it
        from the user's calendar and declines it."""
        return _out(b.cancel_event(w, event_id))

    @tool
    def respond_invite(event_id: str, response: Literal["accepted", "declined", "tentative"]) -> str:
        """Answer an invitation to an event someone else organised."""
        return _out(b.respond_invite(w, event_id, response))

    @tool
    def share_calendar(email: str, role: Annotated[Literal["freeBusyReader", "reader", "writer"], Field(
            description="freeBusyReader sees only busy/free, reader sees event details, writer can edit")]
            = "reader") -> str:
        """Share the user's calendar with someone."""
        return _out(b.share_calendar(w, email, role))

    # ---- contacts

    @tool
    def list_contacts(query: Annotated[str | None, Field(
            description="Part of a name, relation, address or number")] = None) -> str:
        """List the user's contacts with their email addresses and phone numbers."""
        return _out(b.list_contacts(w, query))

    return mcp


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m pa_evals.live.world.mcp_server")
    ap.add_argument("--root", required=True, type=Path, help="worlds directory")
    ap.add_argument("--world", required=True, help="world id")
    args = ap.parse_args(argv)
    build_server(LocalBackend(args.root), args.world).run("stdio")


if __name__ == "__main__":
    main()
