import os
import re
import json
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
import requests

KST = timezone(timedelta(hours=9))
STATE_FILE = "state.json"
CONFIG_FILE = "config.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": "https://m.place.naver.com/",
}


def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def build_direct_link(biz_id, item_id, check_in, check_out):
    start_dt = urllib.parse.quote(f"{check_in}T15:00:00+09:00")
    end_dt = urllib.parse.quote(f"{check_out}T11:00:00+09:00")
    return (
        f"https://m.booking.naver.com/booking/3/bizes/{biz_id}/items/{item_id}"
        f"?area=bmp&lang=ko&service-target=map-pc&theme=place"
        f"&startDate={check_in}&startDateTime={start_dt}"
        f"&endDate={check_out}&endDateTime={end_dt}"
    )


def send_telegram(message):
    token = os.environ.get("TG_TOKEN")
    chat_id = os.environ.get("TG_CHAT_ID")
    if not token or not chat_id:
        print("[WARN] TG_TOKEN 또는 TG_CHAT_ID 환경변수가 없습니다.")
        print(message)
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()


GRAPHQL_URL = "https://m.booking.naver.com/graphql?opName=schedule"
SCHEDULE_QUERY = """
query schedule($scheduleParams: ScheduleParams) {
  schedule(input: $scheduleParams) {
    bizItemSchedule {
      daily {
        date
        summary {
          dateKey
          bookingCount
          stock
          isBusinessDay
          isSaleDay
        }
      }
    }
  }
}
"""
# 숙박(booking/3) 업체 유형
BUSINESS_TYPE_ID = 3

_schedule_cache = {}


def fetch_daily_schedule(biz_id, item_id, start_date, end_date):
    """객실(item)의 날짜별 재고 정보를 네이버 예약 GraphQL에서 가져온다.
    반환: {"2026-12-24": {"stock":1, "bookingCount":0, ...}, ...}
    한 번 실행(run) 안에서는 객실당 1회만 호출하도록 캐시한다."""
    cache_key = (item_id, start_date, end_date)
    if cache_key in _schedule_cache:
        return _schedule_cache[cache_key]

    headers = dict(HEADERS)
    headers.update({
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://m.booking.naver.com",
        "Referer": f"https://m.booking.naver.com/booking/3/bizes/{biz_id}/items/{item_id}",
    })
    params = {
        "businessId": str(biz_id),
        "bizItemId": str(item_id),
        "businessTypeId": BUSINESS_TYPE_ID,
        "startDateTime": f"{start_date}T00:00:00+09:00",
        "endDateTime": f"{end_date}T23:59:59+09:00",
    }
    payload = {
        "operationName": "schedule",
        "variables": {"scheduleParams": params},
        "query": SCHEDULE_QUERY,
    }
    resp = requests.post(GRAPHQL_URL, headers=headers, json=payload, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get("errors"):
        raise RuntimeError(f"GraphQL 오류: {str(data['errors'])[:200]}")
    try:
        daily = data["data"]["schedule"]["bizItemSchedule"]["daily"]["date"]
    except (KeyError, TypeError):
        raise RuntimeError("네이버 예약 응답 구조가 예상과 다름(구조 변경 의심)")
    if not isinstance(daily, dict) or not daily:
        raise RuntimeError("날짜별 일정 데이터가 비어 있음")
    _schedule_cache[cache_key] = daily
    return daily


def night_dates(check_in, check_out):
    d = datetime.strptime(check_in, "%Y-%m-%d")
    end = datetime.strptime(check_out, "%Y-%m-%d")
    while d < end:
        yield d.strftime("%Y-%m-%d")
        d += timedelta(days=1)


def remain_count(day):
    stock = day.get("stock") or 0
    booked = (day.get("bookingCount") or 0) + (day.get("occupiedBookingCount") or 0)
    return stock - booked


def check_availability(biz_id, item_id, check_in, check_out, range_start=None, range_end=None):
    """check_in ~ check_out(체크아웃일 제외) 모든 숙박일이
    영업일·판매일이고 잔여 객실이 1개 이상이면 True."""
    daily = fetch_daily_schedule(biz_id, item_id, range_start or check_in, range_end or check_out)
    for d in night_dates(check_in, check_out):
        day = daily.get(d)
        if day is None:
            raise RuntimeError(f"{d} 일정 데이터 없음")
        remain = remain_count(day)
        print(f"    - {item_id} {d}: 영업={day.get('isBusinessDay')} 판매={day.get('isSaleDay')} "
              f"재고={day.get('stock')} 예약={day.get('bookingCount')} 점유={day.get('occupiedBookingCount')} → 잔여={remain}")
        if not day.get("isBusinessDay") or not day.get("isSaleDay") or remain <= 0:
            return False
    return True


def main():
    now_kst = datetime.now(KST)
    if now_kst.strftime("%Y-%m-%d") > "2026-12-31":
        print("감시 종료일(2026-12-31)이 지나 종료합니다.")
        return

    config = load_json(CONFIG_FILE, {})
    state = load_json(STATE_FILE, {"status": {}, "fail_streak": 0})
    prev_status = state.get("status", {})
    fail_streak = state.get("fail_streak", 0)

    biz_id = config["biz_id"]
    rooms = config["rooms"]
    stays = config["stays"]

    range_start = min(s["in"] for s in stays)
    range_end = max(s["out"] for s in stays)
    today = now_kst.strftime("%Y-%m-%d")

    new_status = dict(prev_status)
    newly_opened = []
    errors = []

    for room_name, item_id in rooms.items():
        for stay in stays:
            c_in = stay["in"]
            c_out = stay["out"]
            key = f"{room_name}_{c_in}"
            if c_in < today:
                continue  # 이미 지난 체크인 날짜는 조회하지 않음

            try:
                is_avail = check_availability(biz_id, item_id, c_in, c_out, range_start, range_end)
                was_avail = prev_status.get(key, False)
                new_status[key] = is_avail

                print(f"[{key}] 이전={was_avail} -> 현재={is_avail}")

                if not was_avail and is_avail:
                    link = build_direct_link(biz_id, item_id, c_in, c_out)
                    newly_opened.append(f"• {room_name} ({c_in} ~ {c_out})\n  {link}")

            except Exception as e:
                print(f"[ERROR] {key}: {e}")
                errors.append(f"{key}: {e}")

        time.sleep(1.0)  # 객실 단위로만 요청하므로 객실 사이에만 쉼

    total_checks = len(rooms) * len([s for s in stays if s["in"] >= today])
    if total_checks and len(errors) == total_checks:
        fail_streak += 1
        state["fail_streak"] = fail_streak
        save_json(STATE_FILE, state)
        if fail_streak == 3:
            send_telegram(
                "⚠️ [네이버 예약 감시 오류]\n"
                "연속 3회 전체 조회에 실패했습니다. IP 차단 또는 페이지 구조 변경 여부를 확인해 주세요.\n"
                f"원인 예시: {errors[0]}"
            )
        return

    state["fail_streak"] = 0
    state["status"] = new_status
    save_json(STATE_FILE, state)

    if newly_opened:
        header = f"🔔 [빈방 알림] 예약 가능 객실 발견 ({now_kst.strftime('%m-%d %H:%M')})\n\n"
        send_telegram(header + "\n\n".join(newly_opened))


if __name__ == "__main__":
    main()
