"""iCloud カレンダー（CalDAV）側の読み書き。

コピーの印は2重: VEVENT の X-CALSYNC-* プロパティ と UID の接頭辞 "calsync-"。
- どちらか片方でもあれば複製元にしない（ループ防止を優先）
- 両方そろっているものだけを更新・削除の対象にする（誤削除防止を優先）
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import recurring_ical_events
from icalendar import Calendar, Event

from .model import (
    ICAL_MARK_PROP,
    ICAL_SRC_CAL_PROP,
    ICAL_SRC_ID_PROP,
    ICAL_TARGET_PROP,
    ICAL_UID_PREFIX,
    MARK_VALUE,
    CopyContent,
    CopyEvent,
    SourceEvent,
    TimeSpan,
    icloud_copy_uid,
)
from .planner import CalendarSnapshot

log = logging.getLogger(__name__)

ICLOUD_CALDAV_URL = "https://caldav.icloud.com"
_MARK_PROPS = (ICAL_MARK_PROP, ICAL_SRC_CAL_PROP, ICAL_SRC_ID_PROP, ICAL_TARGET_PROP)
# コピーに決して付けないもの（参加者・URL・会議・地図位置・添付）。VALARM（通知）も同様。
_EXTRA_PROPS = ("ATTENDEE", "ORGANIZER", "URL", "CONFERENCE", "X-APPLE-STRUCTURED-LOCATION", "ATTACH")


class NotManagedError(RuntimeError):
    pass


# --- 変換（純粋関数）------------------------------------------------------


def _to_value(v, tz: ZoneInfo) -> date | datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo is not None else v.replace(tzinfo=tz)  # floating は設定のタイムゾーンで解釈
    return v


def span_of(ev, tz: ZoneInfo) -> TimeSpan:
    start = ev.get("DTSTART").dt
    all_day = not isinstance(start, datetime)
    if ev.get("DTEND") is not None:
        end = ev.get("DTEND").dt
    elif ev.get("DURATION") is not None:
        end = start + ev.get("DURATION").dt
    else:
        end = start + timedelta(days=1) if all_day else start
    if all_day and isinstance(end, datetime):
        end = end.date()
    return TimeSpan(start=_to_value(start, tz), end=_to_value(end, tz), all_day=all_day)


def _markers(ev) -> dict[str, str]:
    return {p: str(ev.get(p)) for p in _MARK_PROPS if ev.get(p) is not None}


def is_managed_ical(text: str | bytes) -> bool:
    cal = Calendar.from_ical(text)
    events = list(cal.walk("VEVENT"))
    if len(events) != 1:
        return False
    ev = events[0]
    m = _markers(ev)
    return (
        m.get(ICAL_MARK_PROP) == MARK_VALUE
        and all(p in m for p in _MARK_PROPS)
        and str(ev.get("UID", "")).startswith(ICAL_UID_PREFIX)
        and ev.get("RRULE") is None
    )


def _has_extras(ev) -> bool:
    return any(ev.get(p) is not None for p in _EXTRA_PROPS) or bool(ev.walk("VALARM"))


def _declined(ev, own_emails: set[str]) -> bool:
    attendees = ev.get("ATTENDEE")
    if attendees is None:
        return False
    if not isinstance(attendees, list):
        attendees = [attendees]
    for a in attendees:
        addr = str(a).lower().removeprefix("mailto:")
        if addr in own_emails and str(a.params.get("PARTSTAT", "")).upper() == "DECLINED":
            return True
    return False


def _excluded(ev, own_emails: set[str]) -> bool:
    """キャンセル・辞退。どのルールでも複製しない。"""
    return str(ev.get("STATUS", "")).upper() == "CANCELLED" or _declined(ev, own_emails)


def _is_free(ev) -> bool:
    return str(ev.get("TRANSP", "OPAQUE")).upper() == "TRANSPARENT"


def _is_busy(ev, own_emails: set[str]) -> bool:
    return not _excluded(ev, own_emails) and not _is_free(ev)


def _instance_key(ev, recurring: bool) -> str:
    """元予定のID。単発の予定は UID だけにする（時間を動かしても同じIDのまま＝コピーは更新で追従）。

    recurring_ical_events は単発の予定にも RECURRENCE-ID を付けて返すため、
    元のリソースが繰り返しかどうかで判断する。繰り返しの回は UID + 元の開始日時。
    """
    uid = str(ev.get("UID", ""))
    rid = ev.get("RECURRENCE-ID")
    if not recurring or rid is None:
        return uid
    v = rid.dt
    if isinstance(v, datetime) and v.tzinfo is not None:
        v = v.astimezone(timezone.utc)
    return f"{uid}|{v.isoformat()}"


def classify_objects(
    cal_key: str,
    objects: list[tuple[str, str | bytes]],
    start: datetime,
    end: datetime,
    tz: ZoneInfo,
    own_emails: set[str] | None = None,
) -> CalendarSnapshot:
    """CalDAV のリソース（URL, iCalendar 本文）を、元予定・コピー・不明に分ける。"""
    own = {e.lower() for e in (own_emails or set())}
    snap = CalendarSnapshot(key=cal_key)
    for url, text in objects:
        cal = Calendar.from_ical(text)
        vevents = list(cal.walk("VEVENT"))
        if not vevents:
            continue
        any_marker = any(_markers(e) or str(e.get("UID", "")).startswith(ICAL_UID_PREFIX) for e in vevents)
        if any_marker:
            if is_managed_ical(text):
                ev = vevents[0]
                m = _markers(ev)
                snap.copies.append(
                    CopyEvent(
                        cal=cal_key,
                        ref=url,
                        src_cal=m[ICAL_SRC_CAL_PROP],
                        src_hash=m[ICAL_SRC_ID_PROP],
                        target=m[ICAL_TARGET_PROP],
                        span=span_of(ev, tz),
                        title=str(ev.get("SUMMARY", "")),
                        description=str(ev.get("DESCRIPTION", "")),
                        location=str(ev.get("LOCATION", "")),
                        free=_is_free(ev),
                        has_extras=_has_extras(ev),
                    )
                )
            else:
                snap.ambiguous += 1
            continue
        recurring = any(
            e.get("RRULE") is not None or e.get("RDATE") is not None or e.get("RECURRENCE-ID") is not None
            for e in vevents
        )
        for inst in recurring_ical_events.of(cal).between(start, end):
            snap.originals.append(
                SourceEvent(
                    cal=cal_key,
                    key=_instance_key(inst, recurring),
                    span=span_of(inst, tz),
                    busy=_is_busy(inst, own),
                    free=not _excluded(inst, own) and _is_free(inst),
                    ical_uid=str(inst.get("UID")) if inst.get("UID") else None,
                    title=str(inst.get("SUMMARY", "")),
                    description=str(inst.get("DESCRIPTION", "")),
                    location=str(inst.get("LOCATION", "")),
                )
            )
    return snap


def build_copy_ical(
    span: TimeSpan, content: CopyContent, *, uid: str, target: str, src_cal: str, src_hash: str
) -> bytes:
    """コピーの iCalendar。参加者・URL・VALARM（通知）は常に入れない。

    busy ルールでは content は「予定あり」だけなので、説明・場所も入らない。
    """
    cal = Calendar()
    cal.add("PRODID", "-//calendar-sync//local//JA")
    cal.add("VERSION", "2.0")
    ev = Event()
    ev.add("UID", uid)
    ev.add("DTSTAMP", datetime.now(timezone.utc))
    ev.add("DTSTART", span.start)
    ev.add("DTEND", span.end)
    ev.add("SUMMARY", content.title)
    if content.description:
        ev.add("DESCRIPTION", content.description)
    if content.location:
        ev.add("LOCATION", content.location)
    ev.add("TRANSP", "TRANSPARENT" if content.free else "OPAQUE")
    ev.add(ICAL_MARK_PROP, MARK_VALUE)
    ev.add(ICAL_SRC_CAL_PROP, src_cal)
    ev.add(ICAL_SRC_ID_PROP, src_hash)
    ev.add(ICAL_TARGET_PROP, target)
    cal.add_component(ev)
    return cal.to_ical()


# --- CalDAV 接続 ----------------------------------------------------------


def connect(username: str, account: str):
    import caldav

    from .secrets import get_secret, icloud_password_item

    return caldav.DAVClient(url=ICLOUD_CALDAV_URL, username=username, password=get_secret(icloud_password_item(account)))


def list_calendars(username: str, account: str) -> list[tuple[str, str]]:
    client = connect(username, account)
    return [(c.get_display_name() or "", str(c.url)) for c in client.principal().calendars()]


class ICloudCalendar:
    def __init__(
        self,
        key: str,
        username: str,
        account: str,
        tz: ZoneInfo,
        calendar_name: str | None = None,
        calendar_url: str | None = None,
    ):
        self.key = key
        self.tz = tz
        self.username = username
        self._client = connect(username, account)
        cals = self._client.principal().calendars()
        if calendar_url:
            matches = [c for c in cals if str(c.url).rstrip("/") == calendar_url.rstrip("/")]
        else:
            matches = [c for c in cals if (c.get_display_name() or "") == calendar_name]
        if len(matches) != 1:
            raise RuntimeError(
                f"[{key}] iCloud カレンダーを1つに特定できません（該当 {len(matches)} 件）。`calendar-sync list-calendars` で確認し calendar_url を指定してください"
            )
        self._cal = matches[0]

    def fetch(self, start: datetime, end: datetime) -> CalendarSnapshot:
        results = self._cal.search(start=start, end=end, event=True)
        objects = [(str(o.url), o.data) for o in results]
        return classify_objects(self.key, objects, start, end, self.tz, own_emails={self.username})

    def _check(self, resp, what: str) -> None:
        if not 200 <= int(resp.status) < 300:
            raise RuntimeError(f"[{self.key}] iCloud への{what}に失敗しました（HTTP {resp.status}）")

    def _get_managed(self, url: str) -> str | None:
        resp = self._client.request(url, "GET")
        self._check(resp, "読み取り")
        if not is_managed_ical(resp.raw):
            raise NotManagedError(f"[{self.key}] {url} は印付きのコピーではないため変更しません")
        return resp.headers.get("ETag")

    def create(self, span: TimeSpan, content: CopyContent, *, src_cal: str, src_hash: str) -> None:
        uid = icloud_copy_uid(self.key, src_cal, src_hash)
        url = str(self._cal.url.join(uid.split("@")[0] + ".ics"))
        body = build_copy_ical(span, content, uid=uid, target=self.key, src_cal=src_cal, src_hash=src_hash)
        headers = {"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"}
        resp = self._client.put(url, body.decode("utf-8"), headers)
        if int(resp.status) == 412:
            # 同じ元予定のコピーが期間外に残っていた。印を確かめてから上書きする。
            etag = self._get_managed(url)
            headers = {"Content-Type": "text/calendar; charset=utf-8"}
            if etag:
                headers["If-Match"] = etag
            resp = self._client.put(url, body.decode("utf-8"), headers)
        self._check(resp, "作成")

    def update(self, copy: CopyEvent, span: TimeSpan, content: CopyContent) -> None:
        etag = self._get_managed(copy.ref)
        uid = icloud_copy_uid(self.key, copy.src_cal, copy.src_hash)
        body = build_copy_ical(span, content, uid=uid, target=self.key, src_cal=copy.src_cal, src_hash=copy.src_hash)
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if etag:
            headers["If-Match"] = etag
        self._check(self._client.put(copy.ref, body.decode("utf-8"), headers), "更新")

    def delete(self, copy: CopyEvent) -> None:
        etag = self._get_managed(copy.ref)
        headers = {"If-Match": etag} if etag else {}
        self._check(self._client.delete(copy.ref, headers), "削除")
