"""기간별 이용 현황(usage_periods) — 네트워크 0. 가짜 키와 임시 폴더만 쓴다."""

import asyncio
import json
import os
import random
import re
import stat
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from korean_rnd_regs_mcp import main, usage_periods as up

KST = timezone(timedelta(hours=9))
ONE = timedelta(days=1)
KEY = "honggildong-test-key"
OK = SimpleNamespace(structured_content={"results": [{"x": 1}]})
RULES = {"국가연구개발혁신법": "innovation_act"}


class Clock:
    def __init__(self, t):
        self.t, self.m, self.skew, self.running = t, 1000.0, timedelta(0), []

    def go(self, delta, alive=True):
        """시간을 보낸다. alive면 그동안 저장 스레드가 돌고 있었던 것으로 둔다(멈춘 서버가 아님)."""
        self.t += delta
        self.m += delta.total_seconds()
        for s in self.running if alive else ():
            if s._ready:
                s._alive = self.m

    def wall(self):
        return self.t + self.skew

    def mono(self):
        return self.m


@pytest.fixture
def box(tmp_path):
    d, p = tmp_path / "data", tmp_path / "secret"
    d.mkdir()
    p.mkdir()
    (p / "pepper").write_text("ab" * 32)
    opened = []

    def make(clock, open_=True):
        s = up.PeriodStats(str(d), str(p), RULES, wall=clock.wall, mono=clock.mono)
        opened.append(s)
        clock.running.append(s)
        if open_:
            s._open()
            s._tick()
        return s

    yield SimpleNamespace(d=d, p=p, make=make)
    for s in opened:
        s.stop()


def crash(s):
    """강제 종료 흉내 — 저장하지 않고 잠금만 풀린다."""
    os.close(s._lock_fd)
    s._lock_fd = None


def T(y, m, d, h=12, mi=0, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=KST)


def closed(s, p):
    return s._s["closed"][p]


def report(box):
    return json.loads((box.d / up.REPORT_NAME).read_text())


# --- 계산 -------------------------------------------------------------------
def test_andy_example_and_new_returning(box):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    for k in ("abc", "bcd"):
        s.note_call("search_provision", k, True, OK)
    c.go(ONE)
    for k in ("bcd", "cde"):
        s.note_call("search_provision", k, True, OK)
    c.go(ONE)
    s._tick()
    d = closed(s, "day")
    assert (d["2026-12-01"]["users"], d["2026-12-01"]["new"]) == (2, 2)
    e = d["2026-12-02"]
    assert (e["users"], e["new"], e["returning"], e["total"]) == (2, 1, 1, 3)
    assert up.count_users(s._s["users"], date(2026, 12, 3))["month"] == 3


@pytest.mark.parametrize("seed", range(40))
def test_random_against_truth_with_crashes(box, seed):
    """무작위 방문·자정 직후·며칠 꺼짐·강제 종료 — 저장된 방문을 기준으로 모든 기간이 맞아야 한다."""
    r = random.Random(seed)
    c = Clock(T(2026, r.randint(8, 12), r.randint(1, 28)))
    s = box.make(c)
    seen, pend = [], []
    for _ in range(250):
        c.go(timedelta(seconds=r.choice([1, 40, 600, 7200, 30000, 90000])))
        if r.random() < 0.3:
            c.go(datetime.combine(c.t.date() + ONE, datetime.min.time(), KST) + timedelta(seconds=r.randint(0, 3)) - c.t)
        k = f"key{r.randrange(12)}"
        s.note_call("search_provision", k, True, OK)
        pend.append((c.t.date(), k))
        if r.random() < 0.7:
            s._tick()
            seen, pend = seen + pend, []
        if r.random() < 0.08:
            crash(s)
            pend = []
            if r.random() < 0.3:
                c.go(timedelta(days=r.randint(1, 40)))
            s = box.make(c)
    if pend:  # 마지막 저장 뒤의 방문은 강제 종료로 잃은 것으로 둔다
        crash(s)
        s = box.make(c)
    c.go(timedelta(days=370))
    s._tick()
    truth, first = {}, {}
    for d, k in seen:
        first.setdefault(k, d)
        for p, q in (("day", d.isoformat()), ("week", up.monday(d).isoformat()), ("month", d.isoformat()[:7]), ("year", d.isoformat()[:4])):
            truth.setdefault((p, q), set()).add(k)
    ends = {"day": lambda q: date.fromisoformat(q), "week": lambda q: date.fromisoformat(q) + 6 * ONE,
            "month": lambda q: (date.fromisoformat(q + "-01") + 32 * ONE).replace(day=1) - ONE,
            "year": lambda q: date(int(q), 12, 31)}
    n = 0
    for p in ends:
        prev = 0
        for q in sorted(closed(s, p)):
            e = closed(s, p)[q]
            total = sum(f <= ends[p](q) for f in first.values())
            assert (e["users"], e["total"], e["new"]) == (len(truth.pop((p, q), ())), total, total - prev), (p, q)
            assert e["returning"] == e["users"] - e["new"]
            prev = total
            n += 1
    assert n > 300 and not truth


def test_midnight_return_keeps_previous_day(box):
    c = Clock(T(2026, 12, 31, 23))
    s = box.make(c)
    s.note_call("search_provision", "a", True, OK)
    s.note_call("search_provision", "b", True, OK)
    c.go(timedelta(hours=1, seconds=3))
    s.note_call("search_provision", "a", True, OK)  # 스레드보다 요청이 먼저 온다
    assert closed(s, "day")["2026-12-31"]["users"] == 2
    assert closed(s, "month")["2026-12"]["users"] == closed(s, "year")["2026"]["users"] == 2


def test_label_never_keeps_date_past_week(box):
    c = Clock(T(2026, 12, 30))
    s = box.make(c)
    s.note_call("search_provision", KEY, True, OK)
    label = lambda: next(iter(s._s["users"].values()))  # noqa: E731
    assert label() == "2026-12-30"
    c.go(4 * ONE)
    s._tick()
    assert label() == "2026-12-30"  # 1월 3일(일) — 같은 주
    c.go(ONE)
    s._tick()
    assert label() == "*"           # 주가 끝나면 월·연도 이미 지났으므로 바로 '*'


# --- 이용자 정의와 분류 --------------------------------------------------------
def R(**k):
    return SimpleNamespace(structured_content=k)


@pytest.mark.parametrize("tool,key,res,exp", [
    ("search_provision", True, None, ("no_result", None)),
    ("search_provision", True, SimpleNamespace(structured_content=None), ("unclassified", None)),
    ("search_provision", False, R(errors=[{"code": "auth_failed"}], results=[]), ("no_key", None)),
    ("search_provision", True, R(errors=[{"code": "auth_failed"}], results=[]), ("key_error", None)),
    ("search_provision", True, R(errors=[{"code": "timeout"}] * 66, results=[]), ("transient", None)),
    ("search_provision", True, R(errors=[{"code": "rate_limited"}], results=[]), ("transient", None)),
    ("search_provision", True, R(errors=[{"code": "timeout"}], results=[1]), ("partial", None)),
    ("search_provision", True, R(errors=[{"code": "invalid_query"}], results=[]), ("not_found_input", None)),
    ("get_provision_detail", True, R(errors=[{"code": "not_found"}]), ("not_found_input", None)),
    ("search_manual", True, R(errors=[{"code": "manual_unavailable"}]), ("transient", None)),
    ("search_provision", True, R(errors=[{"code": "brand_new"}], results=[]), ("unclassified", None)),
    ("search_manual", True, R(errors=[{"code": "manual_b1_unavailable"}]), ("transient", None)),
    ("search_provision", True, R(results=[]), (None, "zero")),
    ("search_provision", True, R(results=[1]), (None, "ok")),
    ("search_manual", True, R(matches=[]), (None, "zero")),
    ("get_provision_detail", True, R(content="x"), (None, None)),
])
def test_classify(tool, key, res, exp):
    assert up.classify(tool, key, res) == exp


def test_user_definition(box):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    bad = R(errors=[{"code": "auth_failed"}], results=[])
    s.note_call("search_manual", "neverchecked", False, R(matches=[1]))  # 확인된 적 없음
    s.note_call("search_provision", "", False, bad)                       # 키 없음
    s.note_call("health", "h", True, R())                                 # health
    s.note_call("nope", "n", True, None)                                  # 없는 도구
    s.note_call("search_provision", "x" * 300, True, OK)                  # 너무 긴 값
    assert len(s._s["users"]) == 0
    s.note_call("search_provision", "a", True, OK)
    c.go(ONE)
    s.note_call("search_manual", "a", False, R(matches=[1]))              # 재시작 뒤에도 목록으로 확인
    c.go(ONE)
    s.note_call("search_provision", "a", False, bad)                      # 폐기된 키
    c.go(ONE)
    s._tick()
    assert [e["users"] for _, e in sorted(closed(s, "day").items())] == [1, 1, 0]
    w = s._s["week"]
    assert (w["calls_no_key"], w["calls_unverified"], w["fail"]) == (1, 1, {"no_key": 1, "no_result": 1, "key_error": 1})


def test_rule_lookup_counts_only_original_text(box):
    """규정별 조회 = 원문을 돌려준 상세 조회만. 문서 목록·별표 안내(본문 없음)는 세지 않는다."""
    s = box.make(Clock(T(2026, 12, 1)))
    base = {"document_title": "국가연구개발혁신법"}
    for extra in ({"unit_type": "document"}, {"content": "안내", "content_format": "oversized_pointer"},
                  {"content": "안내", "content_format": "external_file_only"}):
        s.note_call("get_provision_detail", "a", True, R(**base, **extra))
    assert s._s["month"]["rules"] == {}
    s.note_call("get_provision_detail", "a", True, R(**base, content="제1조", content_format="plain_text_verbatim"))
    assert s._s["month"]["rules"] == {"innovation_act": 1} and s._s["week"]["tools"] == {"get_provision_detail": 4}


def test_details_and_small_group_suppression(box):
    c = Clock(T(2026, 11, 30))  # 월요일
    s = box.make(c)
    det = R(document_title="국가연구개발혁신법", content="x", content_format="plain_text_verbatim")
    for i in range(4):
        s.note_call("get_provision_detail", f"k{i}", True, det)
    s.note_call("get_provision_detail", "k0", True, R(document_title="모르는 제목", content_format="plain_text_verbatim"))
    s.note_http("/mcp", False)
    s.note_http("/mcp", True)
    s.note_http("/health", False)
    c.go(7 * ONE)
    s._tick()
    e = closed(s, "week")["2026-11-30"]
    assert (e["users"], e["calls"]) == (4, 5) and "tools" not in e and "http_no_key" not in e
    m = closed(s, "month")["2026-11"]
    assert m["lookups"] == 4 and "rules" not in m
    for i in range(5):
        s.note_call("get_provision_detail", f"k{i}", True, det)
        s.note_call("evil\nname", f"k{i}", True, OK)
    s.note_http("/mcp", False)
    c.go(7 * ONE)
    s._tick()
    e = closed(s, "week")["2026-12-07"]
    assert e["tools"] == {"get_provision_detail": 5, "other": 5} and e["http_no_key"] == 1
    c.go(25 * ONE)
    s._tick()
    assert closed(s, "month")["2026-12"]["rules"] == {"innovation_act": 5}


# --- 시계 -------------------------------------------------------------------
def test_forward_jump_is_held_then_recovers(box):
    c = Clock(T(2026, 12, 13, 23))
    s = box.make(c)
    s.note_call("search_provision", "a", True, OK)
    c.skew = timedelta(hours=2)
    s.note_call("search_provision", "b", True, OK)
    s._tick()
    assert s._s["day"] == "2026-12-13" and not closed(s, "week") and s._status[0] == "clock_hold"
    c.skew = timedelta(0)
    c.go(timedelta(minutes=5))
    s.note_call("search_provision", "c", True, OK)
    c.go(ONE)
    s._tick()
    e = closed(s, "week")["2026-12-07"]
    assert (e["users"], e["incomplete"]) == (2, 1)


def test_lasting_jump_is_accepted_after_an_hour(box):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    c.skew = timedelta(days=3)
    for _ in range(13):
        s._tick()
        c.go(timedelta(minutes=5))
    s.note_call("search_provision", "a", True, OK)
    assert s._s["day"] == "2026-12-04" and len(s._s["users"]) == 1
    c.go(2 * ONE)
    s._tick()
    d = closed(s, "day")
    assert [d[f"2026-12-0{i}"]["incomplete"] for i in range(1, 6)] == [1, 1, 1, 1, 0]


def test_lasting_jump_is_never_rolled_by_a_request(box):
    """여러 날 마감은 스레드만 한다 — 요청이 이벤트 루프에서 하지 않게."""
    c = Clock(T(2026, 12, 6))
    s = box.make(c)
    c.skew = timedelta(days=300)
    s._tick()
    c.go(timedelta(hours=2))
    s.note_call("search_provision", "a", True, OK)
    assert s._s["day"] == "2026-12-06" and not s._s["users"]
    s._tick()
    assert s._s["day"] > "2027-09-01"
    assert all(e["incomplete"] for p in ("day", "week", "month", "year") for e in closed(s, p).values())


def test_absurd_jump_turns_off(box):
    c = Clock(T(2026, 12, 6))
    s = box.make(c)
    c.skew = timedelta(days=4000)
    s._tick()
    c.go(timedelta(hours=2))
    with pytest.raises(up._Off, match="gap_too_long"):
        s._tick()
    s.note_call("search_provision", "a", True, OK)
    assert not s._ready and json.loads((box.d / up.STATE_NAME).read_text())["day"] == "2026-12-06"


def test_creeping_clock_is_caught(box):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    for _ in range(3):
        c.skew += timedelta(minutes=2)
        c.go(timedelta(seconds=10))
        s._tick()
    assert s._status[0] == "clock_hold"


def test_slow_open_does_not_hold(box):
    c = Clock(T(2026, 12, 1))
    s = box.make(c, open_=False)
    real = s._read_json
    s._read_json = lambda *a: (c.go(timedelta(minutes=6)), real(*a))[1]
    s._open()
    s._tick()
    s.note_call("search_provision", "a", True, OK)
    assert s._status[0] == "ok" and len(s._s["users"]) == 1


def test_clock_back_to_closed_day_marks_that_day(box):
    c = Clock(T(2026, 12, 8, 1))
    s = box.make(c)
    c.go(ONE)
    s._tick()
    crash(s)
    s = box.make(c)
    c.go(ONE)
    s._tick()
    assert closed(s, "day")["2026-12-09"]["incomplete"] == 0
    c.skew = timedelta(hours=-3)
    s.note_call("search_provision", "a", True, OK)
    s._tick()
    assert s._status[0] == "clock_behind" and report(box)["closed"]["day"]["2026-12-09"]["incomplete"] == 1


def test_backward_clock_does_not_reclose(box):
    c = Clock(T(2026, 12, 2, 0, 0, 5))
    s = box.make(c)
    c.skew = timedelta(hours=-3)
    s.note_call("search_provision", "a", True, OK)
    s._tick()
    assert s._s["day"] == "2026-12-02" and len(s._s["users"]) == 1
    c.skew = timedelta(0)
    c.go(timedelta(minutes=1))
    s.note_call("search_provision", "b", True, OK)  # 되돌아온 시각에서 멈추지 않는다
    assert len(s._s["users"]) == 2


# --- 재시작·불완전 ------------------------------------------------------------
def test_short_restart_is_complete_long_gap_is_marked(box):
    c = Clock(T(2026, 11, 29))
    s = box.make(c)
    c.go(2 * ONE)
    s._tick()
    crash(s)
    c.go(timedelta(minutes=2))
    s = box.make(c)
    c.go(ONE)
    s._tick()
    assert closed(s, "day")["2026-12-01"]["incomplete"] == 0
    crash(s)
    c.go(3 * ONE)
    s = box.make(c)
    c.go(3 * ONE)
    s._tick()
    d = closed(s, "day")
    assert [d[f"2026-12-0{i}"]["incomplete"] for i in range(2, 8)] == [1, 1, 1, 1, 0, 0]
    assert s._s["incomplete"]["month"] == s._s["incomplete"]["year"] == s._s["incomplete"]["all"] == 1


@pytest.mark.parametrize("request_first", [True, False])
def test_pause_without_exit_marks_skipped_days(box, request_first):
    """프로세스가 살아 있는 채 멈췄다 깨어난 날(호스트 절전·docker pause)은 0명이 아니라 불완전이다."""
    c = Clock(T(2026, 11, 30))
    s = box.make(c)
    c.go(2 * ONE)
    s._tick()
    c.go(4 * ONE, alive=False)
    if request_first:
        s.note_call("search_provision", "a", True, OK)
    s._tick()
    c.go(2 * ONE)
    s._tick()
    d = closed(s, "day")
    assert [d[f"2026-12-0{i}"]["incomplete"] for i in range(1, 8)] == [0, 1, 1, 1, 1, 1, 0]


def test_calls_before_ready_mark_incomplete(box):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    c.go(ONE)
    s._tick()
    crash(s)
    s = box.make(c, open_=False)
    s.note_call("search_provision", "a", True, OK)
    s._open()
    assert s._s["incomplete"]["day"] == 1 and not s._s["users"]


def test_calls_missed_across_midnight_mark_both_days(box):
    c = Clock(T(2026, 12, 1, 23, 57))
    box.make(c).stop()
    s = box.make(c, open_=False)
    c.go(timedelta(minutes=1))
    s.note_call("search_provision", "a", True, OK)
    c.go(timedelta(minutes=5))
    s._open()
    assert closed(s, "day")["2026-12-01"]["incomplete"] == 1 and s._s["incomplete"]["day"] == 1


def test_report_is_rewritten_after_partial_save(box):
    """상태만 저장되고 보고 파일은 못 쓴 채 꺼진 경우."""
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    old = (box.d / up.REPORT_NAME).read_bytes()
    c.go(ONE)
    s._tick()
    crash(s)
    (box.d / up.REPORT_NAME).write_bytes(old)
    box.make(c)
    assert "2026-12-01" in report(box)["closed"]["day"]


# --- 끄는 조건 ----------------------------------------------------------------
def _off(box, c):
    s = box.make(c, open_=False)
    with pytest.raises(up._Off) as e:
        s._open()
    s.note_call("search_provision", "a", True, OK)  # 꺼져 있어도 조용하다
    assert s._lock_fd is None  # 실패한 채로 잠금을 쥐고 있지 않는다
    return str(e.value)


def test_off_reasons_never_overwrite(box):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    s.note_call("search_provision", "a", True, OK)
    c.go(ONE)
    s._tick()
    crash(s)
    st, rp, pp = box.d / up.STATE_NAME, box.d / up.REPORT_NAME, box.p / "pepper"
    good, goodr = st.read_bytes(), rp.read_bytes()

    def check(reason, clock=c):
        before = st.read_bytes() if st.exists() else None
        assert _off(box, clock) == reason
        assert (st.read_bytes() if st.exists() else None) == before
        st.write_bytes(good)
        rp.write_bytes(goodr)
        pp.write_text("ab" * 32)

    st.write_bytes(good[:50]); check("state_corrupt")  # noqa: E702
    st.write_text("{}"); check("state_corrupt")  # noqa: E702
    st.write_text(good.decode().replace('"schema": 1', '"schema": 2')); check("schema_mismatch")  # noqa: E702
    st.unlink(); check("state_missing")  # noqa: E702
    pp.write_text("cd" * 32); check("pepper_mismatch")  # noqa: E702
    pp.write_text("short"); check("pepper_bad_format")  # noqa: E702
    pp.unlink(); check("pepper_unreadable")  # noqa: E702
    old = json.loads(good); old["rev"] = 0; st.write_text(json.dumps(old)); check("state_older_than_report")  # noqa: E702
    check("gap_too_long", Clock(T(2028, 3, 1)))
    rp.write_text('{"gen": 1}'); check("report_corrupt")  # noqa: E702
    h = next(iter(json.loads(good)["users"]))
    for path, v in ((("users", h), "xxxxxxxxxx"), (("users", h), "2026-12-99"), (("users", h), "2026-12-05"),
                    (("users", h), "2026-13"), (("users", "short"), "*"), (("week", "tools"), []), (("week", "tools"), {"a": "1"}),
                    (("week", "http_no_key"), "1"), (("month", "rules"), 1), (("base", "day"), 99), (("incomplete", "all"), 7)):
        x = json.loads(good)
        x[path[0]][path[1]] = v
        st.write_text(json.dumps(x))
        check("state_corrupt")
    box.make(c)  # 원래대로면 다시 켜진다


def test_missing_or_readonly_dir(box, tmp_path):
    c = Clock(T(2026, 12, 1))
    s = up.PeriodStats(str(tmp_path / "none"), str(box.p), {}, wall=c.wall, mono=c.mono)
    with pytest.raises(up._Off, match="dir_unusable"):
        s._open()
    if os.geteuid() != 0:
        box.d.chmod(0o500)
        assert _off(box, c) == "dir_unusable"
        box.d.chmod(0o700)


def test_second_process_is_locked_out_and_rereads(box):
    c = Clock(T(2026, 12, 1))
    a = box.make(c)
    b = box.make(c, open_=False)
    with pytest.raises(up._Off, match="locked"):
        b._open()
    assert b._lock_fd is None
    a.note_call("search_provision", "x", True, OK)
    a._tick()
    crash(a)
    b._open()
    assert len(b._s["users"]) == 1  # 잠금을 잡은 뒤에 읽는다


# --- 파일 -------------------------------------------------------------------
def test_files_hold_no_key_and_report_no_hash(box, caplog):
    caplog.set_level("DEBUG")
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    s.note_call("search_provision", KEY, True, OK)
    c.go(ONE)
    s._tick()
    st, rp = (box.d / up.STATE_NAME), (box.d / up.REPORT_NAME)
    h = next(iter(s._s["users"]))
    assert KEY not in st.read_text() and h in st.read_text()
    assert KEY not in rp.read_text() and h not in rp.read_text()
    assert h not in caplog.text and KEY not in caplog.text and str(box.d) not in caplog.text
    assert s._s["pepper_check"] not in rp.read_text()
    assert stat.S_IMODE(st.stat().st_mode) == 0o600 and stat.S_IMODE(rp.stat().st_mode) == 0o640
    r = report(box)
    assert set(r) == {"schema", "gen", "started", "rev", "saturated", "closed", "generated_at", "incomplete_all"}
    assert "2026-12-02" not in r["closed"]["day"]  # 열린 날은 없다


def test_users_are_written_in_hash_order(box):
    s = box.make(Clock(T(2026, 12, 1)))
    for i in range(30):
        s.note_call("search_provision", f"k{i}", True, OK)
    s._tick()
    ks = list(json.loads((box.d / up.STATE_NAME).read_text())["users"])
    assert ks == sorted(ks) and len(ks) == 30


def test_save_failure_keeps_counting_and_recovers(box, monkeypatch):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    real = s._write
    monkeypatch.setattr(s, "_write", lambda *a: (_ for _ in ()).throw(OSError(28, "no space /secret/path")))
    s.note_call("search_provision", "a", True, OK)
    c.go(ONE)
    s._tick()
    assert s._status[:2] == ("save_error", "OSError")
    s.note_call("search_provision", "b", True, OK)
    monkeypatch.setattr(s, "_write", real)
    s._tick()
    assert s._status[0] == "ok" and report(box)["closed"]["day"]["2026-12-01"]["users"] == 1
    assert len(json.loads((box.d / up.STATE_NAME).read_text())["users"]) == 2


def test_hung_disk_does_not_block_requests(box, monkeypatch):
    s = box.make(Clock(T(2026, 12, 1)))
    gate, inside = threading.Event(), threading.Event()
    monkeypatch.setattr(s, "_write", lambda *a: (inside.set(), gate.wait(5)))
    s.note_call("search_provision", "a", True, OK)
    t = threading.Thread(target=s._tick)
    t.start()
    assert inside.wait(2)
    t0 = time.perf_counter()
    for i in range(500):
        s.note_call("search_provision", f"k{i}", True, OK)
    took = time.perf_counter() - t0
    gate.set()
    t.join()
    assert took < 0.5


def test_real_write_error_leaves_old_file_and_no_fd(box):
    if os.geteuid() == 0:
        pytest.skip("root는 권한 오류가 나지 않는다")
    s = box.make(Clock(T(2026, 12, 1)))
    before = (box.d / up.STATE_NAME).read_bytes()
    s.note_call("search_provision", "a", True, OK)
    box.d.chmod(0o500)
    fds = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
    for _ in range(20):
        s._tick()
    assert s._status[:2] == ("save_error", "PermissionError") and (box.d / up.STATE_NAME).read_bytes() == before
    assert not fds or len(os.listdir("/proc/self/fd")) == fds
    box.d.chmod(0o700)
    s._tick()
    assert s._status[0] == "ok" and not [n for n in os.listdir(box.d) if n.endswith(".tmp")]


def test_log_is_never_written_inside_the_lock(box, monkeypatch):
    c = Clock(T(2026, 12, 1))
    s = box.make(c)
    seen = []
    monkeypatch.setattr(up.logger, "info", lambda *a: seen.append(s._lock.locked()))
    c.skew = timedelta(hours=2)
    s._tick()
    s._tick()
    c.skew = timedelta(0)
    s._tick()
    s._tick()
    assert len(seen) == 2 and not any(seen)


def test_thread_recovers_after_folder_appears(tmp_path, box, monkeypatch):
    monkeypatch.setattr(up, "RETRY_S", 0.02)
    monkeypatch.setattr(up, "TICK_S", 0.02)
    d = tmp_path / "late"
    s = up.PeriodStats(str(d), str(box.p), {})
    s.start()

    def until(f):
        end = time.time() + 5
        while not f() and time.time() < end:
            time.sleep(0.01)
        assert f()
    until(lambda: s._status[0] == "off")
    d.mkdir()
    until(lambda: s._status[0] == "ok")
    s.note_call("search_provision", "a", True, OK)
    s._roll = lambda *a, **k: 1 / 0  # 예상 못 한 오류 → 버리고 파일부터 다시
    until(lambda: s._status[1] == "ZeroDivisionError")
    del s._roll
    until(lambda: s._status[0] == "ok")
    assert s._lock_fd is not None and s._s["incomplete"]["day"] == 1
    s.stop()


def test_same_folder_for_secret_is_refused(box):
    (box.d / "pepper").write_text("ab" * 32)
    s = up.PeriodStats(str(box.d), str(box.d), {})
    with pytest.raises(up._Off, match="pepper_in_data_dir"):
        s._open()


def test_users_cap(box, monkeypatch):
    monkeypatch.setattr(up, "USERS_CAP", 3)
    s = box.make(Clock(T(2026, 12, 1)))
    for i in range(5):
        s.note_call("search_provision", f"k{i}", True, OK)
    assert len(s._s["users"]) == 3 and s._s["saturated"] == 1


def test_leftover_tmp_removed(box):
    (box.d / ".usage-usage-state.json.tmp").write_text("old")
    box.make(Clock(T(2026, 12, 1)))
    assert not [n for n in os.listdir(box.d) if n.endswith(".tmp")]


def test_sigkill_during_writes_leaves_valid_file(box):
    """실제 스레드로 저장하는 프로세스를 여러 번 강제로 죽여도 파일이 온전하고 이어진다."""
    code = (
        "import sys,time;from types import SimpleNamespace as N;from korean_rnd_regs_mcp import usage_periods as up;"
        "up.TICK_S=0.001;s=up.PeriodStats(sys.argv[1],sys.argv[2],{});s.start();r=N(structured_content={'results':[1]});i=0\n"
        "while True:\n i+=1;s.note_call('search_provision',f'{sys.argv[3]}-{i%50}',True,r);time.sleep(0.0005)\n"
        " if i==60: print('go',flush=True)")
    env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(up.__file__))}
    def saved():
        f = box.d / up.STATE_NAME
        return len(json.loads(f.read_text())["users"]) if f.exists() else 0
    last = 0
    for n in range(6):
        p = subprocess.Popen([sys.executable, "-c", code, str(box.d), str(box.p), f"r{n}"], stdout=subprocess.PIPE, env=env)
        assert p.stdout.readline().strip() == b"go"
        # 디스크가 느린 곳(CI)에서도 새 저장이 한 번은 끝난 뒤에 죽인다
        end = time.time() + 20
        while saved() <= last and time.time() < end:
            time.sleep(0.005)
        seen = saved()
        assert seen > last
        time.sleep(0.013 * n)
        p.kill()
        p.wait()
        s = json.loads((box.d / up.STATE_NAME).read_text())
        up._validate(s)
        assert len(s["users"]) >= seen  # 죽기 전에 저장된 것은 줄지 않는다
        last = len(s["users"])


# --- 서버 연결 ----------------------------------------------------------------
def test_env_both_required():
    assert up.from_env(dict, env={}) is None
    assert up.from_env(dict, env={up.ENV_DIR: "/x"}) is None
    assert up.from_env(dict, env={up.ENV_PEPPER_DIR: "/x", up.ENV_DIR: " "}) is None
    assert up.from_env(dict, env={up.ENV_PEPPER_DIR: "/y", up.ENV_DIR: "/x"}) is not None


def _run_http(monkeypatch):
    async def fake(**k):
        return None
    monkeypatch.setattr(main.mcp, "run_http_async", fake)
    monkeypatch.setattr(main, "_period_stats", None)
    asyncio.run(main._run_http("127.0.0.1", 1))


def test_disabled_starts_no_thread(monkeypatch):
    monkeypatch.delenv(up.ENV_DIR, raising=False)
    monkeypatch.delenv(up.ENV_PEPPER_DIR, raising=False)
    _run_http(monkeypatch)
    assert main._period_stats is None
    assert not [t for t in threading.enumerate() if t.name == "usage-periods"]


def test_enabled_but_broken_still_boots(monkeypatch, tmp_path):
    monkeypatch.setenv(up.ENV_DIR, str(tmp_path / "none"))
    monkeypatch.setenv(up.ENV_PEPPER_DIR, str(tmp_path / "none2"))
    _run_http(monkeypatch)
    main._period_stats.stop()
    assert main._period_stats._status[0] == "off"


def test_middleware_passes_verified_flag_and_same_result(monkeypatch):
    got = []
    monkeypatch.setattr(main, "_period_stats", SimpleNamespace(note_call=lambda *a: got.append(a)))
    main._verified_keys["vk"] = None
    tok = main._request_api_key.set("vk")
    try:
        ctx = SimpleNamespace(message=SimpleNamespace(name="search_provision"))

        async def nxt(_):
            return OK
        assert asyncio.run(main._UsageMiddleware().on_call_tool(ctx, nxt)) is OK
        monkeypatch.setattr(main, "_period_stats", SimpleNamespace(note_call=lambda *a: 1 / 0))
        assert asyncio.run(main._UsageMiddleware().on_call_tool(ctx, nxt)) is OK
    finally:
        main._request_api_key.reset(tok)
        main._verified_keys.pop("vk", None)
    assert got == [("search_provision", "vk", True, OK)]


def test_asgi_layer_counts_keyless_mcp_requests(monkeypatch):
    got = []
    monkeypatch.setattr(main, "_period_stats", SimpleNamespace(note_http=lambda *a: got.append(a)))

    async def app(scope, receive, send):
        return None
    for q in (b"", b"oc=k"):
        asyncio.run(main._OCKeyMiddleware(app)({"type": "http", "path": "/mcp", "query_string": q}, None, None))
    assert got == [("/mcp", False), ("/mcp", True)]


def test_real_tool_result_goes_through(box, monkeypatch):
    """fastmcp의 진짜 도구 결과로 분류·이용자·응답 불변을 확인한다."""
    from fastmcp import Client

    async def go():
        async with Client(main.mcp) as c:
            out = [(await c.call_tool("search_manual", {"query": q})).structured_content for q in ("학생인건비", "없는말없는말")]
            try:
                await c.call_tool("no_such_tool", {})
            except Exception:  # noqa: BLE001
                pass
            return out
    base = asyncio.run(go())
    s = box.make(Clock(T(2026, 12, 1)))
    mw = main._UsageMiddleware()
    monkeypatch.setattr(main, "_period_stats", s)
    old = [m for m in main.mcp.middleware if isinstance(m, main._UsageMiddleware)]  # 다른 시험이 남긴 것
    for m in old:
        main.mcp.middleware.remove(m)
    main.mcp.add_middleware(mw)
    tok = main._request_api_key.set("vk2")
    main._verified_keys["vk2"] = None
    try:
        assert asyncio.run(go()) == base
    finally:
        main.mcp.middleware.remove(mw)
        main.mcp.middleware.extend(old)
        main._request_api_key.reset(tok)
        main._verified_keys.pop("vk2", None)
    w = s._s["week"]
    assert w["search"] == {"search_manual_ok": 1, "search_manual_zero": 1} and w["fail"] == {"no_result": 1}
    assert w["tools"] == {"search_manual": 2, "other": 1} and len(s._s["users"]) == 1


def test_manifest_titles_are_unique():
    """상세 응답에는 규정 제목만 있어 제목으로 규정을 찾는다 — 제목이 겹치면 규정별 조회가 섞인다."""
    m = main.load_manifest()
    assert len({r.title for r in m}) == len(m)
    assert all(re.fullmatch(r"[a-z0-9_]{1,60}", r.id) for r in m)  # 노트 스크립트가 받는 이름
