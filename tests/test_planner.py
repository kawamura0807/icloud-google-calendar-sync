"""同期計画（純粋ロジック）のテスト。"""

from datetime import date, datetime, timezone

import pytest

from calendar_sync.model import BUSY_TITLE, CopyContent, CopyEvent, Route, SourceEvent, TimeSpan
from calendar_sync.planner import CalendarSnapshot, UnsafePlanError, build_plan, check_safety

ORDER = ["g-work", "g-sub", "icloud"]


def span(h1: int, h2: int, day: int = 10) -> TimeSpan:
    return TimeSpan(
        start=datetime(2026, 12, day, h1, tzinfo=timezone.utc),
        end=datetime(2026, 12, day, h2, tzinfo=timezone.utc),
        all_day=False,
    )


def src(cal: str, key: str, sp: TimeSpan, **kw) -> SourceEvent:
    return SourceEvent(cal=cal, key=key, span=sp, **kw)


def copy_of(ev: SourceEvent, target: str, sp: TimeSpan | None = None, ref: str | None = None, **kw) -> CopyEvent:
    return CopyEvent(
        cal=target,
        ref=ref or f"{target}-{ev.key}",
        src_cal=ev.cal,
        src_hash=ev.hash,
        target=target,
        span=sp or ev.span,
        title=kw.pop("title", BUSY_TITLE),
        **kw,
    )


def snaps(**kw) -> dict[str, CalendarSnapshot]:
    out = {k: CalendarSnapshot(key=k) for k in ORDER}
    for k, v in kw.items():
        out[k.replace("_", "-")] = v
    return out


class TestCreate:
    def test_本来の予定は他の2つへ作成される(self):
        ev = src("g-work", "e1", span(1, 2))
        s = snaps(g_work=CalendarSnapshot("g-work", originals=[ev]))
        plan = build_plan(s, ORDER)
        assert sorted(c.target for c in plan.creates) == ["g-sub", "icloud"]
        assert not plan.updates and not plan.deletes

    def test_空き時間や辞退の予定は複製しない(self):
        ev = src("g-work", "e1", span(1, 2), busy=False)
        s = snaps(g_work=CalendarSnapshot("g-work", originals=[ev]))
        assert build_plan(s, ORDER).is_empty

    def test_空き時間の予定はfullのときだけ予定なしのまま複製する(self):
        ev = src("g-work", "e1", span(1, 2), busy=False, free=True, title="移動")
        s = snaps(g_work=CalendarSnapshot("g-work", originals=[ev]))
        routes = {("g-work", "icloud"): Route(mode="full")}  # g-sub へは既定（busy）
        (c,) = build_plan(s, ORDER, routes=routes).creates
        assert c.target == "icloud" and c.content == CopyContent(title="移動", free=True)

    def test_予定ありから予定なしへ変えたらコピーも更新する(self):
        ev = src("g-work", "e1", span(1, 2), busy=False, free=True, title="移動")
        old = copy_of(ev, "icloud", title="移動")  # 予定ありで作られたコピー
        s = snaps(g_work=CalendarSnapshot("g-work", originals=[ev]), icloud=CalendarSnapshot("icloud", copies=[old]))
        (u,) = build_plan(s, ORDER, routes={("g-work", "icloud"): Route(mode="full")}).updates
        assert u.content.free and "内容の変更" in u.reasons

    def test_同じ招待が2つのGoogleにある場合iCloudへは1つだけ(self):
        a = src("g-work", "a", span(1, 2), ical_uid="inv@x")
        b = src("g-sub", "b", span(1, 2), ical_uid="inv@x")
        s = snaps(g_work=CalendarSnapshot("g-work", originals=[a]), g_sub=CalendarSnapshot("g-sub", originals=[b]))
        plan = build_plan(s, ORDER)
        # g-work / g-sub には元から同じ招待があるのでコピー不要。iCloud へは1件だけ。
        assert [c.target for c in plan.creates] == ["icloud"]


class TestLoopPrevention:
    def test_コピーは複製元にならない(self):
        ev = src("g-work", "e1", span(1, 2))
        s = snaps(
            g_work=CalendarSnapshot("g-work", originals=[ev]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub")]),
            icloud=CalendarSnapshot("icloud", copies=[copy_of(ev, "icloud")]),
        )
        plan = build_plan(s, ORDER)
        assert plan.is_empty, "既存コピーが揃っていれば何もしない（コピーのコピーを作らない）"

    def test_同期を繰り返しても件数が増えない(self):
        """作成計画をそのまま反映した状態で再計画すると、空になる（収束する）。"""
        evs = {
            "g-work": [src("g-work", "w1", span(1, 2)), src("g-work", "w2", span(3, 4))],
            "g-sub": [src("g-sub", "s1", span(5, 6))],
            "icloud": [src("icloud", "i1", span(7, 8))],
        }
        s = {k: CalendarSnapshot(k, originals=list(v)) for k, v in evs.items()}
        plan = build_plan(s, ORDER)
        assert len(plan.creates) == 8  # 4件 × 他の2カレンダー
        for c in plan.creates:
            s[c.target].copies.append(copy_of(c.source, c.target))
        assert build_plan(s, ORDER).is_empty


class TestUpdateDelete:
    def test_元予定の時間変更に追従して更新(self):
        ev = src("g-work", "e1", span(3, 4))
        old = copy_of(ev, "icloud", sp=span(1, 2))
        s = snaps(
            g_work=CalendarSnapshot("g-work", originals=[ev]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub")]),
            icloud=CalendarSnapshot("icloud", copies=[old]),
        )
        plan = build_plan(s, ORDER)
        assert len(plan.updates) == 1 and plan.updates[0].copy is old
        assert plan.updates[0].span == span(3, 4)

    def test_詳細が足されたコピーは予定ありに戻す更新になる(self):
        ev = src("g-work", "e1", span(1, 2))
        dirty = copy_of(ev, "icloud", title="打ち合わせ", location="会議室", has_extras=True)
        s = snaps(
            g_work=CalendarSnapshot("g-work", originals=[ev]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub")]),
            icloud=CalendarSnapshot("icloud", copies=[dirty]),
        )
        (u,) = build_plan(s, ORDER).updates
        assert u.content == CopyContent(title=BUSY_TITLE)
        assert "内容の変更" in u.reasons and "参加者・会議リンク・通知を除去" in u.reasons

    def test_元予定が消えたらコピーを削除(self):
        gone = src("g-work", "e1", span(1, 2))
        s = snaps(icloud=CalendarSnapshot("icloud", copies=[copy_of(gone, "icloud")]))
        plan = build_plan(s, ORDER)
        assert len(plan.deletes) == 1 and plan.deletes[0].target == "icloud"

    def test_重複したコピーは1つ残して削除(self):
        ev = src("g-work", "e1", span(1, 2))
        a = copy_of(ev, "icloud", ref="a")
        b = copy_of(ev, "icloud", ref="b", sp=span(5, 6))
        s = snaps(
            g_work=CalendarSnapshot("g-work", originals=[ev]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub")]),
            icloud=CalendarSnapshot("icloud", copies=[a, b]),
        )
        plan = build_plan(s, ORDER)
        assert [d.copy.ref for d in plan.deletes] == ["b"]
        assert not plan.updates


class TestNeverTouchUnmanaged:
    def test_印のない予定は削除も更新もされない(self):
        """元予定は計画上「作成元」にしかならず、削除・更新の対象は常にコピーだけ。"""
        mine = [src("icloud", f"i{n}", span(n, n + 1)) for n in range(5)]
        s = snaps(icloud=CalendarSnapshot("icloud", originals=mine))
        plan = build_plan(s, ORDER)
        touched = [d.copy for d in plan.deletes] + [u.copy for u in plan.updates]
        assert touched == []
        assert all(isinstance(c, CopyEvent) for c in touched)

    def test_読めなかった元カレンダー由来のコピーは消さない(self):
        ev = src("g-work", "e1", span(1, 2))
        s = {
            "g-sub": CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub")]),
            "icloud": CalendarSnapshot("icloud", copies=[copy_of(ev, "icloud")]),
        }  # g-work は読み取り失敗
        plan = build_plan(s, ORDER)
        assert plan.deletes == []
        assert any("g-work" in w for w in plan.warnings)

    def test_設定外や別作成先の印のコピーは触らない(self):
        ev = src("old-cal", "e1", span(1, 2))
        foreign = copy_of(ev, "icloud")
        misplaced = CopyEvent(
            cal="icloud", ref="m", src_cal="g-work", src_hash="x", target="g-sub", span=span(1, 2), title=BUSY_TITLE
        )
        s = snaps(icloud=CalendarSnapshot("icloud", copies=[foreign, misplaced]))
        plan = build_plan(s, ORDER)
        assert plan.deletes == [] and plan.updates == []
        assert len(plan.warnings) == 2


class TestSafety:
    def test_大量削除は止める(self):
        copies = [
            copy_of(src("g-work", f"e{n}", span(n % 20, n % 20 + 1, day=1 + n // 20)), "icloud") for n in range(30)
        ]
        s = snaps(icloud=CalendarSnapshot("icloud", copies=copies))
        plan = build_plan(s, ORDER)
        assert len(plan.deletes) == 30
        with pytest.raises(UnsafePlanError):
            check_safety(plan, s)

    def test_少数の削除は通す(self):
        ev = src("g-work", "e1", span(1, 2))
        s = snaps(icloud=CalendarSnapshot("icloud", copies=[copy_of(ev, "icloud")]))
        check_safety(build_plan(s, ORDER), s)


def test_終日予定のTimeSpanはdateで扱う():
    sp = TimeSpan(start=date(2026, 12, 24), end=date(2026, 12, 25), all_day=True)
    assert "終日" in sp.describe()
    with pytest.raises(ValueError):
        TimeSpan(start=datetime(2026, 12, 24), end=datetime(2026, 12, 25), all_day=False)


class TestRoutes:
    """個人Google→会社Googleは詳細つき全件、Google→iCloudは指定色だけ「予定あり」。"""

    ROUTES = {
        ("g-sub", "g-work"): Route(mode="full"),
        ("g-work", "icloud"): Route(colors=frozenset({"11"})),
        ("g-sub", "icloud"): Route(colors=frozenset({"11"})),
    }

    def _ev(self, cal, key, color=None, h=1):
        return src(cal, key, span(h, h + 1), title="病院", description="保険証", location="市民病院", color=color)

    def test_個人から会社へは詳細つき_他は予定あり(self):
        ev = self._ev("g-sub", "p1", color="11")
        s = snaps(g_sub=CalendarSnapshot("g-sub", originals=[ev]))
        plan = build_plan(s, ORDER, self.ROUTES)
        got = {c.target: c.content for c in plan.creates}
        assert got["g-work"] == CopyContent(title="病院", description="保険証", location="市民病院")
        assert got["icloud"] == CopyContent(title=BUSY_TITLE)

    def test_iCloudへは指定色の予定だけ(self):
        red = self._ev("g-work", "r", color="11", h=1)
        blue = self._ev("g-work", "b", color="9", h=3)
        plain = self._ev("g-work", "n", color=None, h=5)
        s = snaps(g_work=CalendarSnapshot("g-work", originals=[red, blue, plain]))
        plan = build_plan(s, ORDER, self.ROUTES)
        assert sorted(c.source.key for c in plan.creates if c.target == "icloud") == ["r"]
        # 会社→個人Googleはルール未指定なので全件「予定あり」
        assert sorted(c.source.key for c in plan.creates if c.target == "g-sub") == ["b", "n", "r"]
        assert all(c.content.title == BUSY_TITLE for c in plan.creates)

    def test_色を外すとiCloudのコピーは削除(self):
        was_red = self._ev("g-work", "r", color="9")
        s = snaps(
            g_work=CalendarSnapshot("g-work", originals=[was_red]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(was_red, "g-sub")]),
            icloud=CalendarSnapshot("icloud", copies=[copy_of(was_red, "icloud")]),
        )
        plan = build_plan(s, ORDER, self.ROUTES)
        assert [(d.target, d.copy.src_cal) for d in plan.deletes] == [("icloud", "g-work")]
        assert not plan.creates and not plan.updates

    def test_詳細つきコピーは元予定の内容変更に追従(self):
        ev = self._ev("g-sub", "p1")
        old = copy_of(ev, "g-work", title="病院", description="古いメモ", location="市民病院")
        s = snaps(
            g_sub=CalendarSnapshot("g-sub", originals=[ev]),
            g_work=CalendarSnapshot("g-work", copies=[old]),
        )
        plan = build_plan(s, ORDER, self.ROUTES)
        (u,) = [u for u in plan.updates if u.target == "g-work"]
        assert u.content.description == "保険証" and u.reasons == ("内容の変更",)

    def test_詳細つきコピーも繰り返し同期で収束する(self):
        evs = [self._ev("g-sub", "p1", color="11"), self._ev("g-work", "w1", color="11", h=3)]
        s = {k: CalendarSnapshot(k) for k in ORDER}
        for e in evs:
            s[e.cal].originals.append(e)
        plan = build_plan(s, ORDER, self.ROUTES)
        for c in plan.creates:
            s[c.target].copies.append(
                copy_of(c.source, c.target, title=c.content.title, description=c.content.description,
                        location=c.content.location)
            )
        assert build_plan(s, ORDER, self.ROUTES).is_empty

    def test_offの組には複製しない(self):
        ev = self._ev("icloud", "f1")
        s = snaps(icloud=CalendarSnapshot("icloud", originals=[ev]))
        plan = build_plan(s, ORDER, {("icloud", "g-work"): Route(mode="off")})
        assert [c.target for c in plan.creates] == ["g-sub"]


class TestTitleTag:
    """iCloud → 会社 Google は、タイトルに目印のある予定だけを詳細つきで（目印は外して）複製する。"""

    ROUTES = {("icloud", "g-work"): Route(mode="full", title_tag="#仕事")}

    def test_目印のある予定だけ複製し目印を外す(self):
        tagged = src("icloud", "t", span(1, 2), title="#仕事 歯医者", description="メモ")
        plain = src("icloud", "p", span(3, 4), title="家族で外出")
        s = snaps(icloud=CalendarSnapshot("icloud", originals=[tagged, plain]))
        plan = build_plan(s, ORDER, self.ROUTES)
        (c,) = [c for c in plan.creates if c.target == "g-work"]
        assert c.source.key == "t"
        assert c.content == CopyContent(title="歯医者", description="メモ")

    def test_目印だけのタイトルは予定ありになる(self):
        ev = src("icloud", "t", span(1, 2), title="#仕事")
        s = snaps(icloud=CalendarSnapshot("icloud", originals=[ev]))
        (c,) = [c for c in build_plan(s, ORDER, self.ROUTES).creates if c.target == "g-work"]
        assert c.content.title == BUSY_TITLE

    def test_目印を消すと会社側のコピーは削除(self):
        ev = src("icloud", "t", span(1, 2), title="歯医者")
        s = snaps(
            icloud=CalendarSnapshot("icloud", originals=[ev]),
            g_work=CalendarSnapshot("g-work", copies=[copy_of(ev, "g-work", title="歯医者")]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub")]),
        )
        plan = build_plan(s, ORDER, self.ROUTES)
        assert [(d.target, d.copy.src_cal) for d in plan.deletes] == [("g-work", "icloud")]


class TestColorsVia:
    """iCloud の予定は、個人 Google（g-sub）側のコピーに色を付けたときだけ会社（g-work）へ出す。"""

    ROUTES = {
        ("icloud", "g-sub"): Route(mode="full"),
        ("icloud", "g-work"): Route(mode="full", colors=frozenset({"11"}), colors_via="g-sub"),
    }

    def _fam(self):
        return src("icloud", "f1", span(1, 2), title="通院")

    def test_個人Google側のコピーに色を付けたら会社へ出る(self):
        ev = self._fam()
        s = snaps(
            icloud=CalendarSnapshot("icloud", originals=[ev]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub", title="通院", color="11")]),
        )
        plan = build_plan(s, ORDER, self.ROUTES)
        assert [(c.target, c.content.title) for c in plan.creates] == [("g-work", "通院")]
        assert not plan.updates, "色付きのコピーは内容が一致していれば更新しない"

    def test_色がなければ会社へ出ない(self):
        ev = self._fam()
        for color in (None, "9"):
            s = snaps(
                icloud=CalendarSnapshot("icloud", originals=[ev]),
                g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub", title="通院", color=color)]),
            )
            assert build_plan(s, ORDER, self.ROUTES).is_empty

    def test_色を外すと会社側のコピーは削除(self):
        ev = self._fam()
        s = snaps(
            icloud=CalendarSnapshot("icloud", originals=[ev]),
            g_sub=CalendarSnapshot("g-sub", copies=[copy_of(ev, "g-sub", title="通院")]),
            g_work=CalendarSnapshot("g-work", copies=[copy_of(ev, "g-work", title="通院")]),
        )
        plan = build_plan(s, ORDER, self.ROUTES)
        assert [(d.target, d.copy.src_cal) for d in plan.deletes] == [("g-work", "icloud")]

    def test_色を見るカレンダーを読めなければ会社側のコピーを消さない(self):
        ev = self._fam()
        s = {
            "icloud": CalendarSnapshot("icloud", originals=[ev]),
            "g-work": CalendarSnapshot("g-work", copies=[copy_of(ev, "g-work", title="通院")]),
        }  # g-sub は読み取り失敗
        plan = build_plan(s, ORDER, self.ROUTES)
        assert plan.deletes == [] and plan.creates == []
        assert any("g-sub" in w for w in plan.warnings)
