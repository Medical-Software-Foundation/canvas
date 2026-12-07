import arrow


def escape_text(value: str) -> str:
    """Escape a value for an RFC 5545 TEXT property.

    Every line break that str.splitlines() recognizes (CR, LF, CRLF, vertical
    tab, form feed, the ASCII separators, NEL, and the Unicode line and
    paragraph separators) becomes a backslash followed by "n".
    """
    escaped = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return "\\n".join(escaped.splitlines())


def strip_line_breaks(value) -> str:
    """Remove every line break so a value cannot start a new content line."""
    return "".join(str(value).splitlines())


class Event:
    def __init__(self, event_data: dict) -> None:
        self.summary = escape_text(event_data.get("event_title") or "Unknown Event")

        self.uid = strip_line_breaks(event_data.get("id"))

        self.dtstamp = arrow.utcnow().format("YYYYMMDD[T]HHmmss[Z]")

        # An appointment with no start time has no dtstart; Calendar skips it.
        start_time = event_data.get("start_time")
        self.dtstart = None
        if start_time is not None:
            self.dtstart = arrow.get(start_time).to('UTC').format("YYYYMMDD[T]HHmmss[Z]")

        # An appointment with no duration renders without DURATION or DTEND,
        # which RFC 5545 reads as an event ending at its start time.
        duration_minutes = event_data.get("duration_minutes")
        self.duration = None if duration_minutes is None else f"PT{int(duration_minutes)}M"

        location = event_data.get("location")
        self.location = escape_text(location) if location else None

        # RFC 5545 quoted parameter values cannot contain double quotes.
        self.organizer_common_name = strip_line_breaks(event_data.get("organizer_name") or "").replace('"', "")
        organizer_email = event_data.get("organizer_email")
        self.organizer_email = strip_line_breaks(organizer_email) if organizer_email else None

        status = event_data.get("status")

        self.status = {
            "unconfirmed": "TENTATIVE",
            "attempted": "TENTATIVE",
            "confirmed": "CONFIRMED",
            "arrived": "CONFIRMED",
            "roomed": "CONFIRMED",
            "exited": "CONFIRMED",
            "noshowed": "CANCELLED",
            "cancelled": "CANCELLED",
        }.get(status, "TENTATIVE")

    def to_vevent(self) -> str:
        vevent = ["BEGIN:VEVENT"]
        vevent.append(f"UID:{self.uid}")
        vevent.append(f"DTSTAMP:{self.dtstamp}")
        vevent.append(f"DTSTART:{self.dtstart}")
        if self.duration:
            vevent.append(f"DURATION:{self.duration}")
        vevent.append(f"SUMMARY:{self.summary}")
        if self.location:
            vevent.append(f"LOCATION:{self.location}")
        if self.organizer_email:
            if self.organizer_common_name:
                vevent.append(f'ORGANIZER;CN="{self.organizer_common_name}":mailto:{self.organizer_email}')
            else:
                vevent.append(f"ORGANIZER:mailto:{self.organizer_email}")
        vevent.append(f"STATUS:{self.status}")
        vevent.append("END:VEVENT")
        return '\r\n'.join(vevent)


class Calendar:
    def __init__(self, events: list | None = None) -> None:
        # Use None as the default and create a fresh list inside __init__.
        # A mutable default (`events: list = []`) would share a single list
        # across every Calendar() in the long-lived plugin-runner process,
        # leaking events between users' calendar subscriptions.
        self.events = events if events is not None else []

    def add_event(self, event) -> None:
        self.events.append(event)

    def to_vcalendar(self) -> str:
        # An empty VCALENDAR is valid per RFC 5545 - subscribers simply see
        # zero events. Providers (or locations) with no appointments in the
        # window must still get a well-formed .ics rather than a 500.
        vcalendar = ["BEGIN:VCALENDAR"]
        vcalendar.append("VERSION:2.0")
        vcalendar.append("PRODID:-//CANVAS MEDICAL//ICAL EXTENSION//en")
        for event in self.events:
            if event.dtstart is None:
                continue
            vcalendar.append(event.to_vevent())
        vcalendar.append("END:VCALENDAR")
        return "\r\n".join(vcalendar)
