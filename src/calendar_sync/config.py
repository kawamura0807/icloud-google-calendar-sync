"""設定ファイル（config.toml）の読み込み。秘密情報は設定ファイルに書かない。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from .model import Route

KEYCHAIN_SERVICE = "calendar-sync"
GOOGLE_COLOR_IDS = {str(n) for n in range(1, 12)}
GOOGLE_AUTH_MODES = {"oauth", "service_account"}
ROUTE_MODES = {"busy", "full", "off"}


@dataclass(frozen=True)
class CalendarConfig:
    key: str  # 設定上の名前（英数字とハイフン）。コピーの印にも書かれるので後から変えない
    kind: str  # "google" | "icloud"
    account: str  # キーチェーンの項目名に使う名前（Google: トークン、iCloud: アプリ用パスワード）
    calendar_id: str | None = None  # Google: カレンダーID（"primary" も可）
    username: str | None = None  # iCloud: Apple ID（メールアドレス）
    calendar_name: str | None = None  # iCloud: カレンダー名
    calendar_url: str | None = None  # iCloud: カレンダーURL（名前より優先）
    auth: str = "oauth"  # Google: "oauth"（利用者のトークン）| "service_account"（共有されたサービスアカウント）


@dataclass(frozen=True)
class Config:
    timezone: ZoneInfo
    days_ahead: int
    calendars: list[CalendarConfig]
    routes: dict[tuple[str, str], Route] = field(default_factory=dict)
    max_deletes: int = 20
    max_delete_ratio: float = 0.5

    def keys(self) -> list[str]:
        return [c.key for c in self.calendars]


class ConfigError(ValueError):
    pass


def load_config(path: Path) -> Config:
    if not path.exists():
        raise ConfigError(f"設定ファイルがありません: {path}（config.example.toml をコピーして作成してください）")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    return parse_config(raw)


def parse_config(raw: dict) -> Config:
    tz = ZoneInfo(raw.get("timezone", "Asia/Tokyo"))
    days = int(raw.get("days_ahead", 120))
    if not 1 <= days <= 366:
        raise ConfigError("days_ahead は 1〜366 で指定してください")
    cals = []
    for i, c in enumerate(raw.get("calendars", [])):
        kind = c.get("kind")
        key = c.get("key", "")
        if not key or not all(ch.isalnum() or ch == "-" for ch in key):
            raise ConfigError(f"calendars[{i}].key は英数字とハイフンで指定してください")
        if kind == "google":
            if not c.get("calendar_id"):
                raise ConfigError(f"calendars[{i}]（{key}）: calendar_id が必要です")
            if c.get("auth", "oauth") not in GOOGLE_AUTH_MODES:
                raise ConfigError(f"calendars[{i}]（{key}）: auth は oauth か service_account です")
            if c.get("auth") == "service_account" and c["calendar_id"] == "primary":
                # サービスアカウントの primary は自分専用の空のカレンダーを指してしまう
                raise ConfigError(
                    f"calendars[{i}]（{key}）: service_account では calendar_id に共有元のカレンダーID（Gmail アドレスなど）を書いてください"
                )
        elif kind == "icloud":
            if not c.get("username"):
                raise ConfigError(f"calendars[{i}]（{key}）: username（Apple ID）が必要です")
            if not (c.get("calendar_name") or c.get("calendar_url")):
                raise ConfigError(f"calendars[{i}]（{key}）: calendar_name か calendar_url が必要です")
        else:
            raise ConfigError(f"calendars[{i}].kind は google か icloud です")
        cals.append(
            CalendarConfig(
                key=key,
                kind=kind,
                account=c.get("account", key),
                calendar_id=c.get("calendar_id"),
                username=c.get("username"),
                calendar_name=c.get("calendar_name"),
                calendar_url=c.get("calendar_url"),
                auth=c.get("auth", "oauth") if kind == "google" else "oauth",
            )
        )
    keys = [c.key for c in cals]
    if len(set(keys)) != len(keys):
        raise ConfigError("calendars.key が重複しています")
    if len(cals) < 2:
        raise ConfigError("カレンダーを2つ以上設定してください")
    routes = _parse_routes(raw.get("routes", []), {c.key: c for c in cals})
    safety = raw.get("safety", {})
    return Config(
        timezone=tz,
        days_ahead=days,
        calendars=cals,
        routes=routes,
        max_deletes=int(safety.get("max_deletes", 20)),
        max_delete_ratio=float(safety.get("max_delete_ratio", 0.5)),
    )


def _parse_routes(raw_routes: list[dict], cals: dict[str, CalendarConfig]) -> dict[tuple[str, str], Route]:
    """[[routes]] を読む。書かれていない組は「全件を予定ありで複製」になる。"""
    routes: dict[tuple[str, str], Route] = {}
    for i, r in enumerate(raw_routes):
        where = f"routes[{i}]"
        src, dst = r.get("from"), r.get("to")
        if src not in cals or dst not in cals:
            raise ConfigError(f"{where}: from / to には calendars の key を指定してください")
        if src == dst:
            raise ConfigError(f"{where}: from と to が同じです")
        if (src, dst) in routes:
            raise ConfigError(f"{where}: {src} → {dst} が重複しています")
        mode = r.get("mode", "busy")
        if mode not in ROUTE_MODES:
            raise ConfigError(f"{where}: mode は busy / full / off のいずれかです")
        colors = r.get("colors")
        colors_via = r.get("colors_via")
        if colors_via is not None:
            if colors is None:
                raise ConfigError(f"{where}: colors_via を使うときは colors も指定してください")
            if colors_via not in cals or cals[colors_via].kind != "google":
                raise ConfigError(f"{where}: colors_via には Google カレンダーの key を指定してください")
            if colors_via in (src, dst):
                raise ConfigError(f"{where}: colors_via は from / to とは別のカレンダーにしてください")
        if colors is not None:
            if cals[src].kind != "google" and colors_via is None:
                raise ConfigError(
                    f"{where}: iCloud の予定には色がありません。colors_via で色を見る Google カレンダーを指定してください"
                )
            colors = [str(c) for c in colors]
            if not colors or not set(colors) <= GOOGLE_COLOR_IDS:
                raise ConfigError(f"{where}: colors は Google の色ID（\"1\"〜\"11\"）で1つ以上指定してください")
            colors = frozenset(colors)
        title_tag = r.get("title_tag")
        if title_tag is not None and (not isinstance(title_tag, str) or not title_tag.strip()):
            raise ConfigError(f"{where}: title_tag は空でない文字列で指定してください")
        routes[(src, dst)] = Route(
            mode=mode, colors=colors, title_tag=title_tag.strip() if title_tag else None, colors_via=colors_via
        )
    return routes
