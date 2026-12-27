"""기상청 API 두 가지.

1) ASOS 일자료 (기상청_지상(종관, ASOS) 일자료 조회서비스)
   - 과거 날짜의 일평균 기온·습도. 서울은 관측소가 1곳(108)뿐이라 자치구 구분이 없다.
   - 백필용. 어제 날짜까지만 조회된다.
2) 초단기실황 (기상청_단기예보 조회서비스 getUltraSrtNcst)
   - 지금 이 시각의 관측값을 5km 격자(nx, ny) 단위로 준다 → 자치구 단위.
   - 앱에서 셀카를 찍을 때마다 호출해 함께 저장한다.
"""
import math
import os
import time
from datetime import date, datetime, timedelta

import pandas as pd
import requests

from ._http import get_items, request_error

ASOS_URL = "https://apis.data.go.kr/1360000/AsosDalyInfoService/getWthrDataList"
HUB_ASOS_URL = "https://apihub.kma.go.kr/api/typ01/url/kma_sfcdd3.php"
NCST_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
SEOUL_STN = 108


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------- 1) ASOS 일자료 ----------

def _fetch_portal_daily(start: date, end: date, stn_id: int) -> pd.DataFrame:
    """start~end(포함) 일평균 기온·최저/최고기온·평균/최저 습도·강수량."""
    items, _ = get_items(ASOS_URL, {
        "dataType": "JSON", "numOfRows": 999, "pageNo": 1,
        "dataCd": "ASOS", "dateCd": "DAY", "stnIds": stn_id,
        "startDt": start.strftime("%Y%m%d"), "endDt": end.strftime("%Y%m%d"),
    })
    df = pd.DataFrame([{
        "date": pd.to_datetime(it.get("tm")).date(),
        "temp_avg": _num(it.get("avgTa")),
        "temp_min": _num(it.get("minTa")),
        "temp_max": _num(it.get("maxTa")),
        "humid_avg": _num(it.get("avgRhm")),
        "humid_min": _num(it.get("minRhm")),
        "rain_mm": _num(it.get("sumRn")) or 0.0,
    } for it in items])
    return df


HUB_FIELDS = (
    "TM STN WS_AVG WR_DAY WD_MAX WS_MAX WS_MAX_TM WD_INS WS_INS WS_INS_TM "
    "TA_AVG TA_MAX TA_MAX_TM TA_MIN TA_MIN_TM TD_AVG TS_AVG TG_MIN "
    "HM_AVG HM_MIN HM_MIN_TM PV_AVG EV_S EV_L FG_DUR PA_AVG PS_AVG "
    "PS_MAX PS_MAX_TM PS_MIN PS_MIN_TM CA_TOT SS_DAY SS_DUR SS_CMB SI_DAY "
    "SI_60M_MAX SI_60M_MAX_TM RN_DAY RN_D99 RN_DUR RN_60M_MAX RN_60M_MAX_TM "
    "RN_10M_MAX RN_10M_MAX_TM RN_POW_MAX RN_POW_MAX_TM SD_NEW SD_NEW_TM "
    "SD_MAX SD_MAX_TM TE_05 TE_10 TE_15 TE_30 TE_50"
).split()
DAILY_COLUMNS = ["date", "temp_avg", "temp_min", "temp_max", "humid_avg", "humid_min", "rain_mm"]


def _hub_number(value, low, high):
    value = _num(value)
    return value if value is not None and math.isfinite(value) and low <= value <= high else None


def parse_hub_daily(body: str, start: date, end: date, stn_id: int) -> pd.DataFrame:
    """API허브 ASOS 일자료의 헤더/값을 읽는다. 결측 코드와 다른 지점은 제외한다."""
    fields = None
    rows = []
    required = {"STN", "TA_AVG", "TA_MIN", "TA_MAX", "HM_AVG", "HM_MIN", "RN_DAY"}
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        comment = line.startswith("#")
        line = line.lstrip("#").strip()
        tokens = [v.strip() for v in line.split(",")] if "," in line else line.split()
        if not tokens:
            continue
        labels = [v.upper() for v in tokens]
        if required.issubset(labels):
            fields = labels
            continue
        if comment or not (len(tokens[0]) in (8, 12) and tokens[0].isdigit()):
            continue

        # 명세와 다른 형식은 임의의 열 위치로 추정하지 않는다.
        columns = fields or HUB_FIELDS
        if len(tokens) != len(columns):
            continue
        try:
            day = datetime.strptime(tokens[0][:8], "%Y%m%d").date()
            data = dict(zip(columns, tokens))
            if int(data["STN"]) != stn_id or not start <= day <= end:
                continue
        except (ValueError, KeyError):
            continue
        row = {
            "date": day,
            "temp_avg": _hub_number(data.get("TA_AVG"), -80, 60),
            "temp_min": _hub_number(data.get("TA_MIN"), -80, 60),
            "temp_max": _hub_number(data.get("TA_MAX"), -80, 60),
            "humid_avg": _hub_number(data.get("HM_AVG"), 0, 100),
            "humid_min": _hub_number(data.get("HM_MIN"), 0, 100),
            "rain_mm": _hub_number(data.get("RN_DAY"), 0, 3000),
        }
        if row["temp_avg"] is not None or row["humid_avg"] is not None:
            rows.append(row)
    return pd.DataFrame(rows, columns=DAILY_COLUMNS).drop_duplicates("date").sort_values("date")


def _fetch_hub_daily(start: date, end: date, stn_id: int, key: str) -> pd.DataFrame:
    """API허브 공식 ASOS 기간 조회(서울 108). 인증키나 응답 본문은 로그에 쓰지 않는다."""
    frames = []
    current = start
    while current <= end:
        last = min(current + timedelta(days=30), end)
        params = {"tm1": current.strftime("%Y%m%d"), "tm2": last.strftime("%Y%m%d"),
                  "stn": stn_id, "help": 1, "authKey": key}
        for attempt in range(3):
            try:
                response = requests.get(HUB_ASOS_URL, params=params, timeout=20)
                response.raise_for_status()
                break
            except requests.RequestException as e:
                detail = request_error(e)
                print(f"기상청 API허브 요청 실패 ({attempt + 1}/3): {detail}")
                status = e.response.status_code if e.response is not None else None
                if attempt == 2 or (status is not None and 400 <= status < 500 and status != 429):
                    raise RuntimeError(f"기상청 API허브: {detail}") from None
                time.sleep(2 * (attempt + 1))
        frame = parse_hub_daily(response.text, current, last, stn_id)
        if frame.empty:
            raise RuntimeError("기상청 API허브: 유효한 관측자료가 없거나 응답 형식이 다릅니다.")
        frames.append(frame)
        current = last + timedelta(days=1)
    return pd.concat(frames, ignore_index=True).sort_values("date")


def fetch_asos_daily(start: date, end: date, stn_id: int = SEOUL_STN) -> pd.DataFrame:
    """API허브 키가 설정되면 먼저 사용하고, 실패하면 공공데이터포털을 시도한다."""
    end = min(end, date.today() - timedelta(days=1))
    if start > end:
        return pd.DataFrame(columns=DAILY_COLUMNS)
    key = os.environ.get("KMA_API_HUB_KEY")
    if key:
        try:
            print("기상청 API허브 ASOS 일자료 요청")
            frame = _fetch_hub_daily(start, end, stn_id, key)
            print(f"기상청 API허브 수집: {len(frame)}일 / {(end - start).days + 1}일 요청")
            return frame
        except RuntimeError as e:
            print(f"{e}; 공공데이터포털 ASOS로 재시도")
    return _fetch_portal_daily(start, end, stn_id)


# ---------- 2) 초단기실황 ----------

def latlon_to_grid(lat: float, lon: float) -> tuple[int, int]:
    """위경도 → 기상청 동네예보 격자(nx, ny). 기상청 공개 LCC 변환식."""
    RE, GRID = 6371.00877, 5.0
    SLAT1, SLAT2, OLON, OLAT, XO, YO = 30.0, 60.0, 126.0, 38.0, 43, 136
    D = math.pi / 180.0
    re = RE / GRID
    s1, s2, olon, olat = SLAT1 * D, SLAT2 * D, OLON * D, OLAT * D
    sn = math.log(math.cos(s1) / math.cos(s2)) / math.log(
        math.tan(math.pi * 0.25 + s2 * 0.5) / math.tan(math.pi * 0.25 + s1 * 0.5))
    sf = math.tan(math.pi * 0.25 + s1 * 0.5) ** sn * math.cos(s1) / sn
    ro = re * sf / math.tan(math.pi * 0.25 + olat * 0.5) ** sn
    ra = re * sf / math.tan(math.pi * 0.25 + lat * D * 0.5) ** sn
    theta = lon * D - olon
    theta = (theta + math.pi) % (2 * math.pi) - math.pi
    theta *= sn
    nx = int(ra * math.sin(theta) + XO + 0.5)
    ny = int(ro - ra * math.cos(theta) + YO + 0.5)
    return nx, ny


def fetch_now(nx: int, ny: int, at: datetime | None = None) -> dict:
    """촬영 시각의 기온·습도·1시간 강수. 매시 정각 자료가 약 40분 뒤에 올라온다."""
    at = at or datetime.now()
    base = at - timedelta(minutes=45)
    base = base.replace(minute=0, second=0, microsecond=0)
    items, _ = get_items(NCST_URL, {
        "dataType": "JSON", "numOfRows": 20, "pageNo": 1,
        "base_date": base.strftime("%Y%m%d"), "base_time": base.strftime("%H%M"),
        "nx": nx, "ny": ny,
    })
    by_cat = {it["category"]: _num(it.get("obsrValue")) for it in items}
    return {
        "observed_at": base.isoformat(timespec="minutes"),
        "nx": nx, "ny": ny,
        "temp": by_cat.get("T1H"),
        "humid": by_cat.get("REH"),
        "rain_1h": by_cat.get("RN1"),
    }
