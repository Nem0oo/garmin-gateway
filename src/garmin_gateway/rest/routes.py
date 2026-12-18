"""Read-only REST routes, mounted under /api/v1 by app.py.

Errors answer {"error": "<message>"} with messages that never carry credentials or traces.
"""
import datetime as dt
import re
from pathlib import Path

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Route

from ..config import FIT_FALLBACK_DIR, MAX_FIT_BYTES
from ..garmin import fit
from ..garmin.fit import MAX_UNZIPPED_BYTES
from ..garmin.official import GarminError, GarminFileTooLarge, GarminNotFound
from ..mcp import read_tools

# Positive integer, no sign or leading zero; 19 digits stays within Garmin's 64-bit ids.
_ACTIVITY_ID = re.compile(r"[1-9][0-9]{0,18}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def activity_series(request: Request) -> JSONResponse:
    raw_id = request.path_params["activity_id"]
    if not _ACTIVITY_ID.fullmatch(raw_id):
        return _error(400, "activity_id must be a positive integer")
    activity_id = int(raw_id)

    # Same client as the MCP read tools: one access token and one connection pool per process.
    try:
        data = await read_tools.client.get_bytes(f"/download-service/files/activity/{activity_id}", max_bytes=MAX_FIT_BYTES)
    except GarminNotFound:
        return _error(404, "Activity not found (unknown or not synced yet)")
    except GarminFileTooLarge as exc:
        return _error(413, str(exc))
    except GarminError as exc:
        local = await anyio.to_thread.run_sync(_read_local_fit, activity_id)
        if local is None:
            return _error(502, str(exc))
        return await _parsed(activity_id, fit.parse_activity_fit, local)

    return await _parsed(activity_id, fit.parse_activity_zip, data, MAX_UNZIPPED_BYTES)


def _read_local_fit(activity_id: int) -> bytes | None:
    """Raw FIT file of the activity in FIT_FALLBACK_DIR, None when absent or not configured."""
    if not FIT_FALLBACK_DIR:
        return None
    path = Path(FIT_FALLBACK_DIR) / f"{activity_id}_ACTIVITY.fit"
    try:
        with path.open("rb") as f:
            content = f.read(MAX_UNZIPPED_BYTES + 1)
    except OSError:
        return None
    if len(content) > MAX_UNZIPPED_BYTES:
        return None
    return content


async def _parsed(activity_id: int, parse, *args) -> JSONResponse:
    # Decoding is CPU-bound: run it off the event loop.
    try:
        result = await anyio.to_thread.run_sync(parse, *args)
    except fit.FitTooLarge as exc:
        return _error(413, str(exc))
    except fit.FitError as exc:
        return _error(422, str(exc))

    return JSONResponse({"activity_id": str(activity_id), **result})


def _query_date(request: Request) -> str | None:
    """?date=YYYY-MM-DD when it is a real date, else None."""
    day = request.query_params.get("date", "")
    try:
        if not _DATE.fullmatch(day):
            raise ValueError
        dt.date.fromisoformat(day)
    except ValueError:
        return None
    return day


async def activities_of_day(request: Request) -> JSONResponse:
    """Activities started on ?date=YYYY-MM-DD (Garmin's local date), newest first, at most 20."""
    day = _query_date(request)
    if day is None:
        return _error(400, "date must be YYYY-MM-DD")
    try:
        items = await read_tools.client.get_json(
            "/activitylist-service/activities/search/activities",
            {"start": 0, "limit": 20, "startDate": day, "endDate": day},
        )
    except GarminError as exc:
        return _error(502, str(exc))
    return JSONResponse({"date": day, "activities": [_activity_entry(a) for a in items or [] if isinstance(a, dict)]})


def _activity_entry(a: dict) -> dict:
    duration, distance = a.get("duration"), a.get("distance")
    kind = a.get("activityType")
    return {
        "activity_id": str(a.get("activityId")),
        "name": a.get("activityName"),
        "start_time_local": a.get("startTimeLocal"),
        "duration_s": round(duration) if isinstance(duration, (int, float)) else None,
        "distance_km": round(distance / 1000, 2) if isinstance(distance, (int, float)) else None,
        "type": kind.get("typeKey") if isinstance(kind, dict) else None,
    }


async def wellness_of_day(request: Request) -> JSONResponse:
    """
    Readiness markers of ?date=YYYY-MM-DD: HRV and sleep of the night before, resting HR, Body Battery
    and stress of the day. A section is null when Garmin has nothing for it.
    """
    day = _query_date(request)
    if day is None:
        return _error(400, "date must be YYYY-MM-DD")
    try:
        hrv = await _optional_json(f"/hrv-service/hrv/{day}")
        daily = await _optional_json("/usersummary-service/usersummary/daily", {"calendarDate": day})
        sleep = await _optional_json("/sleep-service/sleep/dailySleep", {"date": day})
    except GarminError as exc:
        return _error(502, str(exc))
    return JSONResponse({
        "date": day,
        "hrv": _hrv_entry(hrv),
        "resting_hr": _resting_hr_entry(daily),
        "body_battery": _body_battery_entry(daily),
        "stress": _stress_entry(daily),
        "sleep": _sleep_entry(sleep),
    })


async def _optional_json(path: str, params: dict | None = None) -> dict:
    """Garmin JSON object, {} when nothing is recorded (404 or empty answer)."""
    try:
        data = await read_tools.client.get_json(path, params)
    except GarminNotFound:
        return {}
    return data if isinstance(data, dict) else {}


def _number(value: object) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _hrv_entry(data: dict) -> dict | None:
    summary = data.get("hrvSummary")
    if not isinstance(summary, dict) or _number(summary.get("lastNightAvg")) is None:
        return None
    baseline = summary.get("baseline") if isinstance(summary.get("baseline"), dict) else {}
    return {
        "last_night_avg_ms": summary["lastNightAvg"],
        "weekly_avg_ms": _number(summary.get("weeklyAvg")),
        "status": summary.get("status"),
        "balanced_low_ms": _number(baseline.get("balancedLow")),
        "balanced_upper_ms": _number(baseline.get("balancedUpper")),
    }


def _resting_hr_entry(daily: dict) -> dict | None:
    bpm = _number(daily.get("restingHeartRate"))
    if bpm is None:
        return None
    return {"bpm": bpm, "last_7_days_avg_bpm": _number(daily.get("lastSevenDaysAvgRestingHeartRate"))}


def _body_battery_entry(daily: dict) -> dict | None:
    events = daily.get("bodyBatteryActivityEventList")
    activities = [
        {"activity_id": str(e["activityId"]), "impact": _number(e.get("bodyBatteryImpact"))}
        for e in events if isinstance(e, dict) and e.get("eventType") == "ACTIVITY" and e.get("activityId") is not None
    ] if isinstance(events, list) else []
    at_wake = _number(daily.get("bodyBatteryAtWakeTime"))
    if at_wake is None and not activities:
        return None
    return {
        "at_wake": at_wake,
        "highest": _number(daily.get("bodyBatteryHighestValue")),
        "lowest": _number(daily.get("bodyBatteryLowestValue")),
        "activities": activities,
    }


def _stress_entry(daily: dict) -> dict | None:
    # Garmin gives a negative level when there is not enough data.
    average = _number(daily.get("averageStressLevel"))
    return {"average": average} if average is not None and average >= 0 else None


def _sleep_entry(sleep: dict) -> dict | None:
    duration = _number(sleep.get("sleepTimeSeconds"))
    if not duration:
        return None
    scores = sleep.get("sleepScores") if isinstance(sleep.get("sleepScores"), dict) else {}
    overall = scores.get("overall") if isinstance(scores.get("overall"), dict) else {}
    return {
        "score": _number(overall.get("value")),
        "duration_s": duration,
        "deep_s": _number(sleep.get("deepSleepSeconds")),
        "light_s": _number(sleep.get("lightSleepSeconds")),
        "rem_s": _number(sleep.get("remSleepSeconds")),
        "awake_s": _number(sleep.get("awakeSleepSeconds")),
    }


# Starlette routes served under /api/v1 (paths here are relative to that prefix).
routes: list[BaseRoute] = [
    Route("/wellness", wellness_of_day, methods=["GET"]),
    Route("/activities", activities_of_day, methods=["GET"]),
    Route("/activities/{activity_id}/series", activity_series, methods=["GET"]),
]
