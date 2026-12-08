"""Confirmed release calendars: prefer local dates, otherwise assume worldwide."""

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
from uuid import UUID, uuid5
from urllib.parse import quote

from .state import AppError

DEFAULT_CALENDAR = Path(__file__).resolve().parent.parent / "data" / "calendar.json"


def validate_calendar(value):
    try:
        if (type(value["schema_version"]) is not int or value["schema_version"] != 1
                or str(UUID(value["id"])) != value["id"]
                or not re.fullmatch(r"[A-Z]{2}", value["region"])):
            raise ValueError
        return {"schema_version": 1, "id": value["id"], "region": value["region"]}
    except (KeyError, TypeError, ValueError, AttributeError):
        raise AppError("Invalid calendar configuration; use a stable UUID and a two-letter region such as GB.") from None


def load_calendar(path=DEFAULT_CALENDAR):
    try:
        return validate_calendar(json.loads(Path(path).read_text()))
    except (OSError, ValueError):
        raise AppError("Unable to read the calendar configuration; the previous export was preserved.") from None


def calendar_filename(config):
    return validate_calendar(config)["id"] + ".ics"


def region_label(config):
    return "UK" if config["region"] == "GB" else config["region"]


def escape(value):
    value = str(value).replace("\r\n", "\n").replace("\r", "\n")
    # Other controls cannot be represented safely in an iCalendar TEXT value.
    value = "".join(c for c in value if c == "\n" or ord(c) >= 32)
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    """Fold at 75 UTF-8 octets, including the continuation's leading space."""
    lines, current, size = [], "", 0
    for character in line:
        length = len(character.encode("utf-8"))
        if size + length > 75:
            lines.append(current)
            current, size = " ", 1
        current += character
        size += length
    lines.append(current)
    return "\r\n".join(lines)


def render_calendar(report, statuses, config, *, today=None, now=None):
    config = validate_calendar(config)
    today = today or date.today()
    now = now or datetime.now(timezone.utc)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidates = {}
    for show in report["shows"]:
        identifier = str(show["ids"]["trakt"])
        for fact in (statuses or {}).get(identifier, {}).get("facts", []):
            if fact["kind"] != "release" or fact["confidence"] != "confirmed":
                continue
            release = fact["release"]
            if release["precision"] != "day":
                continue
            schedules = release.get("schedules", [])
            if not schedules:
                # A confirmed exact release date is useful even before an
                # episode breakdown or explicit local schedule is available.
                schedules = [{"region": None, "drops": [{"date": release["value"], "episodes": []}]}]
            for schedule in schedules:
                local = schedule["region"] == config["region"]
                announced_region = schedule["region"] or release["region"]
                for drop in schedule["drops"]:
                    episodes = tuple(drop["episodes"])
                    key = (identifier, fact["season"], episodes)
                    candidates.setdefault(key, []).append((local, fact, show["title"], drop, announced_region))

    events = []
    # Local evidence outranks a worldwide assumption, even when the foreign
    # announcement was checked more recently. Freshness breaks ties within scope.
    ranks = {key: max((local, fact["checked_on"]) for local, fact, _, _, _ in choices)
             for key, choices in candidates.items()}
    episode_groups = {}
    for key in candidates:
        identifier, season, episodes = key
        # A season release with unknown episode numbers also competes with an
        # explicit first-episode batch, avoiding two premiere entries.
        for episode in episodes or (1,):
            episode_groups.setdefault((identifier, season, episode), set()).add(key)
    for (identifier, season, episodes), choices in candidates.items():
        rank = ranks[(identifier, season, episodes)]
        # Different batches containing the same episode cannot both be emitted.
        # Prefer a newer grouping; omit equally recent incompatible groupings.
        overlaps = set().union(*(episode_groups[(identifier, season, e)] for e in episodes or (1,)))
        overlaps.discard((identifier, season, episodes))
        if any(ranks[key] >= rank for key in overlaps):
            continue
        choices = [choice for choice in choices if (choice[0], choice[1]["checked_on"]) == rank]
        # Equally recent contradictory dates are not a solid expectation.
        if len({drop["date"] for _, _, _, drop, _ in choices}) != 1:
            continue
        local, fact, title, drop, announced_region = choices[0]
        if date.fromisoformat(drop["date"]) < today or drop["date"] == date.max.isoformat():
            continue
        episode_key = ",".join(map(str, episodes)) if episodes else "season-release"
        uid = uuid5(UUID(config["id"]), f"trakt:{identifier}:season:{season}:{episode_key}")
        if episodes:
            episode_label = " / ".join(f"E{episode:02d}" for episode in episodes)
            summary = f"{title} — S{season:02d}{episode_label}"
        else:
            summary = f"{title} — season {season} release"
        regional_note = (f"Release region: {region_label(config)} (explicitly confirmed)." if local else
                         f"Calendar assumption: this confirmed date is treated as worldwide; no separate "
                         f"{region_label(config)} date is available. Announced region: {announced_region}.")
        description = "\n".join([
            fact["headline"], fact["detail"],
            regional_note, "All-day entry; no release time is inferred.",
            f"Evidence checked: {fact['checked_on']}",
            "Sources:", *[f"{s['name']}: {s['url']}" for s in fact["sources"]],
        ])
        start = date.fromisoformat(drop["date"])
        events.append((start, str(uid), [
            "BEGIN:VEVENT", f"UID:{uid}@myshows", f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
            f"DTEND;VALUE=DATE:{start + timedelta(days=1):%Y%m%d}",
            "SUMMARY:" + escape(summary), "DESCRIPTION:" + escape(description),
            "URL:" + quote(fact["sources"][0]["url"], safe=":/?#[]@!$&'()*+,;=%-._~"), "STATUS:CONFIRMED",
            "TRANSP:TRANSPARENT", "END:VEVENT",
        ]))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//My Shows//Episode releases//EN",
             "CALSCALE:GREGORIAN", "X-WR-CALNAME:" + escape(f"My Shows ({region_label(config)})")]
    for _, _, event in sorted(events):
        lines.extend(event)
    lines.append("END:VCALENDAR")
    return ("\r\n".join(fold(line) for line in lines) + "\r\n").encode("utf-8")
