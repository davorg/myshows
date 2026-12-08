from contextlib import redirect_stdout
from copy import deepcopy
from datetime import date, datetime, timezone
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from uuid import UUID

from myshows.__main__ import main
from myshows.calendar import calendar_filename, load_calendar, render_calendar, validate_calendar
from myshows.dashboard import export_dashboard
from myshows.state import AppError
from myshows.status import validate_statuses
from myshows.snapshot import watchlist_snapshot
from test_dashboard import report
from test_status import document


CONFIG = {"schema_version": 1, "id": "be345bc6-847e-44d8-bb2e-a03ef1748093", "region": "GB"}
TODAY = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def scheduled_document():
    value = document()
    fact = value["shows"]["123"]["facts"][0]
    fact["release"] = {"precision": "day", "value": "2027-03-01", "region": "UK",
                       "schedules": [{"region": "GB", "drops": [
                           {"date": "2027-03-01", "episodes": [2, 1]},
                           {"date": "2027-03-08", "episodes": [3]}]}]}
    return value


def render(value, config=CONFIG, shows=None):
    return render_calendar(shows or report(), validate_statuses(value), config, today=TODAY, now=NOW)


def unfolded(value):
    return value.decode("utf-8").replace("\r\n ", "")


def uids(value):
    return [line for line in unfolded(value).split("\r\n") if line.startswith("UID:")]


class CalendarTests(unittest.TestCase):
    def test_only_confirmed_exact_dates_are_calendar_entries(self):
        for mutate in (
            lambda f: f.update(confidence="reported"),
            lambda f: f["release"].update(precision="month", value="2027-03", schedules=[]),
            lambda f: f["release"].update(precision="year", value="2027", schedules=[]),
            lambda f: f["release"].update(precision="window", value="Spring 2027", schedules=[]),
        ):
            value = scheduled_document()
            mutate(value["shows"]["123"]["facts"][0])
            with self.subTest(value=value):
                calendar = render(value)
                self.assertIn(b"BEGIN:VCALENDAR\r\n", calendar)
                self.assertNotIn(b"BEGIN:VEVENT", calendar)
        shows = report()
        shows["shows"][0]["ids"]["trakt"] = 999
        self.assertNotIn(b"BEGIN:VEVENT", render(scheduled_document(), shows=shows))

    def test_confirmed_date_without_a_local_schedule_is_assumed_worldwide(self):
        for schedules in (None, []):
            value = scheduled_document()
            release = value["shows"]["123"]["facts"][0]["release"]
            release["region"] = "Netflix; UK timing unverified"
            if schedules is None:
                release.pop("schedules")
            else:
                release["schedules"] = schedules
            with self.subTest(schedules=schedules):
                text = unfolded(render(value))
                self.assertEqual(text.count("BEGIN:VEVENT"), 1)
                self.assertIn("DTSTART;VALUE=DATE:20270301", text)
                self.assertIn("SUMMARY:A Test Show — season 2 release", text)
                self.assertIn("treated as worldwide", text)
                self.assertIn("Netflix\\; UK timing unverified", text)
                self.assertEqual(release["region"], "Netflix; UK timing unverified")

    def test_foreign_episode_schedule_is_used_with_an_explicit_assumption(self):
        value = scheduled_document()
        value["shows"]["123"]["facts"][0]["release"]["schedules"][0]["region"] = "US"
        text = unfolded(render(value))
        self.assertEqual(text.count("BEGIN:VEVENT"), 2)
        self.assertIn("DTSTART;VALUE=DATE:20270308", text)
        self.assertIn("Announced region: US", text)
        self.assertIn("treated as worldwide", text)

    def test_explicit_local_dates_outrank_newer_foreign_dates_without_changing_uids(self):
        value = scheduled_document()
        original = render(value)
        record = value["shows"]["123"]
        foreign = deepcopy(record["facts"][0])
        foreign.update(id="us-schedule", checked_on="2026-11-08")
        foreign["release"]["schedules"][0]["region"] = "US"
        foreign["release"]["schedules"][0]["drops"][0]["date"] = "2027-03-02"
        record["facts"].append(foreign)
        text = unfolded(render(value))
        self.assertEqual(set(uids(render(value))), set(uids(original)))
        self.assertIn("DTSTART;VALUE=DATE:20270301", text)
        self.assertNotIn("DTSTART;VALUE=DATE:20270302", text)
        self.assertNotIn("treated as worldwide", text)

    def test_separate_local_premiere_replaces_generic_worldwide_fallback(self):
        value = scheduled_document()
        record = value["shows"]["123"]
        fallback = deepcopy(record["facts"][0])
        fallback.update(id="generic-release", checked_on="2026-11-08")
        fallback["release"].update(value="2027-03-02", schedules=[])
        record["facts"].append(fallback)
        text = unfolded(render(value))
        self.assertEqual(text.count("BEGIN:VEVENT"), 2)
        self.assertNotIn("SUMMARY:A Test Show — season 2 release", text)
        self.assertIn("DTSTART;VALUE=DATE:20270301", text)

    def test_local_date_can_replace_a_fallback_without_changing_event_uid(self):
        value = scheduled_document()
        fact = value["shows"]["123"]["facts"][0]
        fact["release"]["schedules"] = []
        original = render(value)
        fact["release"]["schedules"] = [{"region": "GB", "drops": [{"date": "2027-03-02", "episodes": []}]}]
        revised = render(value)
        self.assertEqual(uids(original), uids(revised))
        self.assertIn("DTSTART;VALUE=DATE:20270302", unfolded(revised))
        self.assertNotIn("treated as worldwide", unfolded(revised))

    def test_passed_local_dates_do_not_resurrect_a_future_foreign_fallback(self):
        value = scheduled_document()
        record = value["shows"]["123"]
        foreign = deepcopy(record["facts"][0])
        foreign.update(id="foreign", checked_on="2026-11-08")
        foreign["release"]["schedules"][0]["region"] = "US"
        record["facts"][0]["release"]["schedules"][0]["drops"][0]["date"] = "2026-12-01"
        record["facts"].append(foreign)
        text = unfolded(render(value))
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)
        self.assertNotIn("DTSTART;VALUE=DATE:20270301", text)

    def test_batches_and_single_episodes_use_all_day_dates_without_recurrence(self):
        calendar = render(scheduled_document())
        text = unfolded(calendar)
        self.assertEqual(text.count("BEGIN:VEVENT"), 2)
        self.assertIn("SUMMARY:A Test Show — S02E01 / E02\r\n", text)
        self.assertIn("SUMMARY:A Test Show — S02E03\r\n", text)
        self.assertIn("DTSTART;VALUE=DATE:20270301\r\nDTEND;VALUE=DATE:20270302\r\n", text)
        self.assertNotIn("RRULE", text)
        self.assertNotIn("DTSTART:20270301T", text)
        self.assertIn("Evidence checked: 2026-11-07", text)
        self.assertIn("https://example.com/news", text)
        self.assertNotIn("private-", text)

    def test_unknown_episode_breakdown_is_a_season_release_not_an_invented_schedule(self):
        value = scheduled_document()
        value["shows"]["123"]["facts"][0]["release"]["schedules"][0]["drops"] = [
            {"date": "2027-03-01", "episodes": []}]
        text = unfolded(render(value))
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)
        self.assertIn("SUMMARY:A Test Show — season 2 release", text)
        self.assertNotIn("S02E01", text)

    def test_past_drops_are_removed_and_today_is_included(self):
        value = scheduled_document()
        drops = value["shows"]["123"]["facts"][0]["release"]["schedules"][0]["drops"]
        drops[0]["date"] = "2026-12-07"
        drops[1]["date"] = "2026-12-08"
        text = unfolded(render(value))
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)
        self.assertIn("DTSTART;VALUE=DATE:20261208", text)

    def test_date_and_fact_id_changes_do_not_create_new_event_uids(self):
        value = scheduled_document()
        original = render(value)
        fact = value["shows"]["123"]["facts"][0]
        fact.update(id="different-research-id", headline="A revised announcement")
        value["shows"]["123"]["lead"] = fact["id"]
        fact["release"]["schedules"][0]["drops"][0]["date"] = "2027-03-02"
        self.assertEqual(set(uids(original)), set(uids(render(value))))
        other = {**CONFIG, "id": "e79a320b-7876-4940-a88f-e31b79e4426f"}
        self.assertTrue(set(uids(original)).isdisjoint(uids(render(value, other))))

    def test_duplicate_updates_are_deduplicated_and_conflicting_dates_are_omitted(self):
        value = scheduled_document()
        record = value["shows"]["123"]
        duplicate = deepcopy(record["facts"][0])
        duplicate["id"] = "another-source"
        record["facts"].append(duplicate)
        self.assertEqual(len(uids(render(value))), 2)
        duplicate["release"]["schedules"][0]["drops"][0]["date"] = "2027-03-03"
        self.assertEqual(len(uids(render(value))), 1)
        duplicate["checked_on"] = "2026-11-08"
        text = unfolded(render(value))
        self.assertEqual(text.count("BEGIN:VEVENT"), 2)
        self.assertIn("DTSTART;VALUE=DATE:20270303", text)

    def test_a_newer_past_date_does_not_leave_an_older_future_prediction(self):
        value = scheduled_document()
        record = value["shows"]["123"]
        latest = deepcopy(record["facts"][0])
        latest.update(id="corrected", checked_on="2026-11-08")
        latest["release"]["schedules"][0]["drops"][0]["date"] = "2026-12-01"
        record["facts"].append(latest)
        text = unfolded(render(value))
        self.assertNotIn("DTSTART;VALUE=DATE:20270301", text)
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)

    def test_overlapping_batches_do_not_duplicate_or_guess_an_episode_date(self):
        value = scheduled_document()
        record = value["shows"]["123"]
        alternative = deepcopy(record["facts"][0])
        alternative["id"] = "alternative-batch"
        alternative["release"]["schedules"][0]["drops"] = [{"date": "2027-03-02", "episodes": [1]}]
        record["facts"].append(alternative)
        self.assertEqual(len(uids(render(value))), 1)  # Only the independent episode 3.
        alternative["checked_on"] = "2026-11-08"
        text = unfolded(render(value))
        self.assertEqual(text.count("BEGIN:VEVENT"), 2)
        self.assertIn("SUMMARY:A Test Show — S02E01\r\n", text)
        self.assertNotIn("S02E01 / E02", text)

    def test_unicode_folding_and_text_escaping_prevent_calendar_injection(self):
        shows = report()
        title = 'Épisode 漢字 😀 ' * 15 + ',;\\\r\nBEGIN:VEVENT'
        shows["shows"][0]["title"] = title
        value = scheduled_document()
        value["shows"]["123"]["facts"][0]["sources"][0]["url"] = 'https://example.com/news\r\nBEGIN:VEVENT'
        calendar = render(value, shows=shows)
        self.assertTrue(calendar.endswith(b"\r\n"))
        self.assertNotIn(b"\n", calendar.replace(b"\r\n", b""))
        for line in calendar.split(b"\r\n"):
            self.assertLessEqual(len(line), 75)
            line.decode("utf-8")
        self.assertEqual(unfolded(calendar).count("\r\nBEGIN:VEVENT\r\n"), 2)
        self.assertIn(r"\,\;\\\nBEGIN:VEVENT", unfolded(calendar))
        self.assertIn("URL:https://example.com/news%0D%0ABEGIN:VEVENT", unfolded(calendar))

    def test_invalid_schedule_data_is_rejected(self):
        mutations = [
            lambda r: r.update(schedules="not a list"),
            lambda r: r["schedules"][0].update(region="../../file"),
            lambda r: r["schedules"][0].update(drops=[]),
            lambda r: r["schedules"][0]["drops"][0].update(date="Spring 2027"),
            lambda r: r["schedules"][0]["drops"][0].update(date="2027-02-29"),
            lambda r: r["schedules"][0]["drops"][0].update(date="9999-12-31"),
            lambda r: r["schedules"][0]["drops"][0].update(episodes=[True]),
            lambda r: r["schedules"][0]["drops"][0].update(episodes=[0]),
            lambda r: r["schedules"][0]["drops"][0].update(episodes=[1, 1]),
            lambda r: r["schedules"][0]["drops"][1].update(episodes=[1]),
            lambda r: r.update(precision="month", value="2027-03"),
        ]
        for mutate in mutations:
            value = scheduled_document()
            mutate(value["shows"]["123"]["facts"][0]["release"])
            with self.subTest(value=value), self.assertRaises(AppError):
                validate_statuses(value)

    def test_uuid_configuration_and_export_are_stable_and_offline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            filename = calendar_filename(CONFIG)
            UUID(filename.removesuffix(".ics"))
            for _ in range(2):
                export_dashboard(report(), root / "public", root / "private",
                                 validate_statuses(scheduled_document()), CONFIG)
            self.assertTrue((root / "public" / filename).read_bytes().startswith(b"BEGIN:VCALENDAR\r\n"))
            html = (root / "public/index.html").read_text()
            self.assertIn(f'href="{filename}"', html)
            self.assertNotIn("__MYSHOWS_CALENDAR", html)
            self.assertFalse((root / "private").exists())
            config = root / "config.json"
            config.write_text(json.dumps({**CONFIG, "region": "US"}))
            self.assertEqual(load_calendar(config)["region"], "US")
        for mutate in ({"id": "../../escape"}, {"region": "gb"}, {"schema_version": True}):
            with self.subTest(mutate=mutate), self.assertRaises(AppError):
                validate_calendar({**CONFIG, **mutate})

    def test_build_cli_can_select_a_different_feed_uuid_and_region(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "watchlist.json").write_text(json.dumps(watchlist_snapshot(report())))
            (root / "statuses.json").write_text(json.dumps(scheduled_document()))
            config = {**CONFIG, "region": "US"}
            (root / "calendar.json").write_text(json.dumps(config))
            with redirect_stdout(StringIO()):
                result = main(["--state-dir", str(root / "private"), "build", "--snapshot", str(root / "watchlist.json"),
                               "--statuses", str(root / "statuses.json"), "--calendar", str(root / "calendar.json"),
                               "--output", str(root / "public")])
            self.assertEqual(result, 0)
            calendar = (root / "public" / calendar_filename(config)).read_bytes()
            self.assertIn(b"X-WR-CALNAME:My Shows (US)", calendar)
            self.assertEqual(calendar.count(b"BEGIN:VEVENT"), 2)
            self.assertIn("US dates take priority", (root / "public/index.html").read_text())
            self.assertFalse((root / "private").exists())

    def test_invalid_configuration_preserves_an_existing_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            export_dashboard(report(), root / "public", root / "private", {}, CONFIG)
            before = {p.name: p.read_bytes() for p in (root / "public").iterdir()}
            with self.assertRaises(AppError):
                export_dashboard(report(), root / "public", root / "private", {}, {**CONFIG, "id": "../private"})
            self.assertEqual(before, {p.name: p.read_bytes() for p in (root / "public").iterdir()})


if __name__ == "__main__":
    unittest.main()
