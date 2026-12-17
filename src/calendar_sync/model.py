"""カレンダー種別に依存しない予定モデルと、このツールの「印」の定義。

予定は2種類に分かれる。
- 本来の予定（original）: 利用者が作った予定。複製元になる。
- コピー（managed copy）: このツールが作った「予定あり」ブロック。印が付いている。
  コピーは決して複製元にならない（ループ防止）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo

# ブロックのタイトル。説明・場所・参加者・会議リンク・リマインダーは付けない。
BUSY_TITLE = "予定あり"

# --- 印（marker）---------------------------------------------------------
# Google: extendedProperties.private のキー
GOOGLE_MARK_KEY = "calsyncManaged"
GOOGLE_SRC_CAL_KEY = "calsyncSrcCal"
GOOGLE_SRC_ID_KEY = "calsyncSrcId"
GOOGLE_TARGET_KEY = "calsyncTarget"
MARK_VALUE = "1"

# iCloud (CalDAV): VEVENT の X- プロパティ
ICAL_MARK_PROP = "X-CALSYNC-MANAGED"
ICAL_SRC_CAL_PROP = "X-CALSYNC-SRC-CAL"
ICAL_SRC_ID_PROP = "X-CALSYNC-SRC-ID"
ICAL_TARGET_PROP = "X-CALSYNC-TARGET"
# iCloud のコピーの UID は必ずこの接頭辞で始める（X- プロパティと二重の印）
ICAL_UID_PREFIX = "calsync-"
ICAL_UID_DOMAIN = "@calendar-sync.local"


def source_hash(source_event_key: str) -> str:
    """元予定のIDをハッシュ化する。

    コピー側に元予定のIDをそのまま書くと、招待由来のUID（ドメイン等）が
    共有先から読める。ハッシュだけを残し、元予定との対応付けにだけ使う。
    """
    return hashlib.sha256(source_event_key.encode("utf-8")).hexdigest()[:32]


def icloud_copy_uid(target_cal: str, src_cal: str, src_hash: str) -> str:
    raw = f"{target_cal}|{src_cal}|{src_hash}"
    return ICAL_UID_PREFIX + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40] + ICAL_UID_DOMAIN


@dataclass(frozen=True)
class TimeSpan:
    """予定の時間帯。終日なら date、時刻指定なら UTC の aware datetime。終端は排他的。"""

    start: date | datetime
    end: date | datetime
    all_day: bool

    def __post_init__(self) -> None:
        if self.all_day:
            if isinstance(self.start, datetime) or isinstance(self.end, datetime):
                raise ValueError("終日予定は date で指定する")
        else:
            for v in (self.start, self.end):
                if not isinstance(v, datetime) or v.tzinfo is None:
                    raise ValueError("時刻指定の予定は aware datetime で指定する")
            object.__setattr__(self, "start", self.start.astimezone(timezone.utc))
            object.__setattr__(self, "end", self.end.astimezone(timezone.utc))

    def describe(self, tz: tzinfo | None = None) -> str:
        if self.all_day:
            last = self.end - timedelta(days=1)
            if last <= self.start:
                return f"{self.start.isoformat()}（終日）"
            return f"{self.start.isoformat()} 〜 {last.isoformat()}（終日）"
        s = self.start.astimezone(tz) if tz else self.start
        e = self.end.astimezone(tz) if tz else self.end
        end_fmt = "%H:%M" if s.date() == e.date() else "%Y-%m-%d %H:%M"
        return f"{s:%Y-%m-%d %H:%M} 〜 {e.strftime(end_fmt)}"


@dataclass(frozen=True)
class Route:
    """元カレンダー → 作成先カレンダー の複製ルール。

    mode:
      "busy" … タイトル「予定あり」だけのブロック（既定）
      "full" … タイトル・説明・場所もコピー（参加者・会議リンク・添付・通知はコピーしない）
      "off"  … 複製しない
    colors: Google の予定の色ID（"1"〜"11"）。指定すると、その色の予定だけを複製する。
    title_tag: タイトルの目印（例 "#仕事"）。指定すると、タイトルに含む予定だけを複製する。
      詳細つきでコピーするとき、目印はタイトルから外す。
    colors と title_tag を両方指定したときは、両方を満たす予定だけを複製する。
    colors_via: 色を見るカレンダーのキー。指定すると、元予定そのものの色ではなく、
      そのカレンダーに置かれた「元予定のコピー」の色で判定する。
      例: iCloud の予定を、個人 Google 側のコピーに色を付けたときだけ会社へ出す。
    """

    mode: str = "busy"
    colors: frozenset[str] | None = None
    title_tag: str | None = None
    colors_via: str | None = None

    def accepts(self, ev: "SourceEvent", via_color: str | None = None) -> bool:
        """via_color: colors_via 指定時に、経由カレンダー上のコピーの色（無ければ None）。"""
        if self.mode == "off":
            return False
        color = via_color if self.colors_via else ev.color
        if self.colors is not None and color not in self.colors:
            return False
        if self.title_tag is not None and self.title_tag not in ev.title:
            return False
        return True

    def content_for(self, ev: "SourceEvent") -> "CopyContent":
        if self.mode == "full":
            title = ev.title
            if self.title_tag:
                title = " ".join(title.replace(self.title_tag, " ").split()) or BUSY_TITLE
            return CopyContent(title=title, description=ev.description, location=ev.location, free=ev.free)
        return CopyContent(title=BUSY_TITLE)


DEFAULT_ROUTE = Route()


@dataclass(frozen=True)
class CopyContent:
    """コピーに書き込む文字情報。busy では title=「予定あり」で他は空。"""

    title: str
    description: str = ""
    location: str = ""
    free: bool = False  # 「予定なし（空き時間）」として置く。full で空き時間の予定を写すときだけ True


@dataclass(frozen=True)
class SourceEvent:
    """複製元になる本来の予定。title などはルールが "full" のときだけコピーに使う。"""

    cal: str  # 設定上のカレンダーキー
    key: str  # カレンダー内で一意な元予定ID（繰り返しは回ごとに別）
    span: TimeSpan
    busy: bool = True  # False（空き時間扱い・辞退・キャンセル等）は複製しない
    free: bool = False  # 空き時間扱いで、ほかに除外する理由がない。full のときだけ「予定なし」のまま複製する
    ical_uid: str | None = None  # 同じ招待が複数カレンダーにある場合の重複判定用
    title: str = field(default="", compare=False, repr=False)
    description: str = field(default="", compare=False, repr=False)
    location: str = field(default="", compare=False, repr=False)
    color: str | None = None  # Google の予定の色ID。未指定（カレンダーの色のまま）は None

    @property
    def hash(self) -> str:
        return source_hash(self.key)


@dataclass(frozen=True)
class CopyEvent:
    """このツールが作ったコピー（印付き）。"""

    cal: str  # 置かれているカレンダーキー
    ref: str  # 更新・削除に使うID（Google: event id / iCloud: リソースURL）
    src_cal: str
    src_hash: str
    target: str  # 印に書かれた作成先カレンダーキー
    span: TimeSpan
    title: str
    description: str = ""
    location: str = ""
    free: bool = False  # コピーが「予定なし（空き時間）」になっている
    has_extras: bool = False  # 参加者・会議リンク・添付・通知のいずれかが付いている（常に除去する）
    color: str | None = None  # 利用者がコピーに付けた色（Google のみ）。同期で上書きしない

    @property
    def content(self) -> CopyContent:
        return CopyContent(title=self.title, description=self.description, location=self.location, free=self.free)
