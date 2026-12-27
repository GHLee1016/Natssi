import os
import time
from urllib.parse import urlsplit

import requests


def service_key() -> str:
    key = os.environ.get("DATA_GO_KR_KEY")
    if not key:
        raise RuntimeError(
            "환경변수 DATA_GO_KR_KEY가 없습니다. 공공데이터포털 마이페이지의 "
            "'일반 인증키(Decoding)' 값을 넣어 주세요."
        )
    return key


def request_error(e: requests.RequestException) -> str:
    """요청 URL이나 인증키 없이 연결/시간 초과/응답 오류만 기록한다."""
    if e.response is not None:
        return f"{type(e).__name__} HTTP {e.response.status_code}"
    reason = getattr(e.args[0], "reason", None) if e.args else None
    return f"{type(e).__name__} / {type(reason).__name__}" if reason is not None else type(e).__name__


def get_items(url: str, params: dict, timeout: int = 15) -> tuple[list[dict], int]:
    """data.go.kr JSON 응답에서 (items, totalCount)를 꺼낸다. 오류 코드면 예외."""
    key = service_key()
    params = {"serviceKey": key, **params}
    endpoint = urlsplit(url).path
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, timeout=timeout)
            r.raise_for_status()
            break
        except requests.RequestException as e:
            detail = request_error(e)
            print(f"API 요청 실패 ({attempt + 1}/3): {endpoint}: {detail}")
            status = e.response.status_code if e.response is not None else None
            if attempt == 2 or (status is not None and 400 <= status < 500 and status != 429):
                raise RuntimeError(f"{endpoint}: {detail}") from None
            time.sleep(2 * (attempt + 1))
    try:
        data = r.json()
    except ValueError:
        # 키 오류 등은 JSON 대신 XML로 돌아오는 경우가 많다
        raise RuntimeError(f"{endpoint}: JSON이 아닌 응답 (HTTP {r.status_code})") from None

    if "OpenAPI_ServiceResponse" in data:  # 키 미등록 등 게이트웨이 오류
        h = data["OpenAPI_ServiceResponse"].get("cmmMsgHeader", {})
        raise RuntimeError(f"{endpoint}: API 게이트웨이 오류 코드 {h.get('returnReasonCode', 'unknown')}")
    resp = data.get("response", data)
    header = resp.get("header", {})
    code = str(header.get("resultCode", "00"))
    if code not in ("00", "0"):
        if code == "03":  # NO_DATA
            return [], 0
        raise RuntimeError(f"{endpoint}: API 오류 코드 {code}")

    body = resp.get("body", {})
    items = body.get("items", [])
    if isinstance(items, dict):  # 기상청은 items.item, 에어코리아는 items 리스트
        items = items.get("item", [])
    if isinstance(items, dict):
        items = [items]
    return items or [], int(body.get("totalCount", 0) or 0)
