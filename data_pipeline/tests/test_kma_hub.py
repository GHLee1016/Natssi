"""KMA API Hub parser and provider fallback tests."""
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from envdata import kma

DAY = date(2026, 12, 26)
SAMPLE = """#START7777
# YYMMDD STN TA_AVG TA_MIN TA_MAX HM_AVG HM_MIN RN_DAY
20261226 108 -9.0 -13.2 -4.7 48.0 33.0 -9.0
20261226 109 5.0 3.0 7.0 84.0 60.0 0.0
20261225 108 3.0 1.0 5.0 50.0 40.0 0.0
#7777END"""


def test_header_filters_station_and_dates():
    row = kma.parse_hub_daily(SAMPLE, DAY, DAY, 108).iloc[0]
    assert row["date"] == DAY
    assert row["temp_avg"] == -9.0
    assert row["temp_min"] == -13.2
    assert row["humid_avg"] == 48.0
    assert pd.isna(row["rain_mm"])


def test_csv_and_missing_values():
    body = "# TM,STN,TA_AVG,TA_MIN,TA_MAX,HM_AVG,HM_MIN,RN_DAY\n20261226,108,-99.9,-99.9,-99.9,56,42,0\n"
    row = kma.parse_hub_daily(body, DAY, DAY, 108).iloc[0]
    assert pd.isna(row["temp_avg"])
    assert row["humid_avg"] == 56.0


def test_documented_layout_without_header():
    values = ["0"] * len(kma.HUB_FIELDS)
    mapping = {"TM": "20261226", "STN": "108", "TA_AVG": "3.5", "TA_MIN": "1.0",
               "TA_MAX": "6.0", "HM_AVG": "45", "HM_MIN": "33", "RN_DAY": "0"}
    for name, value in mapping.items():
        values[kma.HUB_FIELDS.index(name)] = value
    row = kma.parse_hub_daily(" ".join(values), DAY, DAY, 108).iloc[0]
    assert row["temp_avg"] == 3.5 and row["humid_avg"] == 45


def test_invalid_layout_and_empty_response():
    assert kma.parse_hub_daily("20261226 108 20", DAY, DAY, 108).empty
    assert kma.parse_hub_daily("<html>error</html>", DAY, DAY, 108).empty


def test_hub_first_when_secret_available(monkeypatch):
    monkeypatch.setenv("KMA_API_HUB_KEY", "test-key")
    response = MagicMock(text=SAMPLE)
    get = MagicMock(return_value=response)
    monkeypatch.setattr(kma.requests, "get", get)
    portal = MagicMock(side_effect=AssertionError("hub succeeds"))
    monkeypatch.setattr(kma, "_fetch_portal_daily", portal)
    result = kma.fetch_asos_daily(DAY, DAY)
    assert result.iloc[0]["humid_avg"] == 48
    assert get.call_args.args[0] == kma.HUB_ASOS_URL
    assert get.call_args.kwargs["params"]["stn"] == 108
    assert get.call_args.kwargs["params"]["authKey"] == "test-key"
    portal.assert_not_called()


def test_hub_error_falls_back_without_key_in_log(monkeypatch, capsys):
    monkeypatch.setenv("KMA_API_HUB_KEY", "test-private-key")
    response = requests.Response()
    response.status_code = 403
    response.url = "https://apihub.kma.go.kr/?authKey=test-private-key"
    get = MagicMock(return_value=response)
    monkeypatch.setattr(kma.requests, "get", get)
    result = pd.DataFrame([{"date": DAY, "temp_avg": 4, "humid_avg": 50}])
    portal = MagicMock(return_value=result)
    monkeypatch.setattr(kma, "_fetch_portal_daily", portal)
    assert kma.fetch_asos_daily(DAY, DAY) is result
    assert get.call_count == 1
    portal.assert_called_once_with(DAY, DAY, 108)
    log = capsys.readouterr().out
    assert "HTTP 403" in log and "test-private-key" not in log


def test_without_hub_key_uses_portal(monkeypatch):
    monkeypatch.delenv("KMA_API_HUB_KEY", raising=False)
    hub = MagicMock(side_effect=AssertionError("no key"))
    monkeypatch.setattr(kma, "_fetch_hub_daily", hub)
    result = pd.DataFrame([{"date": DAY, "temp_avg": 4, "humid_avg": 50}])
    monkeypatch.setattr(kma, "_fetch_portal_daily", MagicMock(return_value=result))
    assert kma.fetch_asos_daily(DAY, DAY) is result
    hub.assert_not_called()
