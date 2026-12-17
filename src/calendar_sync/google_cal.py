"""Google Calendar API 側の読み書き。

変換（API の辞書 ⇔ モデル）は純粋関数にしてテストする。
書き込み系は、直前に予定を取り直して印を確認してから実行する。
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from .model import (
    GOOGLE_MARK_KEY,
    GOOGLE_SRC_CAL_KEY,
    GOOGLE_SRC_ID_KEY,
    GOOGLE_TARGET_KEY,
    MARK_VALUE,
    CopyContent,
    CopyEvent,
    SourceEvent,
    TimeSpan,
)
from .planner import CalendarSnapshot

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
]
_MARK_KEYS = (GOOGLE_MARK_KEY, GOOGLE_SRC_CAL_KEY, GOOGLE_SRC_ID_KEY, GOOGLE_TARGET_KEY)
# 空き時間を表さない種類の予定は複製しない
_NON_BLOCKING_TYPES = {"workingLocation", "birthday"}


class NotManagedError(RuntimeError):
    """書き込み直前の確認で、印付きのコピーでないと分かった。"""


# --- 変換（純粋関数）------------------------------------------------------


def _parse_when(when: dict, tz: ZoneInfo) -> date | datetime:
    if "date" in when:
        return date.fromisoformat(when["date"])
    dt = datetime.fromisoformat(when["dateTime"])
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(when.get("timeZone") or tz.key))
    return dt


def parse_span(item: dict, tz: ZoneInfo) -> TimeSpan:
    start = _parse_when(item["start"], tz)
    end = _parse_when(item["end"], tz)
    return TimeSpan(start=start, end=end, all_day="date" in item["start"])


def marker_of(item: dict) -> dict[str, str]:
    priv = (item.get("extendedProperties") or {}).get("private") or {}
    return {k: priv[k] for k in _MARK_KEYS if k in priv}


def is_managed(item: dict) -> bool:
    m = marker_of(item)
    return m.get(GOOGLE_MARK_KEY) == MARK_VALUE and all(k in m for k in _MARK_KEYS)


def _has_extras(item: dict, check_reminders: bool = True) -> bool:
    """コピーに決して付けないもの（参加者・会議リンク・添付・通知）が付いているか。

    通知（reminders）は API で読み書きしている利用者ごとの値なので、
    サービスアカウントから見た値はカレンダーの持ち主の通知を表さない。その場合は見ない。
    """
    reminders = item.get("reminders") or {}
    return bool(
        item.get("attendees")
        or item.get("hangoutLink")
        or item.get("conferenceData")
        or item.get("attachments")
        or (check_reminders and (reminders.get("useDefault", True) or reminders.get("overrides")))
    )


def _excluded(item: dict) -> bool:
    """キャンセル・辞退・勤務場所・誕生日。どのルールでも複製しない。"""
    if item.get("status") == "cancelled":
        return True
    if item.get("eventType") in _NON_BLOCKING_TYPES:
        return True
    return any(a.get("self") and a.get("responseStatus") == "declined" for a in item.get("attendees") or [])


def _is_free(item: dict) -> bool:
    return item.get("transparency") == "transparent"


def _is_busy(item: dict) -> bool:
    return not _excluded(item) and not _is_free(item)


def classify(cal_key: str, items: list[dict], tz: ZoneInfo, check_reminders: bool = True) -> CalendarSnapshot:
    snap = CalendarSnapshot(key=cal_key)
    for item in items:
        if item.get("status") == "cancelled" and "start" not in item:
            continue
        marker = marker_of(item)
        if marker:
            if is_managed(item):
                snap.copies.append(
                    CopyEvent(
                        cal=cal_key,
                        ref=item["id"],
                        src_cal=marker[GOOGLE_SRC_CAL_KEY],
                        src_hash=marker[GOOGLE_SRC_ID_KEY],
                        target=marker[GOOGLE_TARGET_KEY],
                        span=parse_span(item, tz),
                        title=item.get("summary", ""),
                        description=item.get("description", ""),
                        location=item.get("location", ""),
                        free=_is_free(item),
                        has_extras=_has_extras(item, check_reminders),
                        color=item.get("colorId"),
                    )
                )
            else:
                # 印の一部だけがある。元予定ともコピーとも断定せず、触らない。
                snap.ambiguous += 1
            continue
        snap.originals.append(
            SourceEvent(
                cal=cal_key,
                key=item["id"],
                span=parse_span(item, tz),
                busy=_is_busy(item),
                free=not _excluded(item) and _is_free(item),
                ical_uid=item.get("iCalUID"),
                title=item.get("summary", ""),
                description=item.get("description", ""),
                location=item.get("location", ""),
                color=item.get("colorId"),
            )
        )
    return snap


def _when(v: date | datetime, all_day: bool, tz: ZoneInfo) -> dict:
    if all_day:
        return {"date": v.isoformat()}
    return {"dateTime": v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "timeZone": tz.key}


def build_copy_body(
    span: TimeSpan, content: CopyContent, *, target: str, src_cal: str, src_hash: str, tz: ZoneInfo
) -> dict:
    """コピーの本文。参加者・会議リンク・添付・通知は常に入れない。

    busy ルールでは content は「予定あり」だけなので、説明・場所も入らない。
    """
    body = {
        "summary": content.title,
        "start": _when(span.start, span.all_day, tz),
        "end": _when(span.end, span.all_day, tz),
        "transparency": "transparent" if content.free else "opaque",
        "reminders": {"useDefault": False, "overrides": []},
        "extendedProperties": {
            "private": {
                GOOGLE_MARK_KEY: MARK_VALUE,
                GOOGLE_SRC_CAL_KEY: src_cal,
                GOOGLE_SRC_ID_KEY: src_hash,
                GOOGLE_TARGET_KEY: target,
            }
        },
    }
    if content.description:
        body["description"] = content.description
    if content.location:
        body["location"] = content.location
    return body


# --- API 接続 -------------------------------------------------------------


def service_account_email(info: dict) -> str:
    """サービスアカウント鍵 JSON を確かめ、カレンダー共有に使うメールアドレスを返す。"""
    if info.get("type") != "service_account" or not info.get("client_email") or not info.get("private_key"):
        raise ValueError("サービスアカウントの鍵 JSON ではありません（type / client_email / private_key がない）")
    return info["client_email"]


def load_credentials(account: str, auth: str = "oauth"):
    if auth == "service_account":
        from google.oauth2 import service_account

        from .secrets import get_secret, google_service_account_item

        info = json.loads(get_secret(google_service_account_item(account)))
        # 共有されたカレンダーの予定を読み書きするだけなので、予定のスコープだけを使う
        return service_account.Credentials.from_service_account_info(info, scopes=[SCOPES[0]])

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    from .secrets import get_secret, google_token_item, set_secret

    info = json.loads(get_secret(google_token_item(account)))
    creds = Credentials.from_authorized_user_info(info, SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            set_secret(google_token_item(account), creds.to_json())
        else:
            raise RuntimeError(f"Google アカウント {account} のトークンが無効です。`calendar-sync auth google {account}` で再認可してください")
    return creds


def authorize(account: str) -> None:
    """ブラウザで OAuth 同意を行い、トークンをキーチェーンへ保存する（利用者が手動で実行する）。"""
    from google_auth_oauthlib.flow import InstalledAppFlow

    from .secrets import GOOGLE_CLIENT_ITEM, get_secret, google_token_item, set_secret

    client_config = json.loads(get_secret(GOOGLE_CLIENT_ITEM))
    flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline", open_browser=True)
    if not creds.refresh_token:
        raise RuntimeError("refresh_token を取得できませんでした。Google アカウントの「サードパーティ アクセス」から一度削除して再実行してください")
    set_secret(google_token_item(account), creds.to_json())


def build_service(account: str, auth: str = "oauth"):
    from googleapiclient.discovery import build

    return build("calendar", "v3", credentials=load_credentials(account, auth), cache_discovery=False)


class GoogleCalendar:
    def __init__(self, key: str, account: str, calendar_id: str, tz: ZoneInfo, service=None, auth: str = "oauth"):
        self.key = key
        self.calendar_id = calendar_id
        self.tz = tz
        self.check_reminders = auth != "service_account"
        self._svc = service if service is not None else build_service(account, auth)

    def fetch(self, start: datetime, end: datetime) -> CalendarSnapshot:
        items: list[dict] = []
        page_token = None
        while True:
            resp = (
                self._svc.events()
                .list(
                    calendarId=self.calendar_id,
                    timeMin=start.isoformat(),
                    timeMax=end.isoformat(),
                    singleEvents=True,
                    showDeleted=False,
                    maxResults=2500,
                    pageToken=page_token,
                )
                .execute()
            )
            items.extend(resp.get("items", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return classify(self.key, items, self.tz, self.check_reminders)

    def _get_managed(self, event_id: str) -> dict:
        item = self._svc.events().get(calendarId=self.calendar_id, eventId=event_id).execute()
        if not is_managed(item):
            raise NotManagedError(f"[{self.key}] {event_id} は印付きのコピーではないため変更しません")
        return item

    def create(self, span: TimeSpan, content: CopyContent, *, src_cal: str, src_hash: str) -> None:
        body = build_copy_body(span, content, target=self.key, src_cal=src_cal, src_hash=src_hash, tz=self.tz)
        self._svc.events().insert(calendarId=self.calendar_id, body=body, sendUpdates="none").execute()

    def update(self, copy: CopyEvent, span: TimeSpan, content: CopyContent) -> None:
        current = self._get_managed(copy.ref)
        body = build_copy_body(
            span, content, target=self.key, src_cal=copy.src_cal, src_hash=copy.src_hash, tz=self.tz
        )
        # 利用者がコピーに付けた色は、会社へ出すかどうかの目印にもなるので残す
        if current.get("colorId"):
            body["colorId"] = current["colorId"]
        # update は全置換なので、誰かが足した説明・場所・参加者も消える
        self._svc.events().update(
            calendarId=self.calendar_id, eventId=copy.ref, body=body, sendUpdates="none"
        ).execute()

    def delete(self, copy: CopyEvent) -> None:
        self._get_managed(copy.ref)
        self._svc.events().delete(calendarId=self.calendar_id, eventId=copy.ref, sendUpdates="none").execute()


def list_calendars(account: str, auth: str = "oauth") -> list[tuple[str, str, str]]:
    svc = build_service(account, auth)
    out = []
    page_token = None
    while True:
        resp = svc.calendarList().list(pageToken=page_token).execute()
        for c in resp.get("items", []):
            out.append((c["id"], c.get("summary", ""), c.get("accessRole", "")))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out
