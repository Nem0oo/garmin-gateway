import json
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from garmin_gateway import app as app_module
from garmin_gateway.config import TOKEN_PATH
from garmin_gateway.garmin.official import GarminClient
from garmin_gateway.mcp import read_tools
from garmin_gateway.rest import routes

from .conftest import API_KEY, DOMAIN, REST_KEY

FIXTURES = Path(__file__).parent / "fixtures"
ACTIVITY_ID = 21234567890
URL = f"/api/v1/activities/{ACTIVITY_ID}/series"
FILE_PATH = f"/download-service/files/activity/{ACTIVITY_ID}"
AUTH = {"Authorization": f"Bearer {REST_KEY}"}


class FakeGarmin:
    """httpx transport standing in for Garmin: token endpoint + one scripted response, or one per path (`by_path`)."""

    def __init__(
        self,
        response: httpx.Response,
        token_response: httpx.Response | None = None,
        by_path: dict[str, httpx.Response] | None = None,
    ):
        self.response = response
        self.by_path = by_path or {}
        self.token_response = token_response or httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        self.paths: list[str] = []
        self.params: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            return self.token_response
        self.paths.append(request.url.path)
        self.params.append(dict(request.url.params))
        return self.by_path.get(request.url.path, self.response)


@pytest.fixture
def garmin(monkeypatch):
    """Installs a Garmin client on a fake transport; call it with the file response to serve."""

    def install(response: httpx.Response, **kwargs) -> FakeGarmin:
        fake = FakeGarmin(response, **kwargs)
        client = GarminClient()
        client._http = httpx.AsyncClient(base_url="https://garmin.test", transport=httpx.MockTransport(fake))
        monkeypatch.setattr(read_tools, "client", client)
        return fake

    return install


@pytest.fixture
def api():
    # No lifespan: /api/v1 does not need the MCP session manager (see test_app.py).
    return TestClient(app_module.build_app(), base_url=f"https://{DOMAIN}")


def _zip_response(name: str = "activity_power.zip") -> httpx.Response:
    return httpx.Response(200, content=(FIXTURES / name).read_bytes(), headers={"content-type": "application/zip"})


def _assert_error(r: httpx.Response, status: int) -> str:
    assert r.status_code == status
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert set(body) == {"error"} and isinstance(body["error"], str) and body["error"]
    return body["error"]


# --- Success ------------------------------------------------------------------------------


def test_series_matches_reference_response(api, garmin):
    fake = garmin(_zip_response())
    r = api.get(URL, headers=AUTH)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == json.loads((FIXTURES / "series_expected.json").read_text())
    assert fake.paths == [FILE_PATH]


def test_series_absent_from_file_is_null(api, garmin):
    garmin(_zip_response("activity_no_power.zip"))
    body = api.get(URL, headers=AUTH).json()
    assert body["activity_id"] == str(ACTIVITY_ID)
    assert body["series"]["power_w"] is None
    assert len(body["series"]["hr_bpm"]) == len(body["series"]["timestamps"]) == 30


def test_only_get_is_served(api, garmin):
    garmin(_zip_response())
    assert api.post(URL, headers=AUTH).status_code == 405
    assert api.delete(URL, headers=AUTH).status_code == 405


# --- Errors -------------------------------------------------------------------------------


@pytest.mark.parametrize("activity_id", ["abc", "0", "-5", "1.5", "1e3", "00", "1" * 25, "%20"])
def test_invalid_activity_id_is_400(api, garmin, activity_id):
    fake = garmin(_zip_response())
    _assert_error(api.get(f"/api/v1/activities/{activity_id}/series", headers=AUTH), 400)
    assert fake.paths == []


def test_unknown_activity_is_404(api, garmin):
    garmin(httpx.Response(404, text="<html>not found</html>"))
    _assert_error(api.get(URL, headers=AUTH), 404)


def test_zip_over_max_fit_bytes_is_413(api, garmin, monkeypatch):
    monkeypatch.setattr(routes, "MAX_FIT_BYTES", 100)
    garmin(_zip_response())
    assert "100 bytes" in _assert_error(api.get(URL, headers=AUTH), 413)


def test_fit_too_large_once_unzipped_is_413(api, garmin, monkeypatch):
    monkeypatch.setattr(routes, "MAX_UNZIPPED_BYTES", 100)
    garmin(_zip_response())
    _assert_error(api.get(URL, headers=AUTH), 413)


@pytest.mark.parametrize("content", [b"not a zip", b""])
def test_unusable_file_is_422(api, garmin, content):
    garmin(httpx.Response(200, content=content))
    _assert_error(api.get(URL, headers=AUTH), 422)


@pytest.mark.parametrize(
    "response,message",
    [
        (httpx.Response(500, text="Traceback secret"), "Garmin API error (HTTP 500)"),
        (httpx.Response(429), "rate limit"),
        (httpx.Response(403), "forbidden"),
    ],
)
def test_garmin_error_is_502_with_its_message(api, garmin, response, message):
    garmin(response)
    error = _assert_error(api.get(URL, headers=AUTH), 502)
    assert message in error
    assert "secret" not in error


def test_rejected_personal_key_is_502_without_secret(api, garmin):
    garmin(_zip_response(), token_response=httpx.Response(401, text="garmin-personal-key"))
    r = api.get(URL, headers=AUTH)
    error = _assert_error(r, 502)
    assert "rejected the personal API key" in error
    assert "garmin-personal-key" not in r.text


def test_unexpected_error_is_500_without_trace(api, garmin, monkeypatch):
    garmin(_zip_response())

    def boom(*_):
        raise ValueError("internal detail")

    monkeypatch.setattr(routes.fit, "parse_activity_zip", boom)
    r = TestClient(app_module.build_app(), base_url=f"https://{DOMAIN}", raise_server_exceptions=False).get(URL, headers=AUTH)
    assert r.status_code == 500
    assert "internal detail" not in r.text


# --- Auth -----------------------------------------------------------------------------------


def test_without_key_is_401(api, garmin):
    fake = garmin(_zip_response())
    r = api.get(URL)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert fake.paths == []


def test_mcp_key_is_401(api, garmin):
    fake = garmin(_zip_response())
    assert api.get(URL, headers={"Authorization": f"Bearer {API_KEY}"}).status_code == 401
    assert fake.paths == []


def test_key_in_query_string_is_401(api, garmin):
    garmin(_zip_response())
    assert api.get(f"{URL}?api_key={REST_KEY}").status_code == 401


# --- Local FIT fallback ----------------------------------------------------------------------


def _raw_fit(name: str = "activity_power.zip") -> bytes:
    import zipfile

    with zipfile.ZipFile(FIXTURES / name) as zf:
        member = next(i for i in zf.infolist() if i.filename.lower().endswith(".fit"))
        return zf.read(member)


@pytest.fixture
def fit_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "FIT_FALLBACK_DIR", str(tmp_path))
    return tmp_path


def test_garmin_failure_falls_back_to_local_fit(api, garmin, fit_dir):
    (fit_dir / f"{ACTIVITY_ID}_ACTIVITY.fit").write_bytes(_raw_fit())
    garmin(_zip_response(), token_response=httpx.Response(500))
    r = api.get(URL, headers=AUTH)
    assert r.status_code == 200
    assert r.json() == json.loads((FIXTURES / "series_expected.json").read_text())


def test_garmin_failure_without_local_fit_is_502(api, garmin, fit_dir):
    garmin(_zip_response(), token_response=httpx.Response(500))
    _assert_error(api.get(URL, headers=AUTH), 502)


def test_garmin_failure_without_fallback_dir_is_502(api, garmin, monkeypatch):
    monkeypatch.setattr(routes, "FIT_FALLBACK_DIR", "")
    garmin(_zip_response(), token_response=httpx.Response(500))
    _assert_error(api.get(URL, headers=AUTH), 502)


def test_garmin_success_ignores_local_fit(api, garmin, fit_dir):
    (fit_dir / f"{ACTIVITY_ID}_ACTIVITY.fit").write_bytes(b"not a fit")
    fake = garmin(_zip_response())
    assert api.get(URL, headers=AUTH).status_code == 200
    assert fake.paths == [FILE_PATH]


def test_unusable_local_fit_is_422(api, garmin, fit_dir):
    (fit_dir / f"{ACTIVITY_ID}_ACTIVITY.fit").write_bytes(b"not a fit")
    garmin(_zip_response(), token_response=httpx.Response(500))
    _assert_error(api.get(URL, headers=AUTH), 422)


# --- Activities of a day ---------------------------------------------------------------------

LIST_URL = "/api/v1/activities"
LIST_PATH = "/activitylist-service/activities/search/activities"
GARMIN_LIST = [
    {
        "activityId": 25263273560,
        "activityName": "Val Plaisance - Reprise",
        "startTimeLocal": "2026-12-02 12:11:56",
        "startTimeGMT": "2026-12-02 01:11:56",
        "duration": 2401.58,
        "distance": 5226.07,
        "activityType": {"typeKey": "trail_running", "typeId": 6},
    },
    {"activityId": 25263000001, "startTimeLocal": "2026-12-02 06:00:00"},
]


def test_activities_of_a_day(api, garmin):
    fake = garmin(httpx.Response(200, json=GARMIN_LIST))
    r = api.get(f"{LIST_URL}?date=2026-12-02", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {
        "date": "2026-12-02",
        "activities": [
            {
                "activity_id": "25263273560",
                "name": "Val Plaisance - Reprise",
                "start_time_local": "2026-12-02 12:11:56",
                "duration_s": 2402,
                "distance_km": 5.23,
                "type": "trail_running",
            },
            {
                "activity_id": "25263000001",
                "name": None,
                "start_time_local": "2026-12-02 06:00:00",
                "duration_s": None,
                "distance_km": None,
                "type": None,
            },
        ],
    }
    assert fake.paths == [LIST_PATH]
    assert fake.params[0]["startDate"] == fake.params[0]["endDate"] == "2026-12-02"


def test_activities_of_a_day_without_activity(api, garmin):
    garmin(httpx.Response(200, json=[]))
    assert api.get(f"{LIST_URL}?date=2026-12-02", headers=AUTH).json() == {"date": "2026-12-02", "activities": []}


@pytest.mark.parametrize("query", ["", "?date=", "?date=2026-13-01", "?date=02-12-2026", "?date=2026-12-02x"])
def test_activities_invalid_date_is_400(api, garmin, query):
    fake = garmin(httpx.Response(200, json=[]))
    _assert_error(api.get(f"{LIST_URL}{query}", headers=AUTH), 400)
    assert fake.paths == []


def test_activities_garmin_error_is_502(api, garmin):
    garmin(httpx.Response(200, json=[]), token_response=httpx.Response(500))
    _assert_error(api.get(f"{LIST_URL}?date=2026-12-02", headers=AUTH), 502)


def test_activities_requires_rest_key(api, garmin):
    garmin(httpx.Response(200, json=[]))
    assert api.get(f"{LIST_URL}?date=2026-12-02").status_code == 401


# --- Wellness of a day -----------------------------------------------------------------------

WELLNESS_URL = "/api/v1/wellness"
HRV_PATH = "/hrv-service/hrv/2026-12-13"
DAILY_PATH = "/usersummary-service/usersummary/daily"
SLEEP_PATH = "/sleep-service/sleep/dailySleep"
GARMIN_HRV = {
    "hrvSummary": {
        "calendarDate": "2026-12-13",
        "weeklyAvg": 56,
        "lastNightAvg": 57,
        "lastNight5MinHigh": 78,
        "baseline": {"lowUpper": 47, "balancedLow": 53, "balancedUpper": 83, "markerValue": 0.3},
        "status": "BALANCED",
    },
    "hrvReadings": [{"hrvValue": 33, "readingTimeLocal": "2026-12-13T01:56:06.0"}],
}
GARMIN_DAILY = {
    "calendarDate": "2026-12-13",
    "restingHeartRate": 48,
    "lastSevenDaysAvgRestingHeartRate": 50,
    "averageStressLevel": 40,
    "bodyBatteryAtWakeTime": 61,
    "bodyBatteryHighestValue": 61,
    "bodyBatteryLowestValue": 5,
    "bodyBatteryActivityEventList": [
        {"eventType": "SLEEP", "bodyBatteryImpact": 55, "activityId": None},
        {"eventType": "ACTIVITY", "bodyBatteryImpact": -18, "activityId": 25378304428, "activityName": "EF"},
    ],
}
GARMIN_SLEEP = {
    "calendarDate": "2026-12-13",
    "sleepTimeSeconds": 20580,
    "deepSleepSeconds": 5220,
    "lightSleepSeconds": 11400,
    "remSleepSeconds": 3960,
    "awakeSleepSeconds": 0,
    "sleepScores": {"overall": {"value": 81, "qualifierKey": "GOOD"}},
}


def _wellness_garmin(garmin, **overrides):
    by_path = {
        HRV_PATH: httpx.Response(200, json=GARMIN_HRV),
        DAILY_PATH: httpx.Response(200, json=GARMIN_DAILY),
        SLEEP_PATH: httpx.Response(200, json=GARMIN_SLEEP),
        **overrides,
    }
    return garmin(httpx.Response(500), by_path=by_path)


def test_wellness_of_a_day(api, garmin):
    fake = _wellness_garmin(garmin)
    r = api.get(f"{WELLNESS_URL}?date=2026-12-13", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {
        "date": "2026-12-13",
        "hrv": {"last_night_avg_ms": 57, "weekly_avg_ms": 56, "status": "BALANCED", "balanced_low_ms": 53, "balanced_upper_ms": 83},
        "resting_hr": {"bpm": 48, "last_7_days_avg_bpm": 50},
        "body_battery": {"at_wake": 61, "highest": 61, "lowest": 5, "activities": [{"activity_id": "25378304428", "impact": -18}]},
        "stress": {"average": 40},
        "sleep": {"score": 81, "duration_s": 20580, "deep_s": 5220, "light_s": 11400, "rem_s": 3960, "awake_s": 0},
    }
    assert sorted(fake.paths) == sorted([HRV_PATH, DAILY_PATH, SLEEP_PATH])
    assert fake.params[fake.paths.index(DAILY_PATH)] == {"calendarDate": "2026-12-13"}
    assert fake.params[fake.paths.index(SLEEP_PATH)] == {"date": "2026-12-13"}


def test_wellness_missing_data_gives_null_sections(api, garmin):
    # 404 (nothing recorded), empty body, and Garmin's negative "no value" stress.
    _wellness_garmin(
        garmin,
        **{
            HRV_PATH: httpx.Response(404),
            SLEEP_PATH: httpx.Response(204),
            DAILY_PATH: httpx.Response(200, json={"calendarDate": "2026-12-13", "averageStressLevel": -1}),
        },
    )
    r = api.get(f"{WELLNESS_URL}?date=2026-12-13", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"date": "2026-12-13", "hrv": None, "resting_hr": None, "body_battery": None, "stress": None, "sleep": None}


@pytest.mark.parametrize("query", ["", "?date=", "?date=2026-13-01", "?date=13-12-2026"])
def test_wellness_invalid_date_is_400(api, garmin, query):
    fake = _wellness_garmin(garmin)
    _assert_error(api.get(f"{WELLNESS_URL}{query}", headers=AUTH), 400)
    assert fake.paths == []


def test_wellness_garmin_error_is_502(api, garmin):
    _wellness_garmin(garmin, **{DAILY_PATH: httpx.Response(500)})
    _assert_error(api.get(f"{WELLNESS_URL}?date=2026-12-13", headers=AUTH), 502)


def test_wellness_requires_rest_key(api, garmin):
    _wellness_garmin(garmin)
    assert api.get(f"{WELLNESS_URL}?date=2026-12-13").status_code == 401


def test_wellness_only_get(api, garmin):
    _wellness_garmin(garmin)
    assert api.post(f"{WELLNESS_URL}?date=2026-12-13", headers=AUTH).status_code == 405
