"""同期計画を立てる純粋ロジック（ネットワークに触れない）。

方針
- 複製元は各カレンダーの「本来の予定」だけ。印付きのコピーは複製元にしない（ループ防止）。
- 何をどこへ複製するかは、元→先の組ごとのルール（Route）で決める。
- 作成・更新・削除の対象は、印付きのコピーだけ。印のない予定は計画に一切載らない。
- 複製元のカレンダーを読めなかった場合、そのカレンダー由来のコピーは消さない。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from .model import DEFAULT_ROUTE, CopyContent, CopyEvent, Route, SourceEvent, TimeSpan


@dataclass
class CalendarSnapshot:
    """1つのカレンダーを対象期間で読んだ結果。"""

    key: str
    originals: list[SourceEvent] = field(default_factory=list)
    copies: list[CopyEvent] = field(default_factory=list)
    # 印が中途半端（片方だけ等）で、元予定ともコピーとも断定できない予定の数。触らない。
    ambiguous: int = 0


@dataclass(frozen=True)
class Create:
    target: str
    source: SourceEvent
    span: TimeSpan
    content: CopyContent


@dataclass(frozen=True)
class Update:
    target: str
    copy: CopyEvent
    source: SourceEvent
    span: TimeSpan
    content: CopyContent
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Delete:
    target: str
    copy: CopyEvent
    reason: str


@dataclass
class Plan:
    creates: list[Create] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    deletes: list[Delete] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.creates or self.updates or self.deletes)


class UnsafePlanError(RuntimeError):
    """削除件数が多すぎるなど、実行を止めるべき計画。"""


def _dedupe_key(ev: SourceEvent) -> tuple | None:
    if not ev.ical_uid:
        return None
    return (ev.ical_uid, ev.span)


def build_plan(
    snapshots: dict[str, CalendarSnapshot],
    order: Iterable[str] | None = None,
    routes: dict[tuple[str, str], Route] | None = None,
) -> Plan:
    """全カレンダーのスナップショットから、各カレンダーへの作成・更新・削除を計算する。

    snapshots には「読み取りに成功したカレンダー」だけを入れること。
    routes にない組は DEFAULT_ROUTE（全件を「予定あり」で複製）になる。
    """
    plan = Plan()
    cal_order = list(order) if order is not None else list(snapshots)
    routes = routes or {}

    # 各カレンダー上のコピーに利用者が付けた色: (置き場所, 元カレンダー, 元予定ハッシュ) -> 色
    copy_colors: dict[tuple[str, str, str], str] = {}
    for key, snap in snapshots.items():
        for c in snap.copies:
            if c.color and c.target == key:
                copy_colors[(key, c.src_cal, c.src_hash)] = c.color

    for target in cal_order:
        tsnap = snapshots.get(target)
        if tsnap is None:
            plan.warnings.append(f"[{target}] 読み取れなかったため、このカレンダーへの書き込みは行いません")
            continue

        # 作成先に元から同じ招待がある場合は複製しない（同じ会議の二重ブロック防止）
        native_keys = {k for k in (_dedupe_key(e) for e in tsnap.originals) if k is not None}

        # 作成先に置くべきコピー: (元カレンダー, 元予定ハッシュ) -> (元予定, 内容)
        desired: dict[tuple[str, str], tuple[SourceEvent, CopyContent]] = {}
        seen_invites: set[tuple] = set(native_keys)
        # 対象かどうか判断できない元カレンダー。その由来のコピーは作りも消しもしない
        undecidable: set[str] = set()
        for src in cal_order:
            if src == target or src not in snapshots:
                continue
            route = routes.get((src, target), DEFAULT_ROUTE)
            if route.colors_via and route.colors_via not in snapshots:
                undecidable.add(src)
                plan.warnings.append(
                    f"[{target}] 色を見る {route.colors_via} を読めなかったため、{src} 由来のコピーは今回変更しません"
                )
                continue
            for ev in snapshots[src].originals:
                via_color = copy_colors.get((route.colors_via, src, ev.hash)) if route.colors_via else None
                # 空き時間扱いの予定は、詳細つき（full）のときだけ「予定なし」のまま写す
                if not (ev.busy or (ev.free and route.mode == "full")) or not route.accepts(ev, via_color):
                    continue
                dk = _dedupe_key(ev)
                if dk is not None:
                    if dk in seen_invites:
                        continue
                    seen_invites.add(dk)
                desired[(src, ev.hash)] = (ev, route.content_for(ev))

        # 既存コピーを (元カレンダー, 元予定ハッシュ) でまとめる
        existing: dict[tuple[str, str], list[CopyEvent]] = {}
        for c in tsnap.copies:
            if c.target != target:
                plan.warnings.append(
                    f"[{target}] 印の作成先が別カレンダー({c.target})のコピーがあります。触りません: {c.span.describe()}"
                )
                continue
            if c.src_cal == target or c.src_cal not in cal_order:
                plan.warnings.append(
                    f"[{target}] 設定にない元カレンダー({c.src_cal})のコピーがあります。触りません: {c.span.describe()}"
                )
                continue
            if c.src_cal not in snapshots or c.src_cal in undecidable:
                # 元カレンダー（または色を見るカレンダー）を読めなかった。消すべきか分からないので触らない。
                continue
            existing.setdefault((c.src_cal, c.src_hash), []).append(c)

        for key, (src_ev, content) in desired.items():
            group = existing.pop(key, [])
            if not group:
                plan.creates.append(Create(target=target, source=src_ev, span=src_ev.span, content=content))
                continue
            # 時間が一致するものを優先して残し、残りは重複として消す
            group.sort(key=lambda c: (c.span != src_ev.span, c.ref))
            keep, extras = group[0], group[1:]
            reasons = []
            if keep.span != src_ev.span:
                reasons.append("時間の変更")
            if keep.content != content:
                reasons.append("内容の変更")
            if keep.has_extras:
                reasons.append("参加者・会議リンク・通知を除去")
            if reasons:
                plan.updates.append(
                    Update(
                        target=target, copy=keep, source=src_ev, span=src_ev.span, content=content, reasons=tuple(reasons)
                    )
                )
            for c in extras:
                plan.deletes.append(Delete(target=target, copy=c, reason="同じ元予定のコピーが重複"))

        for (src_cal, _), group in existing.items():
            for c in group:
                plan.deletes.append(
                    Delete(target=target, copy=c, reason="元予定が削除・移動されたか、ルールの対象外になった")
                )

        if tsnap.ambiguous:
            plan.warnings.append(
                f"[{target}] 印が不完全な予定が {tsnap.ambiguous} 件あります。複製元にもせず、削除もしません"
            )

    return plan


def check_safety(
    plan: Plan,
    snapshots: dict[str, CalendarSnapshot],
    *,
    max_deletes: int = 20,
    max_delete_ratio: float = 0.5,
) -> None:
    """削除が異常に多い計画を止める。

    認証切れや API の不調で元予定が0件に見えると、コピーを全部消す計画になる。
    その場合は実行せず、人が確認する。
    """
    by_target: dict[str, int] = {}
    for d in plan.deletes:
        by_target[d.target] = by_target.get(d.target, 0) + 1
    problems = []
    for target, n in by_target.items():
        total = len(snapshots[target].copies) if target in snapshots else 0
        if n > max_deletes or (total >= 5 and n / total > max_delete_ratio):
            problems.append(f"[{target}] 削除予定 {n} 件 / 既存コピー {total} 件")
    if problems:
        raise UnsafePlanError(
            "削除件数が安全上限を超えたため中止しました（--allow-mass-delete で解除）: " + "; ".join(problems)
        )
