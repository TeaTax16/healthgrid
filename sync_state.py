"""Last-known Google Health results, kept only inside the ignored data.json.

The dashboard gets the status and timestamps, never the private cache itself.
A successful empty response replaces old records. A failed request alone reuses
its own last successful result, within the current rolling date range.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

DAILY = ("steps", "total_calories", "active_minutes", "resting_hr", "hrv", "spo2",
         "respiratory_rate", "skin_temp")
METRIC_LABELS = {
    "profile": "Profile", "steps": "Steps", "total_calories": "Calories",
    "active_minutes": "Active minutes", "resting_hr": "Resting heart rate",
    "hrv": "HRV", "sleep": "Sleep", "exercise": "Activities",
    "spo2": "Blood oxygen", "respiratory_rate": "Breathing rate",
    "skin_temp": "Skin temperature", "weight": "Weight",
    "workout_hr": "Workout heart rate",
}


def read_previous(path: Path) -> dict:
    try:
        previous = json.loads(path.read_text())
        return previous if isinstance(previous, dict) else {}
    except (OSError, ValueError):
        return {}


def _in_range(value, since: date, today: date):
    if not isinstance(value, list):
        return value
    lower, upper = since.isoformat(), today.isoformat()
    def day(record):
        if record.get("date"):
            return record["date"]
        if record.get("start"):
            return datetime.fromisoformat(record["start"]).astimezone().date().isoformat()
        return ""
    return [r for r in value if lower <= day(r) <= upper]


def legacy_cache(previous: dict) -> dict:
    """Upgrade an existing data.json: reconstruct the surviving Fitbit records.

    Older versions did not store individual requests. Only records actually
    present in that file establish a successful result (even after a partial
    sync); an absent series is ambiguous, so don't invent a sync time for it.
    """
    stamp = previous.get("pulled_at")
    if not stamp or previous.get("sources", {}).get("fitbit_air", {}).get("status") not in ("ok", "partial"):
        return {}
    values = {}
    for key in DAILY:
        records = []
        for row in previous.get("daily", []):
            if row.get(key) is not None:
                record = {"date": row["date"], "value": row[key], "source": "fitbit_air"}
                if key == "active_minutes":
                    record["light"] = row.get("light_minutes")
                records.append(record)
        if records:
            values[key] = records
    for key in ("profile", "sleep", "weight"):
        if previous.get(key):
            values[key] = previous[key]
    # Standalone Fitbit exercises have their original records. For a matched
    # Hevy workout, the old file contains only the combined session, not the
    # original Fitbit interval. Use the known overlap as an upgrade fallback.
    exercises = []
    for s in previous.get("sessions", []):
        if "fitbit_air" not in s.get("sources", []):
            continue
        if "hevy" not in s.get("sources", []):
            exercises.append(s)
        elif s.get("air_exercise_id") and s.get("end"):
            exercises.append({
                "id": s["air_exercise_id"], "source": "fitbit_air",
                "type": s.get("air_type") or "EXERCISE",
                "display_name": None, "start": s["start"], "end": s["end"],
                "duration_min": s.get("duration_min"), "calories": s.get("calories"),
                "avg_hr": s.get("avg_hr"), "hr_zones": s.get("hr_zones"),
            })
    if exercises:
        values["exercise"] = exercises
    return {k: {"value": v, "last_success": stamp} for k, v in values.items()}


def retain_metrics(fetched: dict, previous: dict, since: date, today: date, stamp: str) -> tuple[dict, dict, dict]:
    """Return effective results, a private snapshot, and public sync metadata."""
    old = previous.get("google_cache")
    if not isinstance(old, dict):
        old = legacy_cache(previous)
    effective, cache, status = {}, {}, {}
    for key, value in fetched.items():
        prior = old.get(key)
        if value is None:  # request failed, never the same as a successful []
            if prior is not None:
                kept = _in_range(prior["value"], since, today)
                effective[key] = kept
                cache[key] = {"value": kept, "last_success": prior["last_success"]}
                status[key] = {"status": "stale", "last_success": prior["last_success"]}
            else:
                effective[key] = None
                status[key] = {"status": "error", "last_success": None}
        elif value == "unavailable":  # optional endpoint not offered by this device/API
            effective[key] = value
            status[key] = {"status": "unavailable", "last_success": None}
        else:
            current = _in_range(value, since, today)
            effective[key] = current
            cache[key] = {"value": current, "last_success": stamp}
            status[key] = {"status": "ok" if current else "empty", "last_success": stamp}
    return effective, cache, status


def issues(status: dict) -> dict:
    return {key: item for key, item in status.items() if item["status"] in ("stale", "error")}
