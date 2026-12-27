"""서울 25개 구의 일별 환경 값을 env_daily 표에 채운다. 하루 한 번 돌리면 된다.

    python scripts/update_env.py                    # 최근 30일, 25개 구 → Supabase(설정 시) 또는 CSV
    python scripts/update_env.py --start 2026-10-01 # 처음 한 번: 이 날짜부터 (에어코리아는 최근 3개월까지)
    python scripts/update_env.py --districts 서대문구 은평구
    python scripts/update_env.py --source weather    # 기온·습도만
    python scripts/update_env.py --source air        # 미세먼지만

필요한 환경변수
    DATA_GO_KR_KEY                         공공데이터포털 키
    SUPABASE_URL, SUPABASE_SERVICE_KEY     있으면 Supabase env_daily 표에 upsert, 없으면 data/env_daily_seoul.csv

호출 수: 에어코리아 구당 1~3번 + 기상청 1번 → 하루 80번 이하 (개발 계정 한도 500번/일)
"""
import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from envdata import airkorea, kma  # noqa: E402
from envdata.service import CSV_PATH, SEOUL_DISTRICTS, TABLE  # noqa: E402


KEYS = ["district", "date"]
VALUES = ["pm10", "pm25", "temp_avg", "humid_avg"]
COLUMNS = KEYS + VALUES + ["pm_source"]


def collect(districts, start: date, end: date, source="all") -> tuple[pd.DataFrame, list[str]]:
    """실측값만 수집한다. 기상청·자치구별 실패는 따로 기록한다."""
    term = "3MONTH" if (date.today() - start).days > 28 else "MONTH"
    failures = []
    weather = pd.DataFrame(columns=["date", "temp_avg", "humid_avg"])
    if source in ("all", "weather"):
        print("기상청 일자료 수집 시작")
        try:
            weather = kma.fetch_asos_daily(start, end)
            weather = weather[["date", "temp_avg", "humid_avg"]]
            weather = weather[(weather["date"] >= start) & (weather["date"] <= end)]
            if weather[["temp_avg", "humid_avg"]].dropna(how="all").empty:
                raise RuntimeError("수집된 유효 기상자료 없음")
            print(f"기상청 일자료 수집 완료: {len(weather)}일")
        except Exception as e:
            failures.append("기상청")
            print(f"기상청 실패: {e}")
            weather = pd.DataFrame(columns=["date", "temp_avg", "humid_avg"])

    frames = []
    for d in districts if source in ("all", "air") else []:
        print(f"  {d}: 에어코리아 수집 시작 ({term})")
        try:
            daily = airkorea.daily_mean(airkorea.fetch_hourly(d, term))
            daily = daily[(daily["date"] >= start) & (daily["date"] <= end)]
            if daily[["pm10", "pm25"]].dropna(how="all").empty:
                raise RuntimeError("수집된 유효 미세먼지 자료 없음")
        except Exception as e:
            failures.append(f"에어코리아 {d}")
            print(f"  {d} 실패: {e}")
            continue
        frames.append(daily.rename(columns={"station": "district"}))
        print(f"  {d}: {len(daily)}일")

    air = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(
        columns=KEYS + ["pm10", "pm25"]
    )
    grid = pd.MultiIndex.from_product(
        [districts, pd.date_range(start, end).date], names=KEYS
    ).to_frame(index=False)
    raw = grid.merge(weather, on="date", how="left").merge(air, on=KEYS, how="left")
    return raw[KEYS + VALUES], failures


def load_existing(districts, start, end, url, key) -> pd.DataFrame:
    """기존 환경값을 읽지 못하면 저장하지 않는다."""
    rows = []
    if url and key:
        offset = 0
        while True:
            query = urllib.parse.urlencode([
                ("select", ",".join(COLUMNS)), ("date", f"gte.{start}"),
                ("date", f"lte.{end}"), ("order", "district.asc,date.asc"),
                ("limit", 500), ("offset", offset),
            ])
            req = urllib.request.Request(
                f"{url.rstrip('/')}/rest/v1/{TABLE}?{query}",
                headers={"apikey": key, "Authorization": f"Bearer {key}"},
            )
            with urllib.request.urlopen(req, timeout=30) as response:
                page = json.loads(response.read())
            if not isinstance(page, list):
                raise RuntimeError("기존 환경 데이터 조회 결과 형식 오류")
            if not page:
                break
            rows.extend(page)
            offset += len(page)
        old = pd.DataFrame(rows, columns=COLUMNS)
    elif CSV_PATH.exists():
        old = pd.read_csv(CSV_PATH, encoding="utf-8-sig").reindex(columns=COLUMNS)
    else:
        return pd.DataFrame(columns=COLUMNS)

    old["date"] = pd.to_datetime(old["date"]).dt.date
    return old[old["district"].isin(districts) & (old["date"] >= start) & (old["date"] <= end)]


def merge_existing(raw: pd.DataFrame, old: pd.DataFrame, source="all") -> pd.DataFrame:
    """새 실측 > 기존 값 > 서울 실측 중앙값. 결측으로 기존 값을 덮지 않는다."""
    new = raw.set_index(KEYS)
    previous = old.drop_duplicates(KEYS, keep="last").set_index(KEYS).reindex(new.index)
    out = new.copy()
    for col in VALUES:
        new[col] = pd.to_numeric(new[col], errors="coerce").astype("float64")
        prior = pd.to_numeric(previous[col], errors="coerce").astype("float64")
        out[col] = new[col].where(new[col].notna(), prior)

    # pm_source는 PM2.5의 출처를 나타낸다. 기존 출처 미상 값도 보존한다.
    out["pm_source"] = previous["pm_source"].astype(object).where(previous["pm25"].notna())
    out.loc[new["pm25"].notna(), "pm_source"] = "district"
    for col in ("pm10", "pm25") if source != "weather" else ():
        observed = new[col].notna()
        if col == "pm25":  # PM10의 기존 출처는 별도 컬럼이 없어 단정하지 않는다.
            observed |= previous["pm_source"].eq("district")
        median = out[col].where(observed).groupby(level="date").transform("median")
        missing = out[col].isna()
        out[col] = out[col].fillna(median)
        if col == "pm25":
            out.loc[missing & out[col].notna(), "pm_source"] = "seoul_median"
    out.loc[out["pm25"].isna(), "pm_source"] = None

    # 완전히 빈 날짜/구는 만들지 않는다.
    out = out.loc[out[VALUES].notna().any(axis=1)]
    return out.reset_index()[COLUMNS]


def save_supabase(df: pd.DataFrame, url: str, key: str):
    rows = json.loads(df.assign(date=df["date"].astype(str)).to_json(orient="records", force_ascii=False))
    for i in range(0, len(rows), 500):
        req = urllib.request.Request(
            f"{url.rstrip('/')}/rest/v1/{TABLE}?on_conflict=district,date",
            data=json.dumps(rows[i:i + 500], ensure_ascii=False).encode(), method="POST",
            headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "Prefer": "resolution=merge-duplicates,return=minimal"})
        urllib.request.urlopen(req, timeout=30).read()
    print(f"Supabase {TABLE}: {len(rows)}행 upsert")


def save_csv(df: pd.DataFrame):
    if CSV_PATH.exists():
        old = pd.read_csv(CSV_PATH, encoding="utf-8-sig")
        old["date"] = pd.to_datetime(old["date"]).dt.date
        df = pd.concat([old, df]).drop_duplicates(["district", "date"], keep="last")
    df = df.sort_values(["district", "date"])
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    print(f"{CSV_PATH.name}: {len(df)}행")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--start", help="기본: 30일 전")
    p.add_argument("--districts", nargs="+", default=SEOUL_DISTRICTS)
    p.add_argument("--source", choices=("all", "weather", "air"), default="all")
    a = p.parse_args()
    end = date.today() - timedelta(days=1)
    start = date.fromisoformat(a.start) if a.start else end - timedelta(days=29)
    print(f"{start} ~ {end}, {len(a.districts)}개 구")
    raw, failures = collect(a.districts, start, end, a.source)
    if not raw[VALUES].notna().any().any():
        raise RuntimeError("새로 수집된 환경값이 없어 기존 데이터는 변경하지 않았습니다.")

    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_KEY")
    if bool(url) != bool(key) or (os.environ.get("GITHUB_ACTIONS") == "true" and not url):
        raise RuntimeError("Supabase 저장 설정이 불완전합니다.")
    old = load_existing(a.districts, start, end, url, key)
    df = merge_existing(raw, old, a.source)
    print(f"대상: {len(raw)}행, 저장 가능: {len(df)}행")
    print(f"새 실측: {raw[VALUES].notna().sum().to_dict()}")
    print(f"결측: {df[VALUES].isna().sum().to_dict()}")
    print(f"PM 출처: {df['pm_source'].value_counts(dropna=False).to_dict()}")
    print("Supabase 저장 시작" if url and key else "CSV 저장 시작")
    save_supabase(df, url, key) if url and key else save_csv(df)
    if failures:
        raise SystemExit("일부 수집 실패 (정상 데이터 저장 완료): " + ", ".join(failures))



if __name__ == "__main__":
    main()
