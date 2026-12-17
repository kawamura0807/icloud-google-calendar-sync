"""計画の表示。既定では元予定のタイトルを出さない（ログに詳細を残さないため）。"""

from __future__ import annotations

from datetime import tzinfo

from .model import BUSY_TITLE
from .planner import Plan


def format_plan(plan: Plan, order: list[str], *, tz: tzinfo | None = None, show_titles: bool = False) -> str:
    lines: list[str] = []

    def title(ev) -> str:
        return f"  元: {ev.title or '(無題)'}" if show_titles else ""

    def kind(content) -> str:
        return "" if content.title == BUSY_TITLE and not content.description else "［詳細つき］"

    for target in order:
        cs = [c for c in plan.creates if c.target == target]
        us = [u for u in plan.updates if u.target == target]
        ds = [d for d in plan.deletes if d.target == target]
        lines.append(f"== {target} へ: 作成 {len(cs)} / 更新 {len(us)} / 削除 {len(ds)}")
        for c in sorted(cs, key=lambda c: str(c.span.start)):
            lines.append(f"  + 作成  {c.span.describe(tz)}  ← {c.source.cal}{kind(c.content)}{title(c.source)}")
        for u in sorted(us, key=lambda u: str(u.span.start)):
            lines.append(
                f"  ~ 更新  {u.copy.span.describe(tz)} → {u.span.describe(tz)}  ← {u.source.cal}"
                f"（{'・'.join(u.reasons)}）{title(u.source)}"
            )
        for d in sorted(ds, key=lambda d: str(d.copy.span.start)):
            lines.append(f"  - 削除  {d.copy.span.describe(tz)}  ← {d.copy.src_cal}（{d.reason}）")
    for w in plan.warnings:
        lines.append(f"! {w}")
    total = len(plan.creates) + len(plan.updates) + len(plan.deletes)
    lines.append(f"合計: 作成 {len(plan.creates)} / 更新 {len(plan.updates)} / 削除 {len(plan.deletes)}（{total} 件）")
    return "\n".join(lines)
