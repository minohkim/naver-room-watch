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


def check_availability(biz_id, item_id, check_in, check_out):
    url = (
        f"https://m.booking.naver.com/booking/3/bizes/{biz_id}/items/{item_id}"
        f"?area=bmp&lang=ko&theme=place&startDate={check_in}&endDate={check_out}"
    )
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    html = resp.text

    if len(html) < 2000 or "서비스 접속이 원활하지 않습니다" in html:
        raise RuntimeError("네이버 예약 페이지 응답 비정상(차단 의심)")

    sold_out_patterns = [
        r'"isSoldOut"\s*:\s*true',
        r'"isAvailable"\s*:\s*false',
        r'"remainCount"\s*:\s*0\b',
        r"예약마감",
        r"예약이 마감",
        r"선택하신 날짜는 예약이 불가",
    ]
    for pat in sold_out_patterns:
        if re.search(pat, html):
            return False

    available_patterns = [
        r'"isSoldOut"\s*:\s*false',
        r'"isAvailable"\s*:\s*true',
        r'"remainCount"\s*:\s*[1-9]\d*',
        r"예약하기",
    ]
    for pat in available_patterns:
        if re.search(pat, html):
            return True

    raise RuntimeError("페이지 내 예약 가능/마감 상태 키워드를 찾을 수 없음")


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

    new_status = dict(prev_status)
    newly_opened = []
    errors = []

    for room_name, item_id in rooms.items():
        for stay in stays:
            c_in = stay["in"]
            c_out = stay["out"]
            key = f"{room_name}_{c_in}"

            try:
                is_avail = check_availability(biz_id, item_id, c_in, c_out)
                was_avail = prev_status.get(key, False)
                new_status[key] = is_avail

                print(f"[{key}] 이전={was_avail} -> 현재={is_avail}")

                if not was_avail and is_avail:
                    link = build_direct_link(biz_id, item_id, c_in, c_out)
                    newly_opened.append(f"• {room_name} ({c_in} ~ {c_out})\n  {link}")

            except Exception as e:
                print(f"[ERROR] {key}: {e}")
                errors.append(f"{key}: {e}")

            time.sleep(1.5)

    total_checks = len(rooms) * len(stays)
    if len(errors) == total_checks:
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
