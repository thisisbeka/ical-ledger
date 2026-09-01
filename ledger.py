"""Summarize occupied time and overlapping meetings from an offline iCalendar export."""
import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
DAY = timedelta(days=1)
PROPERTIES = {"UID", "DTSTART", "DTEND", "DURATION", "RRULE", "EXRULE", "RDATE",
              "EXDATE", "RECURRENCE-ID", "STATUS", "TRANSP"}
RECURRENCE = {"RRULE", "EXRULE", "RDATE", "EXDATE", "RECURRENCE-ID"}


def zone(name):
    if name == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("unknown or unavailable time zone") from None


def unfold(data):
    """Unfold before decoding because folds can split multi-byte UTF-8 characters."""
    data = data.removeprefix(b"\xef\xbb\xbf")
    current = None
    for n, line in enumerate(data.splitlines(), 1):
        if line.startswith((b" ", b"\t")):
            if current is None:
                raise ValueError(f"line {n}: misplaced continuation")
            current.extend(line[1:])
        else:
            if current:
                yield current.decode("utf-8")
            current = bytearray(line)
    if current:
        yield current.decode("utf-8")


def read_events(data):
    stack, events = [], []
    calendar_count = 0
    current = None
    for line in unfold(data):
        head, colon, value = line.partition(":")
        if not colon:
            raise ValueError("invalid property")
        prop, _, params = head.partition(";")
        prop = prop.upper()
        if prop == "BEGIN":
            component = value.upper()
            if not stack:
                if component != "VCALENDAR":
                    raise ValueError("expected VCALENDAR")
                calendar_count += 1
            if component == "VEVENT":
                if stack != ["VCALENDAR"]:
                    raise ValueError("unexpected VEVENT")
                current = {}
            stack.append(component)
        elif prop == "END":
            if not stack or stack.pop() != value.upper():
                raise ValueError("mismatched END")
            if value.upper() == "VEVENT":
                events.append(current)
                current = None
        elif not stack:
            raise ValueError("property outside VCALENDAR")
        elif stack[-1] == "VEVENT" and prop in PROPERTIES:
            if prop in current and prop not in RECURRENCE:
                raise ValueError(f"repeated {prop} property")
            current[prop] = (params, value)
    if stack or calendar_count != 1:
        raise ValueError("expected one complete VCALENDAR")
    return events


def value_of(event, field):
    return event.get(field, ("", ""))[1]


def timestamp(field, default_zone):
    attrs, text = field
    opts = {}
    for token in filter(None, attrs.split(";")):
        key, sep, value = token.partition("=")
        if not sep or key.upper() in opts:
            raise ValueError("invalid date parameter")
        opts[key.upper()] = value.strip('"')
    if opts.get("VALUE", "DATE-TIME").upper() != "DATE-TIME":
        raise ValueError("expected DATE-TIME")
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z?", text):
        raise ValueError("invalid timestamp format")
    if text.endswith("Z") and "TZID" in opts:
        raise ValueError("unexpected TZID with UTC")
    try:
        naive = datetime.strptime(text.rstrip("Z"), "%Y%m%dT%H%M%S")
    except ValueError:
        raise ValueError("invalid date or time") from None
    local = UTC if text.endswith("Z") else (zone(opts["TZID"]) if "TZID" in opts else default_zone)
    result = naive.replace(tzinfo=local, fold=0).astimezone(UTC)
    if result.astimezone(local).replace(tzinfo=None) != naive:
        raise ValueError("nonexistent local time")
    return result


def duration(text):
    match = re.fullmatch(r"\+?PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", text)
    if not match or not any(match.groups()):
        raise ValueError("only PT hours, minutes and seconds are supported")
    hours, minutes, seconds = [int(n or 0) for n in match.groups()]
    return timedelta(hours=hours, minutes=minutes, seconds=seconds)


def event_interval(event, local):
    if "DTSTART" not in event:
        raise ValueError("missing DTSTART")
    start = timestamp(event["DTSTART"], local)
    if ("DTEND" in event) == ("DURATION" in event):
        raise ValueError("provide either DTEND or DURATION")
    if "DTEND" in event:
        end = timestamp(event["DTEND"], local)
    else:
        end = start + duration(value_of(event, "DURATION"))
    if end <= start or end - start > timedelta(days=366):
        raise ValueError("duration must be positive and at most 366 days")
    return start, end


def daily_parts(start, end, local):
    day = start.astimezone(local).date()
    while start < end:
        midnight = datetime.combine(day + DAY, time.min, local).astimezone(UTC)
        boundary = min(end, midnight)
        if boundary > start:
            yield day, start, boundary
            start = boundary
        day += DAY


def stats(intervals):
    points = Counter()
    total = 0
    for start, end in intervals:
        points[start] += 1
        points[end] -= 1
        total += int((end - start).total_seconds())
    prev = None
    busy = overlap = active = peak = 0
    for point in sorted(points):
        if prev is not None:
            seconds = int((point - prev).total_seconds())
            if active:
                busy += seconds
            if active > 1:
                overlap += seconds
        active += points[point]
        peak = max(peak, active)
        prev = point
    return {"scheduled_s": total, "busy_s": busy, "overlap_s": overlap, "peak": peak}


def analyze(data, zone_name="UTC", first=None, last=None, strict=False):
    if first and last and first > last:
        raise ValueError("start date must not exceed end date")
    local = zone(zone_name)
    events = read_events(data)
    recurring = {value_of(e, "UID") for e in events if RECURRENCE.intersection(e)}
    recurring.discard("")
    skipped = Counter()
    days = defaultdict(list)
    uids = set()
    count = 0
    for n, event in enumerate(events, 1):
        uid = value_of(event, "UID")
        if uid in recurring or RECURRENCE.intersection(event):
            skipped["recurring"] += 1
            continue
        if value_of(event, "STATUS").upper() == "CANCELLED":
            skipped["cancelled"] += 1
            continue
        if value_of(event, "TRANSP").upper() == "TRANSPARENT":
            skipped["transparent"] += 1
            continue
        if re.fullmatch(r"\d{8}", value_of(event, "DTSTART")):
            try:
                datetime.strptime(value_of(event, "DTSTART"), "%Y%m%d")
            except ValueError:
                raise ValueError(f"event {n}: invalid all-day date") from None
            skipped["all_day"] += 1
            continue
        if uid and uid in uids:
            raise ValueError(f"event {n}: duplicate UID")
        uids.add(uid)
        included = False
        try:
            start, end = event_interval(event, local)
            for day, left, right in daily_parts(start, end, local):
                if (first and day < first) or (last and day > last):
                    continue
                days[day].append((left, right))
                included = True
        except ValueError as exc:
            raise ValueError(f"event {n}: {exc}") from None
        if included:
            count += 1
        else:
            skipped["out_of_range"] += 1
    if strict and skipped["recurring"]:
        raise ValueError("recurring events found; supply expanded individual events")
    daily = {day.isoformat(): {"meetings": len(days[day]), **stats(days[day])} for day in sorted(days)}
    total = {key: sum(info[key] for info in daily.values())
             for key in ("scheduled_s", "busy_s", "overlap_s")}
    total["peak"] = max((info["peak"] for info in daily.values()), default=0)
    return {"zone": zone_name, "total": {"meetings": count, **total},
            "days": daily, "skipped": dict(sorted(skipped.items()))}


def clock(seconds):
    hours, remainder = divmod(seconds, 3600)
    return f"{hours:02}:{remainder // 60:02}:{remainder % 60:02}"


def table(report):
    yield f"Zone: {report['zone']}"
    yield "Date         Meetings   Scheduled       Busy    Overlap   Peak"
    for label, row in [*report["days"].items(), ("TOTAL", report["total"])]:
        yield (f"{label:<12}{row['meetings']:>9}{clock(row['scheduled_s']):>12}"
               f"{clock(row['busy_s']):>11}{clock(row['overlap_s']):>11}{row['peak']:>7}")
    if report["skipped"]:
        yield "Skipped: " + ", ".join(f"{key}={n}" for key, n in report["skipped"].items())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("calendar", type=Path)
    parser.add_argument("--zone", default="UTC", help="IANA time zone for report days and floating times")
    parser.add_argument("--from", dest="first", type=date.fromisoformat)
    parser.add_argument("--through", dest="last", type=date.fromisoformat)
    parser.add_argument("--strict", action="store_true", help="fail if recurrence rules occur")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = analyze(args.calendar.read_bytes(), args.zone, args.first, args.last, args.strict)
        print(json.dumps(report, indent=2) if args.json else "\n".join(table(report)))
    except (OSError, ValueError, OverflowError) as exc:
        print(f"ical-ledger: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
