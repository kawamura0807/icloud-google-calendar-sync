"""CLI の dry-run と書き込みガードのテスト（ネットワークに触れない）。"""

from pathlib import Path

from calendar_sync.cli import main

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "examples" / "demo-config.toml"
FIXTURE = ROOT / "examples" / "demo-fixture.json"


def test_fixtureでdry_runの一覧が出る(capsys):
    assert main(["--config", str(CONFIG), "sync", "--fixture", str(FIXTURE)]) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert "顧客A" not in out, "既定では元予定のタイトルを出さない"
    # google-a=会社, google-b=個人 のデモ。会社⇔他は色で選んだものだけ、個人⇔iCloud は全件
    # iCloud の予定は、個人 Google 側のコピーに色11が付いた1件だけが会社へ出る
    assert "== google-a へ: 作成 2 / 更新 0 / 削除 0" in out
    assert "== google-b へ: 作成 2 / 更新 0 / 削除 2" in out
    assert "== icloud へ: 作成 2 / 更新 0 / 削除 1" in out


def test_allow_writeが無ければapplyは何もせず終了(tmp_path, capsys):
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    assert main(["--config", str(cfg), "sync", "--apply"]) == 2
