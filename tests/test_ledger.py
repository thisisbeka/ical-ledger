import io
import json
import unittest
from contextlib import redirect_stderr
from datetime import date
from pathlib import Path

from ledger import analyze, main, unfold, zone


def calendar(*items):
    rows = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for item in items:
        rows.extend(["BEGIN:VEVENT", item, "END:VEVENT"])
    rows.append("END:VCALENDAR")
    return "\r\n".join(rows).encode()


def event(start, end):
    return f"DTSTART:20250201T{start}00Z\nDTEND:20250201T{end}00Z"


class LedgerTests(unittest.TestCase):
    def test_demo(self):
        result = analyze(Path("examples/week.ics").read_bytes())
        self.assertEqual(result, json.loads(Path("examples/week.json").read_text()))
        self.assertNotIn("example.invalid", json.dumps(result))

    def test_half_open(self):
        summary = analyze(calendar(event("0900","1000"), event("1000","1100")))["total"]
        self.assertEqual((summary["peak"], summary["overlap_s"]), (1, 0))

    def test_three_meetings(self):
        data = calendar(event("0900","1100"), event("0930","1030"), event("0945","1015"))
        total = analyze(data)["total"]
        self.assertEqual(total["peak"], 3)
        self.assertEqual(total["overlap_s"], 3600)
        self.assertEqual(total["busy_s"], 7200)
        self.assertEqual(total["scheduled_s"], 12600)

    def test_overnight_clip(self):
        data = calendar("DTSTART:20250201T233000Z\nDURATION:PT1H")
        result = analyze(data, first=date(2025, 2, 2))
        self.assertEqual(result["total"]["busy_s"], 1800)
        self.assertEqual(result["total"]["meetings"], 1)
        self.assertEqual(list(result["days"]), ["2025-02-02"])

    def test_folded_lines_utf8(self):
        self.assertEqual(list(unfold(b"X:\xd0\r\n \x90")), ["X:А"])

    def test_skip_recurrence_by_uid(self):
        data = calendar("UID:x\n" + event("1200","1230"), "UID:x\nRECURRENCE-ID:20250201T120000Z",
                        "UID:y\nRRULE:FREQ=DAILY")
        self.assertEqual(analyze(data)["skipped"], {"recurring":3})
        with self.assertRaisesRegex(ValueError, "recurring"):
            analyze(data, strict=True)

    def test_ignored_events_and_nested_alarms(self):
        data = calendar("STATUS:CANCELLED", "TRANSP:TRANSPARENT", "DTSTART;VALUE=DATE:20250301",
                        event("0900","1000") + "\nBEGIN:VALARM\nDURATION:PT5M\nEND:VALARM")
        result = analyze(data)
        self.assertEqual(result["skipped"], {"all_day":1,"cancelled":1,"transparent":1})
        self.assertEqual(result["total"]["meetings"], 1)

    def test_invalid_time_and_component(self):
        for raw in [calendar("DTSTART;VALUE=DATE:20250229"), calendar(event("1000","0900")), calendar("DTSTART:20250101T250000Z\nDURATION:PT1H"),
                    calendar("DTSTART:20250101T100000Z\nDURATION:P2D"), b"BEGIN:VCALENDAR\nEND:BAD"]:
            with self.assertRaises(ValueError):
                analyze(raw)

    def test_repeated_uid(self):
        with self.assertRaisesRegex(ValueError, "duplicate UID"):
            analyze(calendar(*["UID:1\n" + event("1100","1200")] * 2))

    def test_local_clock_change(self):
        try:
            zone("Europe/Berlin")
        except ValueError:
            self.skipTest("requires system IANA data")
        data = calendar("DTSTART;TZID=Europe/Berlin:20250330T013000\nDTEND;TZID=Europe/Berlin:20250330T033000")
        self.assertEqual(analyze(data)["total"]["busy_s"], 3600)
        with self.assertRaisesRegex(ValueError, "nonexistent"):
            analyze(calendar("DTSTART;TZID=Europe/Berlin:20250330T023000\nDURATION:PT1H"))

    def test_cli_invalid_range(self):
        with redirect_stderr(io.StringIO()):
            result = main(["examples/week.ics","--from","2025-04-30","--through","2025-04-20"])
            self.assertEqual(result, 2)
