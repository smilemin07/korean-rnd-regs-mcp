"""보고 파일 → 볼트 노트 스크립트. 네트워크 0."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from korean_rnd_regs_mcp import usage_periods as up

_P = Path(__file__).resolve().parent.parent / "scripts" / "import_usage_report.py"
_spec = importlib.util.spec_from_file_location("import_usage_report", _P)
MOD = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(MOD)
KST = timezone(timedelta(hours=9))


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """서버 코드가 실제로 만든 보고 파일(형식 결박)."""
    t = tmp_path_factory.mktemp("u")
    (t / "d").mkdir()
    (t / "p").mkdir()
    (t / "p" / "pepper").write_text("ab" * 32)
    now = [datetime(2026, 12, 28, 12, tzinfo=KST)]
    s = up.PeriodStats(str(t / "d"), str(t / "p"), {"국가연구개발혁신법": "innovation_act"},
                       wall=lambda: now[0], mono=lambda: now[0].timestamp())
    s._open()
    ok = SimpleNamespace(structured_content={"document_title": "국가연구개발혁신법", "content": "x",
                                            "content_format": "plain_text_verbatim"})
    for i in range(6):
        s.note_call("get_provision_detail", f"k{i}", True, ok)
    s.note_call("search_provision", "k0", True, SimpleNamespace(structured_content={"results": []}))
    now[0] += timedelta(days=8)
    s._tick()
    s.stop()
    return (t / "d" / up.REPORT_NAME).read_text(), now[0]


def test_note_from_real_report(made, tmp_path, capsys):
    text, now = made
    n = tmp_path / "n.md"
    assert MOD.run(str(n), text, now) == 0
    out = n.read_text()
    assert "| 2026-12-28 | 6 | 6 | 0 | 6 | 불완전 |" in out
    assert "| 국가연구개발혁신법 | 6 |" in out and "규정 1/1" in out and "get_provision_detail 6" in out
    assert "**" not in out
    assert MOD.run(str(n), text, now) == 0 and "변경 없음" in capsys.readouterr().out
    assert n.read_text() == out


def test_stops_without_touching_note(made, tmp_path, capsys):
    text, now = made
    n = tmp_path / "n.md"
    MOD.run(str(n), text, now)
    before = n.read_text()
    r = json.loads(text)

    def stop(t, at=now, note=n):
        assert MOD.run(str(note), t, at) == 3
        assert n.read_text() == before
        return capsys.readouterr().err

    assert "해석" in stop("") and "해석" in stop("[]") and "해석" in stop(text[:80])
    assert "낡았" in stop(text, now + timedelta(days=3))
    assert "세대" in stop(json.dumps({**r, "gen": "deadbeef"}))
    assert "뒤로" in stop(json.dumps({**r, "rev": 0}))
    bad = json.loads(text)
    bad["closed"]["day"]["2026-12-28"]["x|y"] = 1
    bad["closed"]["week"]["2026-12-28"]["tools"] = {"a|b": 1}
    assert "해석" in stop(json.dumps(bad))
    for f in ("calls", "tools"):
        bad = json.loads(text)
        del bad["closed"]["week"]["2026-12-28"][f]
        assert "해석" in stop(json.dumps(bad))
    other = tmp_path / "other.md"
    other.write_text("# 다른 노트\n")
    assert "만든 노트가 아닙니다" in stop(text, note=other) and other.read_text() == "# 다른 노트\n"
    assert MOD.run(str(n), json.dumps({**r, "gen": "deadbeef"}), now, accept_new_gen=True) == 0


def test_small_group_has_no_details(made, tmp_path):
    text, now = made
    r = json.loads(text)
    e = r["closed"]["week"]["2026-12-28"]
    r["closed"]["week"]["2026-12-28"] = {k: e[k] for k in ("users", "new", "returning", "total", "incomplete", "calls")}
    n = tmp_path / "n.md"
    assert MOD.run(str(n), json.dumps(r), now) == 0
    assert "이용자 5명 미만" in n.read_text()
