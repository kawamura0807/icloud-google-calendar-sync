"""Google / iCloud の変換（印の付与・判定、詳細を入れないこと）のテスト。"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar

from calendar_sync import google_cal, icloud_cal
from calendar_sync.model import BUSY_TITLE, CopyContent, TimeSpan, icloud_copy_uid

BUSY = CopyContent(title=BUSY_TITLE)
FULL = CopyContent(title="病院", description="保険証を持参", location="市民病院")

TZ = ZoneInfo("Asia/Tokyo")
START = datetime(2026, 12, 1, tzinfo=TZ)
END = datetime(2027, 3, 31, tzinfo=TZ)
SPAN = TimeSpan(
    start=datetime(2026, 12, 10, 1, tzinfo=timezone.utc), end=datetime(2026, 12, 10, 2, tzinfo=timezone.utc), all_day=False
)
ALLDAY = TimeSpan(start=date(2026, 12, 24), end=date(2026, 12, 25), all_day=True)


# --- Google -----------------------------------------------------------------


def g_item(id_, **kw):
    base = {
        "id": id_,
        "status": "confirmed",
        "summary": "顧客A 打ち合わせ",
        "start": {"dateTime": "2026-12-10T10:00:00+09:00"},
        "end": {"dateTime": "2026-12-10T11:00:00+09:00"},
    }
    base.update(kw)
    return base


class TestGoogleBusyBlock:
    def test_コピーに詳細が入らない(self):
        body = google_cal.build_copy_body(SPAN, BUSY, target="g-sub", src_cal="g-work", src_hash="h", tz=TZ)
        assert body["summary"] == BUSY_TITLE
        for k in ("description", "location", "attendees", "conferenceData", "hangoutLink", "attachments"):
            assert k not in body
        assert body["reminders"] == {"useDefault": False, "overrides": []}
        # 元予定のタイトルは本文のどこにも入らない
        assert "打ち合わせ" not in str(body)

    def test_終日はdateで書く(self):
        body = google_cal.build_copy_body(ALLDAY, BUSY, target="g-sub", src_cal="g-work", src_hash="h", tz=TZ)
        assert body["start"] == {"date": "2026-12-24"} and body["end"] == {"date": "2026-12-25"}

    def test_作ったコピーは印付きとして読み戻される(self):
        body = google_cal.build_copy_body(SPAN, BUSY, target="g-sub", src_cal="g-work", src_hash="h", tz=TZ)
        item = {"id": "c1", "status": "confirmed", **body}
        snap = google_cal.classify("g-sub", [item], TZ)
        assert snap.originals == [], "自分のコピーを元予定として扱わない（ループ防止）"
        (c,) = snap.copies
        assert (c.src_cal, c.src_hash, c.target, c.span, c.has_extras) == ("g-work", "h", "g-sub", SPAN, False)
        assert c.content == BUSY


class TestGoogleFullCopy:
    def test_詳細つきコピーでも参加者_会議リンク_通知は入らない(self):
        body = google_cal.build_copy_body(SPAN, FULL, target="g-work", src_cal="g-home", src_hash="h", tz=TZ)
        assert (body["summary"], body["description"], body["location"]) == ("病院", "保険証を持参", "市民病院")
        for k in ("attendees", "conferenceData", "hangoutLink", "attachments"):
            assert k not in body
        assert body["reminders"] == {"useDefault": False, "overrides": []}

    def test_詳細つきコピーも印付きとして読み戻され内容が一致する(self):
        body = google_cal.build_copy_body(SPAN, FULL, target="g-work", src_cal="g-home", src_hash="h", tz=TZ)
        snap = google_cal.classify("g-work", [{"id": "c1", "status": "confirmed", **body}], TZ)
        assert snap.originals == []
        assert snap.copies[0].content == FULL and not snap.copies[0].has_extras

    def test_サービスアカウントから見た通知はコピーの付属物とみなさない(self):
        # 通知は利用者ごとの値。サービスアカウントには既定の通知が見えるが、持ち主の通知ではない
        body = google_cal.build_copy_body(SPAN, FULL, target="g-work", src_cal="g-home", src_hash="h", tz=TZ)
        item = {"id": "c1", "status": "confirmed", **body, "reminders": {"useDefault": True}}
        assert google_cal.classify("g-work", [item], TZ).copies[0].has_extras
        assert not google_cal.classify("g-work", [item], TZ, check_reminders=False).copies[0].has_extras
        # 参加者など、誰から見ても同じものは引き続き見る
        item["attendees"] = [{"email": "a@example.com"}]
        assert google_cal.classify("g-work", [item], TZ, check_reminders=False).copies[0].has_extras

    def test_元予定の色と詳細を読む(self):
        item = g_item("e1", colorId="11", description="メモ", location="会議室")
        (ev,) = google_cal.classify("g-work", [item], TZ).originals
        assert (ev.color, ev.description, ev.location) == ("11", "メモ", "会議室")
        (ev2,) = google_cal.classify("g-work", [g_item("e2")], TZ).originals
        assert ev2.color is None


class TestGoogleClassify:
    def test_印のない予定は元予定(self):
        snap = google_cal.classify("g-work", [g_item("e1")], TZ)
        assert len(snap.originals) == 1 and snap.copies == []
        assert snap.originals[0].span == SPAN

    def test_他ツールの拡張プロパティは印とみなさない(self):
        item = g_item("e1", extendedProperties={"private": {"someOtherTool": "1"}})
        snap = google_cal.classify("g-work", [item], TZ)
        assert len(snap.originals) == 1

    def test_印が不完全なものは元予定にもコピーにもしない(self):
        item = g_item("e1", extendedProperties={"private": {google_cal.GOOGLE_MARK_KEY: "1"}})
        snap = google_cal.classify("g-work", [item], TZ)
        assert snap.originals == [] and snap.copies == [] and snap.ambiguous == 1

    def test_空き時間_辞退_勤務場所は複製対象外(self):
        items = [
            g_item("t", transparency="transparent"),
            g_item("d", attendees=[{"email": "me@x", "self": True, "responseStatus": "declined"}]),
            g_item("w", eventType="workingLocation"),
            g_item("ok"),
        ]
        snap = google_cal.classify("g-work", items, TZ)
        assert {e.key: e.busy for e in snap.originals} == {"t": False, "d": False, "w": False, "ok": True}
        # 空き時間扱いだけは、full のときに「予定なし」のまま写せるよう印を付ける
        assert {e.key: e.free for e in snap.originals} == {"t": True, "d": False, "w": False, "ok": False}

    def test_辞退した空き時間の予定はfreeにしない(self):
        item = g_item("x", transparency="transparent", attendees=[{"self": True, "responseStatus": "declined"}])
        (ev,) = google_cal.classify("g-work", [item], TZ).originals
        assert (ev.busy, ev.free) == (False, False)

    def test_予定なしのコピーは予定なしで書き_読み戻すと内容が一致する(self):
        free = CopyContent(title="病院", free=True)
        body = google_cal.build_copy_body(SPAN, free, target="g-work", src_cal="icloud", src_hash="h", tz=TZ)
        assert body["transparency"] == "transparent"
        (c,) = google_cal.classify("g-work", [{"id": "c1", "status": "confirmed", **body}], TZ).copies
        assert c.content == free


# --- iCloud -----------------------------------------------------------------

FAMILY_ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:family-1@icloud
DTSTAMP:20261201T000000Z
DTSTART;TZID=Asia/Tokyo:20261210T100000
DTEND;TZID=Asia/Tokyo:20261210T110000
SUMMARY:子どもの面談
LOCATION:学校
END:VEVENT
END:VCALENDAR
"""

WEEKLY_ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:weekly@icloud
DTSTAMP:20261201T000000Z
DTSTART;TZID=Asia/Tokyo:20261202T190000
DTEND;TZID=Asia/Tokyo:20261202T200000
RRULE:FREQ=WEEKLY;COUNT=3
SUMMARY:習い事
END:VEVENT
END:VCALENDAR
"""


class TestICloudBusyBlock:
    def _copy(self, span=SPAN):
        uid = icloud_copy_uid("icloud", "g-work", "h")
        return icloud_cal.build_copy_ical(span, BUSY, uid=uid, target="icloud", src_cal="g-work", src_hash="h")

    def test_コピーに詳細とアラームが入らない(self):
        ev = next(iter(Calendar.from_ical(self._copy()).walk("VEVENT")))
        assert str(ev["SUMMARY"]) == BUSY_TITLE
        for p in ("DESCRIPTION", "LOCATION", "ATTENDEE", "URL", "CONFERENCE", "ORGANIZER"):
            assert ev.get(p) is None
        assert ev.walk("VALARM") == []

    def test_作ったコピーは印付きとして読み戻される(self):
        text = self._copy()
        assert icloud_cal.is_managed_ical(text)
        snap = icloud_cal.classify_objects("icloud", [("u1", text)], START, END, TZ)
        assert snap.originals == []
        (c,) = snap.copies
        assert (c.src_cal, c.target, c.span, c.has_extras) == ("g-work", "icloud", SPAN, False)
        assert c.content == BUSY

    def test_予定なしのコピーはTRANSPARENTで書き_読み戻すと内容が一致する(self):
        free = CopyContent(title="病院", free=True)
        uid = icloud_copy_uid("icloud", "g-work", "h")
        text = icloud_cal.build_copy_ical(SPAN, free, uid=uid, target="icloud", src_cal="g-work", src_hash="h")
        ev = next(iter(Calendar.from_ical(text).walk("VEVENT")))
        assert str(ev["TRANSP"]) == "TRANSPARENT"
        (c,) = icloud_cal.classify_objects("icloud", [("u1", text)], START, END, TZ).copies
        assert c.content == free

    def test_終日コピー(self):
        snap = icloud_cal.classify_objects("icloud", [("u1", self._copy(ALLDAY))], START, END, TZ)
        assert snap.copies[0].span == ALLDAY


class TestICloudClassify:
    def test_印のない予定は元予定で管理対象外(self):
        assert not icloud_cal.is_managed_ical(FAMILY_ICS)
        snap = icloud_cal.classify_objects("icloud", [("u", FAMILY_ICS)], START, END, TZ)
        assert snap.copies == [] and len(snap.originals) == 1
        assert snap.originals[0].span == SPAN

    def test_X_プロパティだけ真似た予定は管理対象にしない(self):
        """UID の接頭辞がなければ削除対象にならない（片方の印だけでは足りない）。"""
        text = FAMILY_ICS.replace("SUMMARY:", "X-CALSYNC-MANAGED:1\nX-CALSYNC-SRC-CAL:g\nX-CALSYNC-SRC-ID:h\nX-CALSYNC-TARGET:icloud\nSUMMARY:")
        assert not icloud_cal.is_managed_ical(text)
        snap = icloud_cal.classify_objects("icloud", [("u", text)], START, END, TZ)
        assert snap.copies == [] and snap.originals == [] and snap.ambiguous == 1

    def test_UID接頭辞だけの予定も複製元にしない(self):
        text = FAMILY_ICS.replace("UID:family-1@icloud", "UID:calsync-abc@calendar-sync.local")
        snap = icloud_cal.classify_objects("icloud", [("u", text)], START, END, TZ)
        assert snap.originals == [] and snap.ambiguous == 1

    def test_単発の予定は時間を動かしてもIDが変わらない(self):
        """IDが変わるとコピーが作り直しになり、利用者がコピーに付けた色が消える。"""
        moved = FAMILY_ICS.replace("T100000", "T140000").replace("T110000", "T150000")
        a = icloud_cal.classify_objects("icloud", [("u", FAMILY_ICS)], START, END, TZ).originals[0]
        b = icloud_cal.classify_objects("icloud", [("u", moved)], START, END, TZ).originals[0]
        assert a.span != b.span
        assert a.key == b.key == "family-1@icloud"

    def test_繰り返し予定の1回だけ動かしてもその回のIDは変わらない(self):
        moved_one = WEEKLY_ICS.replace(
            "END:VCALENDAR",
            "BEGIN:VEVENT\nUID:weekly@icloud\nDTSTAMP:20261201T000000Z\n"
            "RECURRENCE-ID;TZID=Asia/Tokyo:20261209T190000\n"
            "DTSTART;TZID=Asia/Tokyo:20261209T210000\nDTEND;TZID=Asia/Tokyo:20261209T220000\n"
            "SUMMARY:習い事（時間変更）\nEND:VEVENT\nEND:VCALENDAR",
        )
        before = {e.key for e in icloud_cal.classify_objects("icloud", [("u", WEEKLY_ICS)], START, END, TZ).originals}
        after = icloud_cal.classify_objects("icloud", [("u", moved_one)], START, END, TZ).originals
        assert {e.key for e in after} == before
        assert any(e.title == "習い事（時間変更）" for e in after)

    def test_繰り返し予定は回ごとに別の元予定になる(self):
        snap = icloud_cal.classify_objects("icloud", [("u", WEEKLY_ICS)], START, END, TZ)
        assert len(snap.originals) == 3
        assert len({e.key for e in snap.originals}) == 3

    def test_辞退した招待とキャンセルは複製対象外(self):
        declined = FAMILY_ICS.replace(
            "SUMMARY:", "ATTENDEE;PARTSTAT=DECLINED:mailto:me@example.com\nSUMMARY:"
        )
        cancelled = FAMILY_ICS.replace("SUMMARY:", "STATUS:CANCELLED\nSUMMARY:")
        snap = icloud_cal.classify_objects(
            "icloud", [("a", declined), ("b", cancelled)], START, END, TZ, own_emails={"me@example.com"}
        )
        assert [e.busy for e in snap.originals] == [False, False]


class _FakeEvents:
    """events().get / update だけを持つ Google API の代役。"""

    def __init__(self, stored: dict):
        self.stored = stored
        self.updated: dict | None = None

    def get(self, calendarId, eventId):
        return _Exec(self.stored)

    def update(self, calendarId, eventId, body, sendUpdates):
        self.updated = body
        return _Exec(body)


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class _FakeService:
    def __init__(self, stored):
        self._events = _FakeEvents(stored)

    def events(self):
        return self._events


class TestGoogleUpdateKeepsColor:
    def test_更新しても利用者が付けた色は残す(self):
        body = google_cal.build_copy_body(SPAN, FULL, target="g-sub", src_cal="icloud", src_hash="h", tz=TZ)
        stored = {"id": "c1", "status": "confirmed", "colorId": "11", **body}
        svc = _FakeService(stored)
        cal = google_cal.GoogleCalendar("g-sub", "acc", "primary", TZ, service=svc)
        (copy,) = google_cal.classify("g-sub", [stored], TZ).copies
        assert copy.color == "11"
        new_span = TimeSpan(start=SPAN.start, end=datetime(2026, 12, 10, 3, tzinfo=timezone.utc), all_day=False)
        cal.update(copy, new_span, FULL)
        assert svc._events.updated["colorId"] == "11"

    def test_印のない予定は更新しない(self):
        import pytest

        stored = g_item("e1")  # 印なし
        svc = _FakeService(stored)
        cal = google_cal.GoogleCalendar("g-sub", "acc", "primary", TZ, service=svc)
        fake_copy = google_cal.classify(
            "g-sub", [{"id": "e1", "status": "confirmed",
                       **google_cal.build_copy_body(SPAN, BUSY, target="g-sub", src_cal="x", src_hash="h", tz=TZ)}], TZ
        ).copies[0]
        with pytest.raises(google_cal.NotManagedError):
            cal.update(fake_copy, SPAN, BUSY)
        assert svc._events.updated is None


def test_サービスアカウント鍵の確認():
    info = {"type": "service_account", "client_email": "sync@demo.iam.gserviceaccount.com", "private_key": "x"}
    assert google_cal.service_account_email(info) == "sync@demo.iam.gserviceaccount.com"
    for bad in ({"installed": {}}, {**info, "type": "authorized_user"}, {k: v for k, v in info.items() if k != "private_key"}):
        with pytest.raises(ValueError):
            google_cal.service_account_email(bad)
