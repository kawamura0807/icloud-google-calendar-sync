"""設定ファイルの経路ルール（[[routes]]）のテスト。"""

import pytest

from calendar_sync.config import ConfigError, parse_config
from calendar_sync.model import Route

BASE = {
    "calendars": [
        {"key": "google-work", "kind": "google", "calendar_id": "primary"},
        {"key": "google-personal", "kind": "google", "calendar_id": "primary"},
        {"key": "icloud", "kind": "icloud", "username": "demo@example.com", "calendar_name": "家族"},
    ]
}


def cfg(routes):
    return parse_config({**BASE, "routes": routes})


def test_経路ルールを読む():
    c = cfg(
        [
            {"from": "google-personal", "to": "google-work", "mode": "full"},
            {"from": "google-work", "to": "icloud", "colors": ["11", 2]},
        ]
    )
    assert c.routes[("google-personal", "google-work")] == Route(mode="full")
    assert c.routes[("google-work", "icloud")] == Route(mode="busy", colors=frozenset({"11", "2"}))
    assert ("icloud", "google-work") not in c.routes  # 未指定は既定（全件を予定あり）


def test_コピーの色で選ぶルール():
    c = cfg([{"from": "icloud", "to": "google-work", "mode": "full", "colors": ["11"], "colors_via": "google-personal"}])
    assert c.routes[("icloud", "google-work")] == Route(
        mode="full", colors=frozenset({"11"}), colors_via="google-personal"
    )


def test_タイトル目印のルール():
    c = cfg([{"from": "icloud", "to": "google-work", "mode": "full", "title_tag": " #仕事 "}])
    assert c.routes[("icloud", "google-work")] == Route(mode="full", title_tag="#仕事")


@pytest.mark.parametrize(
    "route",
    [
        {"from": "google-work", "to": "nope"},
        {"from": "icloud", "to": "icloud"},
        {"from": "google-work", "to": "icloud", "mode": "detail"},
        {"from": "google-work", "to": "icloud", "colors": ["12"]},
        {"from": "google-work", "to": "icloud", "colors": []},
        {"from": "icloud", "to": "google-work", "colors": ["1"]},  # iCloud には色IDがない
        {"from": "icloud", "to": "google-work", "title_tag": ""},
        {"from": "icloud", "to": "google-work", "colors_via": "google-personal"},  # colors なし
        {"from": "icloud", "to": "google-work", "colors": ["11"], "colors_via": "icloud"},
        {"from": "icloud", "to": "google-work", "colors": ["11"], "colors_via": "google-work"},
    ],
)
def test_不正な経路ルールはエラー(route):
    with pytest.raises(ConfigError):
        cfg([route])


def with_google(**extra):
    cals = [dict(BASE["calendars"][1], **extra), BASE["calendars"][2]]
    return parse_config({"calendars": cals})


def test_Googleの認証方式は既定でoauth():
    assert with_google().calendars[0].auth == "oauth"


def test_サービスアカウントは共有元のカレンダーIDで指定する():
    c = with_google(auth="service_account", calendar_id="someone@gmail.com").calendars[0]
    assert (c.auth, c.calendar_id) == ("service_account", "someone@gmail.com")


@pytest.mark.parametrize(
    "extra",
    [
        {"auth": "service_account"},  # primary はサービスアカウント自身の空のカレンダーになる
        {"auth": "password"},
    ],
)
def test_不正な認証方式はエラー(extra):
    with pytest.raises(ConfigError):
        with_google(**extra)
