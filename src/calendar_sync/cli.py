"""コマンドライン入口。

    calendar-sync sync                      # dry-run（既定）。実カレンダーには書き込まない
    calendar-sync sync --fixture FILE       # 認証なしで、保存済みデータから計画だけ出す
    calendar-sync sync --apply              # 書き込み（config の safety.allow_write = true も必要）
    calendar-sync list-calendars            # 設定したアカウントのカレンダー一覧
    calendar-sync auth import-google-client FILE
    calendar-sync auth google ACCOUNT
    calendar-sync auth import-google-service-account ACCOUNT FILE
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import sys
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config, ConfigError, load_config
from .planner import CalendarSnapshot, Plan, UnsafePlanError, build_plan, check_safety
from .report import format_plan

log = logging.getLogger("calendar_sync")

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config.toml"
LOCK_PATH = REPO_ROOT / "state" / "calendar-sync.lock"


def window(cfg: Config, now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now(cfg.timezone)
    start = now.astimezone(cfg.timezone).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=cfg.days_ahead)


def open_calendars(cfg: Config) -> dict:
    from .google_cal import GoogleCalendar
    from .icloud_cal import ICloudCalendar

    out = {}
    for c in cfg.calendars:
        if c.kind == "google":
            out[c.key] = GoogleCalendar(c.key, c.account, c.calendar_id, cfg.timezone, auth=c.auth)
        else:
            out[c.key] = ICloudCalendar(
                c.key, c.username, c.account, cfg.timezone, calendar_name=c.calendar_name, calendar_url=c.calendar_url
            )
    return out


def fetch_all(cals: dict, start: datetime, end: datetime) -> dict[str, CalendarSnapshot]:
    snaps = {}
    for key, cal in cals.items():
        try:
            snaps[key] = cal.fetch(start, end)
        except Exception as e:  # 1つでも読めなければ、その元カレンダー由来のコピーは消さない
            log.error("[%s] 読み取りに失敗しました: %s", key, type(e).__name__)
            log.debug("詳細", exc_info=True)
    return snaps


def snapshots_from_fixture(path: Path, cfg: Config, start: datetime, end: datetime) -> dict[str, CalendarSnapshot]:
    """テスト・デモ用: 保存済みの API 応答から計画を立てる（ネットワークに触れない）。"""
    from . import google_cal, icloud_cal

    data = json.loads(path.read_text(encoding="utf-8"))
    snaps = {}
    for c in cfg.calendars:
        d = data.get(c.key)
        if d is None:
            continue
        if c.kind == "google":
            snaps[c.key] = google_cal.classify(c.key, d["items"], cfg.timezone)
        else:
            objs = [(o["url"], o["ics"]) for o in d["objects"]]
            snaps[c.key] = icloud_cal.classify_objects(c.key, objs, start, end, cfg.timezone, own_emails={c.username})
    return snaps


def apply_plan(plan: Plan, cals: dict, tz=None) -> int:
    """計画を実行する。1件の失敗で止めず、失敗件数を返す（次回の実行で再調整される）。"""
    errors = 0
    for c in plan.creates:
        try:
            cals[c.target].create(c.span, c.content, src_cal=c.source.cal, src_hash=c.source.hash)
            log.info("[%s] 作成 %s", c.target, c.span.describe(tz))
        except Exception as e:
            errors += 1
            log.error("[%s] 作成失敗 %s: %s", c.target, c.span.describe(tz), type(e).__name__)
    for u in plan.updates:
        try:
            cals[u.target].update(u.copy, u.span, u.content)
            log.info("[%s] 更新 %s → %s", u.target, u.copy.span.describe(tz), u.span.describe(tz))
        except Exception as e:
            errors += 1
            log.error("[%s] 更新失敗 %s: %s", u.target, u.span.describe(tz), type(e).__name__)
    for d in plan.deletes:
        try:
            cals[d.target].delete(d.copy)
            log.info("[%s] 削除 %s", d.target, d.copy.span.describe(tz))
        except Exception as e:
            errors += 1
            log.error("[%s] 削除失敗 %s: %s", d.target, d.copy.span.describe(tz), type(e).__name__)
    return errors


def _allow_write(config_path: Path) -> bool:
    with config_path.open("rb") as f:
        return bool(tomllib.load(f).get("safety", {}).get("allow_write", False))


def cmd_sync(args) -> int:
    cfg = load_config(args.config)
    start, end = window(cfg)
    order = cfg.keys()

    if args.apply:
        if args.fixture:
            log.error("--fixture と --apply は同時に使えません")
            return 2
        if not _allow_write(args.config):
            log.error("書き込みは無効です（config.toml の [safety] allow_write = true で有効化。承認後に行うこと）")
            return 2

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.warning("前回の実行が続いているため、今回はスキップします")
            return 0

        if args.fixture:
            cals = {}
            snaps = snapshots_from_fixture(args.fixture, cfg, start, end)
        else:
            cals = open_calendars(cfg)
            snaps = fetch_all(cals, start, end)

        plan = build_plan(snaps, order=order, routes=cfg.routes)
        mode = "APPLY" if args.apply else "DRY-RUN（書き込みなし）"
        print(f"[{mode}] 対象期間 {start.isoformat()} 〜 {end.isoformat()}")
        print(format_plan(plan, order, tz=cfg.timezone, show_titles=args.show_titles and not args.apply))

        try:
            if not args.allow_mass_delete:
                check_safety(plan, snaps, max_deletes=cfg.max_deletes, max_delete_ratio=cfg.max_delete_ratio)
        except UnsafePlanError as e:
            log.error("%s", e)
            return 3

        missing = [k for k in order if k not in snaps]
        if not args.apply:
            return 1 if missing else 0
        errors = apply_plan(plan, cals, cfg.timezone)
        if errors:
            log.error("%d 件の書き込みに失敗しました", errors)
        return 1 if (errors or missing) else 0


def cmd_list_calendars(args) -> int:
    from . import google_cal, icloud_cal

    cfg = load_config(args.config)
    seen = set()
    for c in cfg.calendars:
        if (c.kind, c.account) in seen:
            continue
        seen.add((c.kind, c.account))
        print(f"== {c.kind} / {c.account}")
        if c.kind == "google" and c.auth == "service_account":
            # 共有されたカレンダーはサービスアカウントの一覧に自動では載らないので、設定した ID を直接確かめる
            svc = google_cal.build_service(c.account, c.auth)
            # calendar.events スコープでは calendars.get が使えないので、予定一覧を1件だけ読んで確かめる
            resp = svc.events().list(calendarId=c.calendar_id, maxResults=1).execute()
            print(f"  {resp.get('summary', '')}\tcalendar_id={c.calendar_id}\t（サービスアカウントから予定を読めます）")
        elif c.kind == "google":
            for cid, name, role in google_cal.list_calendars(c.account):
                print(f"  {name}\tcalendar_id={cid}\t権限={role}")
        else:
            for name, url in icloud_cal.list_calendars(c.username, c.account):
                print(f"  {name}\tcalendar_url={url}")
    return 0


def cmd_auth(args) -> int:
    from . import google_cal
    from .secrets import GOOGLE_CLIENT_ITEM, google_service_account_item, set_secret

    if args.auth_cmd == "import-google-client":
        raw = Path(args.file).read_text(encoding="utf-8")
        data = json.loads(raw)
        if "installed" not in data:
            log.error("デスクトップアプリ用の OAuth クライアント JSON ではありません（\"installed\" キーがない）")
            return 2
        set_secret(GOOGLE_CLIENT_ITEM, raw)
        print("OAuth クライアントをキーチェーンに保存しました。元の JSON ファイルは削除してください。")
        return 0
    if args.auth_cmd == "import-google-service-account":
        raw = Path(args.file).read_text(encoding="utf-8")
        try:
            email = google_cal.service_account_email(json.loads(raw))
        except ValueError as e:
            log.error("%s", e)
            return 2
        set_secret(google_service_account_item(args.account), raw)
        print(f"サービスアカウント鍵をキーチェーンに保存しました（{args.account}）。元の JSON ファイルは削除してください。")
        print(f"Google カレンダーの共有設定で、次のアドレスに「予定の変更」権限を付けてください: {email}")
        return 0
    if args.auth_cmd == "google":
        google_cal.authorize(args.account)
        print(f"Google アカウント {args.account} のトークンをキーチェーンに保存しました。")
        return 0
    return 2


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="calendar-sync", description="カレンダー間で「予定あり」ブロックを複製する")
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sync", help="同期（既定は dry-run）")
    s.add_argument("--apply", action="store_true", help="実カレンダーへ書き込む（承認後のみ）")
    s.add_argument("--fixture", type=Path, help="保存済みデータから計画だけ出す（デモ・検証用）")
    s.add_argument("--show-titles", action="store_true", help="dry-run で元予定のタイトルを表示する")
    s.add_argument("--allow-mass-delete", action="store_true", help="削除件数の安全上限を外す")
    s.set_defaults(func=cmd_sync)

    lc = sub.add_parser("list-calendars", help="設定したアカウントのカレンダー一覧")
    lc.set_defaults(func=cmd_list_calendars)

    a = sub.add_parser("auth", help="認証情報をキーチェーンへ登録")
    asub = a.add_subparsers(dest="auth_cmd", required=True)
    ic = asub.add_parser("import-google-client", help="OAuth クライアント JSON をキーチェーンへ取り込む")
    ic.add_argument("file")
    ga = asub.add_parser("google", help="Google アカウントを認可してトークンを保存")
    ga.add_argument("account")
    sa = asub.add_parser("import-google-service-account", help="サービスアカウント鍵 JSON をキーチェーンへ取り込む")
    sa.add_argument("account")
    sa.add_argument("file")
    a.set_defaults(func=cmd_auth)

    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    # 依存ライブラリの DEBUG ログには予定本文が出ることがあるので抑える
    for noisy in ("googleapiclient", "urllib3", "niquests", "google_auth_oauthlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # caldav は iCal の自動修正時に WARNING で予定本文の差分を出すため、ERROR 以上だけにする。
    # caldav はサブモジュールの遅延 import 時に自分でレベルを WARNING に戻すので、
    # setLevel ではなく、上書きされないフィルタで落とす
    logging.getLogger("caldav").addFilter(lambda record: record.levelno >= logging.ERROR)
    try:
        return args.func(args)
    except ConfigError as e:
        log.error("%s", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
