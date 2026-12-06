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


async def activities_of_day(request: Request) -> JSONResponse:
    """Activities started on ?date=YYYY-MM-DD (Garmin's local date), newest first, at most 20."""
    day = request.query_params.get("date", "")
    try:
        if not _DATE.fullmatch(day):
            raise ValueError
        dt.date.fromisoformat(day)
    except ValueError:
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


# Starlette routes served under /api/v1 (paths here are relative to that prefix).
routes: list[BaseRoute] = [
    Route("/activities", activities_of_day, methods=["GET"]),
    Route("/activities/{activity_id}/series", activity_series, methods=["GET"]),
]
