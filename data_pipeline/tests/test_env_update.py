"""Environment update regression tests; no live API or database calls."""
import json
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import update_env as u
from envdata import _http

DAY = date(2026, 12, 26)
DISTRICTS = ["서초구", "중랑구", "성북구"]


def row(district, pm10=None, pm25=None, temp_avg=None, humid_avg=None, pm_source=None):
    return dict(district=district, date=DAY, pm10=pm10, pm25=pm25,
                temp_avg=temp_avg, humid_avg=humid_avg, pm_source=pm_source)


def raw(*rows):
    return pd.DataFrame(rows, columns=u.KEYS + u.VALUES)


def old(*rows):
    return pd.DataFrame(rows, columns=u.COLUMNS)


def fail(*args, **kwargs):
    raise RuntimeError("API unavailable")


def test_weather_failure_preserves_weather_and_updates_dust(monkeypatch):
    monkeypatch.setattr(u.kma, "fetch_asos_daily", fail)
    monkeypatch.setattr(u.airkorea, "fetch_hourly", lambda d, term: d)
    monkeypatch.setattr(u.airkorea, "daily_mean", lambda d: pd.DataFrame([
        {"station": d, "date": DAY, "pm10": 40.0, "pm25": 20.0}
    ]))
    fresh, errors = u.collect(DISTRICTS, DAY, DAY)
    saved = u.merge_existing(fresh, old(row("서초구", 30, 15, 7, 55, "district")))
    saved = saved.set_index("district")
    assert errors == ["기상청"]
    assert saved.loc["서초구", "temp_avg"] == 7
    assert saved.loc["서초구", "humid_avg"] == 55
    assert saved.loc["서초구", "pm25"] == 20


def test_air_failure_preserves_actual_and_updates_weather(monkeypatch):
    monkeypatch.setattr(u.airkorea, "fetch_hourly", fail)
    monkeypatch.setattr(u.kma, "fetch_asos_daily", lambda *a: pd.DataFrame([
        {"date": DAY, "temp_avg": 8, "humid_avg": 60}
    ]))
    fresh, errors = u.collect(DISTRICTS, DAY, DAY)
    assert len(errors) == 3
    saved = u.merge_existing(fresh, old(row("서초구", 33, 16, 7, 55, "district"))).set_index("district")
    assert saved.loc["서초구", "pm25"] == 16
    assert saved.loc["서초구", "pm_source"] == "district"
    assert saved.loc["서초구", "temp_avg"] == 8
    assert saved.loc["중랑구", "pm25"] == 16
    assert saved.loc["중랑구", "pm_source"] == "seoul_median"


def test_fallback_cannot_overwrite_actual_and_new_actual_replaces_fallback():
    fresh = raw(row("서초구"), row("중랑구", 40, 20), row("성북구"))
    previous = old(row("서초구", 90, 45, 8, 45, "district"),
                   row("중랑구", 10, 5, 8, 45, "seoul_median"))
    saved = u.merge_existing(fresh, previous).set_index("district")
    assert saved.loc["서초구", "pm25"] == 45
    assert saved.loc["서초구", "pm_source"] == "district"
    assert saved.loc["중랑구", "pm25"] == 20
    assert saved.loc["중랑구", "pm_source"] == "district"
    assert saved.loc["성북구", "pm25"] == 32.5
    assert saved.loc["성북구", "pm_source"] == "seoul_median"


def test_old_fallback_not_used_to_create_median_and_empty_rows_omitted():
    fresh = raw(row("서초구"), row("중랑구"))
    saved = u.merge_existing(fresh, old(row("서초구", 8, 4, pm_source="seoul_median")))
    assert saved["district"].tolist() == ["서초구"]
    assert saved.iloc[0]["pm_source"] == "seoul_median"


def test_new_district_with_no_old_data():
    saved = u.merge_existing(raw(row("서초구", 31, 15, 6, 50)), old())
    assert saved.iloc[0]["pm_source"] == "district"


def test_all_sources_fail_no_write(monkeypatch):
    monkeypatch.setattr(u.kma, "fetch_asos_daily", fail)
    monkeypatch.setattr(u.airkorea, "fetch_hourly", fail)
    monkeypatch.setattr(sys, "argv", ["update_env.py", "--districts", "서초구"])
    save = MagicMock()
    monkeypatch.setattr(u, "save_supabase", save)
    monkeypatch.setattr(u, "save_csv", save)
    with pytest.raises(RuntimeError, match="기존 데이터는 변경하지"):
        u.main()
    save.assert_not_called()


def test_partial_run_saves_success_then_exits_nonzero(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["update_env.py", "--districts", "서초구"])
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "secret")
    monkeypatch.setattr(u, "collect", lambda *a: (raw(row("서초구", 40, 20)), ["기상청"]))
    monkeypatch.setattr(u, "load_existing", lambda *a: old(row("서초구", 30, 15, 7, 55, "district")))
    save = MagicMock()
    monkeypatch.setattr(u, "save_supabase", save)
    with pytest.raises(SystemExit, match="일부 수집 실패"):
        u.main()
    assert save.call_count == 1
    assert save.call_args.args[0].iloc[0]["temp_avg"] == 7
    assert save.call_args.args[0].iloc[0]["pm25"] == 20


def test_failed_read_never_writes(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["update_env.py", "--districts", "서초구"])
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "secret")
    monkeypatch.setattr(u, "collect", lambda *a: (raw(row("서초구", 40, 20)), []))
    monkeypatch.setattr(u, "load_existing", fail)
    save = MagicMock()
    monkeypatch.setattr(u, "save_supabase", save)
    with pytest.raises(RuntimeError, match="API unavailable"):
        u.main()
    save.assert_not_called()


def test_existing_rows_pagination(monkeypatch):
    pages = [[dict(row("서초구", 32, 16, 8, 60, "district"), date=str(DAY))],
             [dict(row("중랑구", 31, 15, 8, 60, "district"), date=str(DAY))], []]
    seen = []
    def open_page(req, **kwargs):
        seen.append(req.full_url)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(pages.pop(0)).encode()
        return response
    monkeypatch.setattr(u.urllib.request, "urlopen", open_page)
    data = u.load_existing(DISTRICTS, DAY, DAY, "https://example.invalid", "secret")
    assert len(data) == 2
    assert "offset=0" in seen[0] and "offset=1" in seen[1] and "offset=2" in seen[2]
    assert data.iloc[0]["date"] == DAY


def test_http_retry_logs_error_class_not_key(monkeypatch, capsys):
    monkeypatch.setenv("DATA_GO_KR_KEY", "PRIVATE-KEY")
    def timeout(*args, **kwargs):
        raise requests.exceptions.ReadTimeout("URL ?serviceKey=PRIVATE-KEY")
    monkeypatch.setattr(_http.requests, "get", timeout)
    monkeypatch.setattr(_http.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="ReadTimeout") as e:
        _http.get_items("https://apis.data.go.kr/x", {})
    output = capsys.readouterr().out
    assert output.count("ReadTimeout") == 3
    assert "PRIVATE-KEY" not in output + str(e.value)


def test_http_auth_error_not_retried(monkeypatch):
    monkeypatch.setenv("DATA_GO_KR_KEY", "PRIVATE-KEY")
    response = requests.Response()
    response.status_code = 403
    response.url = "https://apis.data.go.kr/x?serviceKey=PRIVATE-KEY"
    get = MagicMock(return_value=response)
    monkeypatch.setattr(_http.requests, "get", get)
    with pytest.raises(RuntimeError, match="HTTP 403") as e:
        _http.get_items("https://apis.data.go.kr/x", {})
    assert get.call_count == 1
    assert "PRIVATE-KEY" not in str(e.value)


def test_weather_only_never_calls_air_or_creates_pm_fallback(monkeypatch):
    air_call = MagicMock(side_effect=fail)
    monkeypatch.setattr(u.airkorea, "fetch_hourly", air_call)
    monkeypatch.setattr(u.kma, "fetch_asos_daily", lambda *a: pd.DataFrame([
        {"date": DAY, "temp_avg": 8, "humid_avg": 60}
    ]))
    fresh, errors = u.collect(DISTRICTS, DAY, DAY, "weather")
    assert not errors
    air_call.assert_not_called()
    saved = u.merge_existing(fresh, old(row("서초구", 33, 16, 7, 55, "district")), "weather").set_index("district")
    assert saved.loc["서초구", "pm25"] == 16
    assert pd.isna(saved.loc["중랑구", "pm25"])
    assert saved.loc["중랑구", "temp_avg"] == 8


def test_air_only_never_calls_weather(monkeypatch):
    weather_call = MagicMock(side_effect=fail)
    monkeypatch.setattr(u.kma, "fetch_asos_daily", weather_call)
    monkeypatch.setattr(u.airkorea, "fetch_hourly", lambda d, term: d)
    monkeypatch.setattr(u.airkorea, "daily_mean", lambda d: pd.DataFrame([
        {"station": d, "date": DAY, "pm10": 40.0, "pm25": 20.0}
    ]))
    fresh, errors = u.collect(DISTRICTS, DAY, DAY, "air")
    assert not errors
    weather_call.assert_not_called()
    saved = u.merge_existing(fresh, old(row("서초구", 30, 15, 7, 55, "district")), "air")
    assert saved.set_index("district").loc["서초구", "temp_avg"] == 7
