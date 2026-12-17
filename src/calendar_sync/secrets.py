"""macOS キーチェーン（keyring 経由）への秘密情報の保存・読み出し。

値そのものはログ・例外メッセージに出さない。
"""

from __future__ import annotations

import keyring

from .config import KEYCHAIN_SERVICE

GOOGLE_CLIENT_ITEM = "google-oauth-client"


def google_token_item(account: str) -> str:
    return f"google-token:{account}"


def google_service_account_item(account: str) -> str:
    return f"google-service-account:{account}"


def icloud_password_item(account: str) -> str:
    return f"icloud-app-password:{account}"


class MissingSecretError(RuntimeError):
    pass


def get_secret(item: str) -> str:
    value = keyring.get_password(KEYCHAIN_SERVICE, item)
    if not value:
        raise MissingSecretError(
            f"キーチェーンに項目がありません（サービス名 {KEYCHAIN_SERVICE} / アカウント名 {item}）。README の手順で登録してください"
        )
    return value


def set_secret(item: str, value: str) -> None:
    keyring.set_password(KEYCHAIN_SERVICE, item, value)
