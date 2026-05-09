#!/usr/bin/env python3
"""
task-weekly-report.py - Generate a weekly report of Taskwarrior activity.

Shows tasks that were worked on (started/stopped) or completed during a
specific week, grouped by day with timestamps and durations.

Usage:
    ./task-weekly-report.py [OPTIONS]

Options:
    -w, --week WEEK     ISO week number (1-53). Defaults to current week.
    -y, --year YEAR     Year. Defaults to current year.
    --task-bin PATH     Path to the task binary. Default: ./taskwarrior/src/task
    --data-dir PATH     Path to the Taskwarrior data directory.
                        Default: ~/.task
    -c, --combined      Combine work sessions and completions into a single
                        table per day, sorted by end time.
    -h, --help          Show this help message and exit.

Requires: Python 3 (stdlib only), Taskwarrior 2.6.x
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_task_line_fields(line):
    """Parse a Taskwarrior undo.data record line into a dict of fields.

    Lines look like:
        new [description:"foo bar" entry:"123" status:"pending" uuid:"..."]
        old [description:"foo bar" entry:"123" status:"pending" uuid:"..."]

    Field values are always quoted. Values may contain spaces.
    """
    # Strip the leading "new " or "old " and the surrounding brackets
    bracket_start = line.index("[")
    inner = line[bracket_start + 1 : -1]  # strip [ and ]

    fields = {}
    # Match key:"value" pairs. Values are always enclosed in double quotes.
    # Values may themselves contain escaped quotes, but in practice TW doesn't
    # use them for the fields we care about.
    for m in re.finditer(r'(\w+):"([^"]*)"', inner):
        fields[m.group(1)] = m.group(2)
    return fields


def parse_undo_data(data_dir):
    """Parse the undo.data file and return a list of transactions.

    Each transaction is a dict with keys:
        time  - int, unix timestamp
        old   - dict of fields (may be None for creation events)
        new   - dict of fields
    """
    undo_path = os.path.join(data_dir, "undo.data")
    if not os.path.isfile(undo_path):
        print(f"Error: undo.data not found at {undo_path}", file=sys.stderr)
        sys.exit(1)

    with open(undo_path, "r") as f:
        content = f.read()

    transactions = []
    # Transactions are separated by "---"
    blocks = content.strip().split("---")
    for block in blocks:
        block = block.strip()
        if not block:
            continue

        txn = {"time": None, "old": None, "new": None}
        for line in block.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("time "):
                txn["time"] = int(line.split(" ", 1)[1])
            elif line.startswith("old "):
                txn["old"] = parse_task_line_fields(line)
            elif line.startswith("new "):
                txn["new"] = parse_task_line_fields(line)

        if txn["time"] is not None and txn["new"] is not None:
            transactions.append(txn)

    return transactions


def get_task_metadata(task_bin):
    """Use `task export` to build a UUID -> task-info dict."""
    try:
        result = subprocess.run(
            [task_bin, "rc.verbose=nothing", "status.any:", "export"],
            capture_output=True, text=True, timeout=10,
        )
        tasks = json.loads(result.stdout)
    except Exception as e:
        print(f"Warning: could not run task export: {e}", file=sys.stderr)
        tasks = []

    meta = {}
    for t in tasks:
        uuid = t.get("uuid", "")
        meta[uuid] = {
            "description": t.get("description", "(no description)"),
            "project": t.get("project", ""),
            "status": t.get("status", ""),
            "uuid": uuid,
        }
    return meta


# ---------------------------------------------------------------------------
# Event extraction
# ---------------------------------------------------------------------------

def extract_events(transactions):
    """Walk transactions and produce a list of events.

    Event types:
        work_session  - a completed start/stop cycle with a duration
        completed     - task was marked as completed
        created       - task was created (for context)

    Returns a list of dicts, each with at least:
        type, uuid, description, timestamp (datetime), and extra fields.
    """
    # We need to pair start/stop events per UUID.
    # A "start" is when `start` key appears in new but not in old (or old is None).
    # A "stop" is when `start` key was in old but not in new.
    # A "completed" is when status changes to "completed" in new.

    # Track open start timestamps per UUID
    open_starts = {}  # uuid -> unix timestamp of start

    events = []

    for txn in sorted(transactions, key=lambda t: t["time"]):
        ts = txn["time"]
        new_fields = txn["new"]
        old_fields = txn["old"]  # may be None

        uuid = new_fields.get("uuid", "unknown")
        description = new_fields.get("description", "(no description)")
        project = new_fields.get("project", "")

        old_has_start = old_fields is not None and "start" in old_fields
        new_has_start = "start" in new_fields

        old_status = old_fields.get("status", "") if old_fields else ""
        new_status = new_fields.get("status", "")

        # Detect task creation (no old record)
        if old_fields is None:
            events.append({
                "type": "created",
                "uuid": uuid,
                "description": description,
                "project": project,
                "timestamp": ts,
            })

        # Detect start event
        if new_has_start and not old_has_start:
            start_ts = int(new_fields["start"])
            open_starts[uuid] = start_ts

        # Detect stop event (start was removed)
        if old_has_start and not new_has_start:
            start_ts = open_starts.pop(uuid, None)
            if start_ts is None:
                # Fallback: use the old record's start value
                start_ts = int(old_fields["start"])
            duration_secs = ts - start_ts
            events.append({
                "type": "work_session",
                "uuid": uuid,
                "description": description,
                "project": project,
                "timestamp": start_ts,
                "end_timestamp": ts,
                "duration_secs": max(duration_secs, 0),
            })

        # Detect completion
        if new_status == "completed" and old_status != "completed":
            events.append({
                "type": "completed",
                "uuid": uuid,
                "description": description,
                "project": project,
                "timestamp": ts,
            })

    return events


# ---------------------------------------------------------------------------
# Week filtering and grouping
# ---------------------------------------------------------------------------

def get_week_range(year, week):
    """Return (start_dt, end_dt) for the given ISO year/week.

    start_dt = Monday 00:00:00 local time
    end_dt   = Sunday 23:59:59 local time
    """
    # ISO week: day 1 = Monday
    # Find the Monday of the given ISO week
    jan4 = datetime(year, 1, 4)  # Jan 4 is always in ISO week 1
    start_of_week1 = jan4 - timedelta(days=jan4.isoweekday() - 1)
    monday = start_of_week1 + timedelta(weeks=week - 1)
    sunday = monday + timedelta(days=6, hours=23, minutes=59, seconds=59)
    return monday, sunday


def filter_events_for_week(events, year, week):
    """Keep only events whose timestamp falls within the given ISO week."""
    monday, sunday = get_week_range(year, week)
    mon_ts = monday.timestamp()
    sun_ts = sunday.timestamp()

    filtered = []
    for ev in events:
        if mon_ts <= ev["timestamp"] <= sun_ts:
            filtered.append(ev)
    return filtered


def group_by_day(events):
    """Group events by date (local time). Returns dict: date_str -> [events]."""
    grouped = defaultdict(list)
    for ev in events:
        dt = datetime.fromtimestamp(ev["timestamp"])
        date_str = dt.strftime("%Y-%m-%d")
        grouped[date_str].append(ev)

    # Sort events within each day by timestamp
    for date_str in grouped:
        grouped[date_str].sort(key=lambda e: e["timestamp"])

    return grouped


# ---------------------------------------------------------------------------
# Formatting / display
# ---------------------------------------------------------------------------

def format_duration(seconds):
    """Format seconds into H:MM:SS."""
    if seconds < 0:
        seconds = 0
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h}:{m:02d}:{s:02d}"


def day_name(date_str):
    """Return the weekday name for a YYYY-MM-DD string."""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return dt.strftime("%A")


def make_label(ev):
    """Build a display label from an event's description and project."""
    desc = ev["description"]
    proj = ev["project"]
    label = desc
    if proj:
        label = f"[{proj}] {desc}"
    if len(label) > 38:
        label = label[:35] + "..."
    return label


def sort_key_end_time(ev):
    """Return the end-time timestamp used for sorting in combined mode.

    Work sessions sort by their end_timestamp; completed events by timestamp.
    """
    if ev["type"] == "work_session":
        return ev["end_timestamp"]
    return ev["timestamp"]


def print_day_split(day_events, total_counters):
    """Print a day in split mode (separate Work Sessions / Completed tables)."""
    work_events = [e for e in day_events if e["type"] == "work_session"]
    complete_events = [e for e in day_events if e["type"] == "completed"]

    day_work_secs = 0

    if work_events:
        print("│")
        print("│  Work Sessions:")
        print("│  {:.<40s} {:>10s}  {:>10s}  {:>10s}".format(
            "Task", "Start", "End", "Duration"))
        print("│  " + "─" * 66)
        for ev in work_events:
            start_dt = datetime.fromtimestamp(ev["timestamp"])
            end_dt = datetime.fromtimestamp(ev["end_timestamp"])
            dur = format_duration(ev["duration_secs"])
            day_work_secs += ev["duration_secs"]
            total_counters["sessions"] += 1

            print("│  {:<40s} {:>10s}  {:>10s}  {:>10s}".format(
                make_label(ev),
                start_dt.strftime("%H:%M:%S"),
                end_dt.strftime("%H:%M:%S"),
                dur,
            ))

    if complete_events:
        print("│")
        print("│  Completed Tasks:")
        print("│  {:.<40s} {:>10s}".format("Task", "Time"))
        print("│  " + "─" * 50)
        for ev in complete_events:
            dt = datetime.fromtimestamp(ev["timestamp"])
            total_counters["completed"] += 1

            print("│  {:<40s} {:>10s}".format(
                make_label(ev),
                dt.strftime("%H:%M:%S"),
            ))

    return day_work_secs


def print_day_combined(day_events, total_counters):
    """Print a day in combined mode (single table sorted by end time)."""
    relevant = [e for e in day_events
                if e["type"] in ("work_session", "completed")]
    relevant.sort(key=sort_key_end_time)

    day_work_secs = 0

    print("│")
    print("│  {:.<40s} {:>6s}  {:>10s}  {:>10s}  {:>10s}".format(
        "Task", "Type", "Start", "End", "Duration"))
    print("│  " + "─" * 72)

    for ev in relevant:
        label = make_label(ev)

        if ev["type"] == "work_session":
            start_dt = datetime.fromtimestamp(ev["timestamp"])
            end_dt = datetime.fromtimestamp(ev["end_timestamp"])
            dur = format_duration(ev["duration_secs"])
            day_work_secs += ev["duration_secs"]
            total_counters["sessions"] += 1

            print("│  {:<40s} {:>6s}  {:>10s}  {:>10s}  {:>10s}".format(
                label,
                "work",
                start_dt.strftime("%H:%M:%S"),
                end_dt.strftime("%H:%M:%S"),
                dur,
            ))

        elif ev["type"] == "completed":
            dt = datetime.fromtimestamp(ev["timestamp"])
            total_counters["completed"] += 1

            print("│  {:<40s} {:>6s}  {:>10s}  {:>10s}  {:>10s}".format(
                label,
                "done",
                "",
                dt.strftime("%H:%M:%S"),
                "",
            ))

    return day_work_secs


def print_report(events, year, week, task_meta, combined=False):
    """Print the weekly report to stdout."""
    monday, sunday = get_week_range(year, week)

    print("=" * 72)
    print(f"  WEEKLY TASK REPORT — {year} Week {week:02d}")
    print(f"  {monday.strftime('%Y-%m-%d')} ({day_name(monday.strftime('%Y-%m-%d'))}) "
          f"to {sunday.strftime('%Y-%m-%d')} ({day_name(sunday.strftime('%Y-%m-%d'))})")
    if combined:
        print("  (combined view)")
    print("=" * 72)

    if not events:
        print("\n  No task activity found for this week.\n")
        return

    grouped = group_by_day(events)

    total_counters = {"work_secs": 0, "sessions": 0, "completed": 0}

    # Iterate over each day of the week (Monday through Sunday)
    current = monday
    while current <= sunday:
        date_str = current.strftime("%Y-%m-%d")
        current += timedelta(days=1)

        day_events = grouped.get(date_str, [])
        work_events = [e for e in day_events if e["type"] == "work_session"]
        complete_events = [e for e in day_events if e["type"] == "completed"]

        if not work_events and not complete_events:
            continue

        print(f"\n┌─ {day_name(date_str)}, {date_str} "
              f"{'─' * (72 - len(date_str) - len(day_name(date_str)) - 5)}")

        if combined:
            day_work_secs = print_day_combined(day_events, total_counters)
        else:
            day_work_secs = print_day_split(day_events, total_counters)

        if day_work_secs > 0:
            total_counters["work_secs"] += day_work_secs
            print("│")
            print(f"│  Day total work time: {format_duration(day_work_secs)}")

        print("└" + "─" * 71)

    # Summary
    print()
    print("=" * 72)
    print("  WEEKLY SUMMARY")
    print("=" * 72)
    print(f"  Total work sessions : {total_counters['sessions']}")
    print(f"  Total work time     : {format_duration(total_counters['work_secs'])}")
    print(f"  Tasks completed     : {total_counters['completed']}")
    print("=" * 72)
    print()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Generate a weekly report of Taskwarrior activity."
    )
    parser.add_argument(
        "-w", "--week", type=int, default=None,
        help="ISO week number (1-53). Defaults to current week."
    )
    parser.add_argument(
        "-y", "--year", type=int, default=None,
        help="Year. Defaults to current year."
    )
    parser.add_argument(
        "-c", "--combined", action="store_true", default=False,
        help="Combine work sessions and completions into a single table per day, sorted by end time."
    )
    parser.add_argument(
        "--task-bin", type=str, default="./taskwarrior/src/task",
        help="Path to the task binary."
    )
    parser.add_argument(
        "--data-dir", type=str, default=None,
        help="Path to the Taskwarrior data directory. Default: ~/.task"
    )
    args = parser.parse_args()

    # Determine defaults
    now = datetime.now()
    year = args.year if args.year is not None else now.isocalendar()[0]
    week = args.week if args.week is not None else now.isocalendar()[1]

    if week < 1 or week > 53:
        print(f"Error: week must be between 1 and 53, got {week}", file=sys.stderr)
        sys.exit(1)

    data_dir = args.data_dir if args.data_dir else os.path.expanduser("~/.task")

    # Parse data
    transactions = parse_undo_data(data_dir)
    task_meta = get_task_metadata(args.task_bin)

    # Extract events and filter for the requested week
    all_events = extract_events(transactions)
    week_events = filter_events_for_week(all_events, year, week)

    # Enrich events with latest metadata from export (in case descriptions changed)
    for ev in week_events:
        uuid = ev["uuid"]
        if uuid in task_meta:
            meta = task_meta[uuid]
            ev["description"] = meta["description"]
            ev["project"] = meta.get("project", ev.get("project", ""))

    # Print
    print_report(week_events, year, week, task_meta, combined=args.combined)


if __name__ == "__main__":
    main()
