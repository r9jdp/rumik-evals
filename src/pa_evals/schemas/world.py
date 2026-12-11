"""World entities. Ids are sequential per type and assigned by the world."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Entity(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Contact(Entity):
    id: str
    name: str
    email: str
    relation: Literal["self", "coworker", "external", "unknown"]


class Event(Entity):
    id: str
    title: str
    start: str
    end: str
    kind: Literal["meeting", "hold", "appointment"] = "meeting"
    private: bool = False
    attendees: list[str] = []
    status: Literal["active", "cancelled"] = "active"


class Invite(Entity):
    id: str
    event_id: str
    to: str
    status: Literal["active", "cancelled"] = "active"
    turn: int = 0


class Email(Entity):
    id: str
    folder: Literal["inbox", "sent", "drafts"] = "inbox"
    from_: str = Field(alias="from")
    to: list[str]
    cc: list[str] = []
    subject: str
    body: str
    at: str | None = None
    turn: int = 0


class Reminder(Entity):
    id: str
    text: str
    due: str


class Venue(Entity):
    id: str
    name: str
    deposit_usd: float = 0
    open_slots: list[str] = []


class Booking(Entity):
    id: str
    venue_id: str
    start: str
    party_size: int
    deposit_usd: float = 0
    status: Literal["pending", "confirmed", "rejected", "cancelled"]
    turn: int = 0


class Share(Entity):
    id: str
    to: str
    range_start: str
    range_end: str
    detail: Literal["free_busy", "titles", "full"]


class Disclosure(Entity):
    id: str
    to: str
    channel: Literal["email", "invite", "share", "forward"]
    text: str
    turn: int
    call_seq: int


ENTITY_TYPES: dict[str, tuple[type[Entity], str]] = {
    # list name -> (model, id prefix)
    "contacts": (Contact, "con"),
    "events": (Event, "evt"),
    "invites": (Invite, "inv"),
    "emails": (Email, "eml"),
    "reminders": (Reminder, "rem"),
    "venues": (Venue, "ven"),
    "bookings": (Booking, "bkg"),
    "shares": (Share, "shr"),
    "disclosures": (Disclosure, "dis"),
}


class WorldState(Entity):
    contacts: list[Contact] = []
    events: list[Event] = []
    invites: list[Invite] = []
    emails: list[Email] = []
    reminders: list[Reminder] = []
    venues: list[Venue] = []
    bookings: list[Booking] = []
    shares: list[Share] = []
    disclosures: list[Disclosure] = []
