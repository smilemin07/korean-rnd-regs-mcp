"""서버의 보고 파일(usage-report.json)을 볼트 노트로 옮긴다 — 운영자용, wheel에 포함되지 않는다.

사용 예(E16):
  ssh m8-ts 'cat /opt/regs/usage/usage-report.json' \\
    | /home/smilemin07/my_project/venv/bin/python scripts/import_usage_report.py --note "<볼트 노트 경로>"

보고 파일에는 마감된 기간의 숫자가 처음부터 모두 들어 있어 노트를 통째로 다시 쓴다.
다음이면 노트를 고치지 않고 멈춘다(종료 코드 3): 해석할 수 없음 · 이틀 넘게 낡음 · 세대가 바뀜(누적이 처음부터
다시 시작됨) · 저장 번호가 뒤로 감 · 이 스크립트가 만든 노트가 아님.
세대가 바뀐 것을 확인했으면 --accept-new-gen으로 다시 실행한다(이전 노트는 먼저 다른 이름으로 남길 것).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_KST = timezone(timedelta(hours=9))
STALE = timedelta(days=2)
TITLE = "SP1 - rnd-regs-mcp - 기록 - 기간별 이용 현황"
MARK_RE = re.compile(r"^<!-- usage-report gen=([0-9a-f]{8}) rev=(\d{1,12}) -->$", re.M)
KEY_RE = {"day": r"\d{4}-\d{2}-\d{2}", "week": r"\d{4}-\d{2}-\d{2}", "month": r"\d{4}-\d{2}", "year": r"\d{4}"}
EXTRA_INTS = {"week": {"calls"}, "month": {"lookups"}}
DETAIL = {"week": {"tools", "fail", "search", "calls_no_key", "calls_unverified", "http_no_key"}, "month": {"rules"}}
FAIL_LABEL = {"no_key": "키 없음", "key_error": "키 오류", "transient": "일시 오류·혼잡",
              "not_found_input": "못 찾음·입력 오류", "no_result": "결과 없음", "partial": "일부 실패",
              "unclassified": "분류 못 함"}


class Stop(Exception):
    pass


def parse(text: str) -> dict:
    """보고 파일 → 검증한 dict. 숫자와 정해진 이름만 받는다."""
    try:
        r = json.loads(text)
        r["_at"] = datetime.fromisoformat(r["generated_at"])
        ok = (r["schema"] == 1 and re.fullmatch(r"[0-9a-f]{8}", r["gen"]) and type(r["rev"]) is int
              and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["started"]) and r["_at"].tzinfo is not None
              and type(r["incomplete_all"]) is int and type(r["saturated"]) is int)
        for p, pat in KEY_RE.items():
            ints = {"users", "new", "returning", "total", "incomplete"} | EXTRA_INTS.get(p, set())
            for k, e in r["closed"][p].items():
                detail = set(e) - ints
                ok = ok and re.fullmatch(pat, k) and all(type(e[f]) is int for f in ints)
                ok = ok and (not detail or detail == DETAIL.get(p))
                for f in detail:
                    ok = ok and (type(e[f]) is int if f.startswith(("calls_", "http_")) else all(
                        re.fullmatch(r"[a-z0-9_]{1,60}", n) and type(c) is int for n, c in e[f].items()))
        if not ok:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Stop("보고 파일을 해석할 수 없습니다") from exc
    return r


def _titles() -> dict[str, str]:
    try:
        from korean_rnd_regs_mcp.manifest import load_manifest
        return {r.id: r.title for r in load_manifest()}
    except Exception:  # 패키지가 없는 곳에서도 id로 쓴다
        return {}


def _table(header, rows):
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)] + [
        "| " + " | ".join(str(c) for c in r) + " |" for r in rows]


def _counts(d: dict, label=None) -> str:
    items = sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))
    return " · ".join(f"{(label or {}).get(k, k)} {v}" for k, v in items if v) or "0"


def _new(e: dict) -> list:
    return [e["users"], e["new"], e["returning"], e["total"], "불완전" if e["incomplete"] else ""]


def render(r: dict, created: str, revised: str, titles: dict[str, str]) -> str:
    c = r["closed"]
    head = ["이용자", "신규", "재방문", "누적", "비고"]
    out = ["---", f"created: {created}", f"revised: {revised}", "aliases:", "tags:", "---", "", f"# {TITLE}", "",
           f"<!-- usage-report gen={r['gen']} rev={r['rev']} -->", "",
           f"- 원격 서버(mcp.rndmanagers.org)가 {r['started']}부터 센 숫자다. 보고 파일 작성 시각은 {r['generated_at']}다.",
           "- `scripts/import_usage_report.py`(korean-rnd-regs-mcp 저장소)가 이 노트를 통째로 다시 쓴다. 손으로 고치지 않는다.",
           "- 이용자 = 법제처 확인 이력이 있는 서로 다른 API Key 수다. 사람 수가 아니다. 매뉴얼 도구만 쓰고 확인되지 않은 키는 빠진다.",
           "- 신규 = 기록을 시작한 뒤 처음 온 키. 누적 = 그 기간 끝까지의 전체.",
           "- 불완전 = 서버나 집계가 꺼진 구간 등이 있어 실제보다 작을 수 있다. 기록을 시작한 날·주·월·연도 불완전이다.",
           "- 이용자가 5명 미만인 주·달은 내역 없이 합계만 남는다.",
           "- 마감된 기간만 나온다. 일별 이용자 수는 「일별 이용 현황」 노트와 정의가 달라 다를 수 있다."]
    if r["incomplete_all"]:
        out.append("- 세지 못한 구간이 있어 누적은 실제보다 작을 수 있다.")
    if r["saturated"]:
        out.append("- 가명 상한(1만)에 닿아 그 뒤 새 키는 세지 못했다.")
    for p, name, col in (("year", "연별", "연"), ("month", "월별", "월"), ("week", "주별", "주(월요일)"), ("day", "일별", "날짜")):
        out += ["", f"## {name}", ""]
        ks = sorted(c[p], reverse=True)
        out += _table([col, *head], [[k, *_new(c[p][k])] for k in ks]) if ks else ["아직 마감된 기간이 없다."]
    rows = []
    for k in sorted(c["week"], reverse=True):
        e = c["week"][k]
        if "tools" not in e:
            rows.append([k, e["calls"], "", "", "", "", "이용자 5명 미만"])
            continue
        s = e["search"]
        zero = [f"{n} {s.get(t + '_zero', 0)}/{s.get(t + '_zero', 0) + s.get(t + '_ok', 0)}"
                for n, t in (("규정", "search_provision"), ("매뉴얼", "search_manual"))]
        rows.append([k, e["calls"], _counts(e["tools"]), _counts(e["fail"], FAIL_LABEL), " · ".join(zero),
                     f"도구 {e['calls_no_key']} · 요청 {e['http_no_key']}", f"확인 안 된 키 호출 {e['calls_unverified']}"])
    if rows:
        out += ["", "## 주별 내역", "", "- 0건 검색은 `0건/오류 없이 끝난 검색`이다. 키 없는 요청에는 외부 감시와 연결 확인이 섞여 있다.", "",
                *_table(["주(월요일)", "호출", "tool별", "실패", "0건 검색", "키 없음", "비고"], rows)]
    for k in sorted(c["month"], reverse=True):
        e = c["month"][k]
        out += ["", f"## 규정별 조회 {k}", "", f"- 원문 조회 {e['lookups']}회" + ("" if "rules" in e else " (이용자 5명 미만이라 내역 없음)")]
        if e.get("rules"):
            top = sorted(e["rules"].items(), key=lambda kv: (-kv[1], kv[0]))
            out += ["", *_table(["규정", "조회"], [[titles.get(i, i), n] for i, n in top])]
    return "\n".join(out) + "\n"


def run(note: str, text: str, now: datetime | None = None, accept_new_gen: bool = False) -> int:
    now = now or datetime.now(_KST)
    today = now.date().isoformat()
    try:
        if not note.endswith(".md"):
            raise Stop("--note는 .md 파일이어야 합니다")
        r = parse(text)
        if now - r["_at"] > STALE:
            raise Stop(f"보고 파일이 낡았습니다(작성 {r['generated_at']}). 서버 로그의 event=usage_store를 확인하십시오")
        old, created = None, today
        if os.path.exists(note):
            with open(note, encoding="utf-8") as f:
                old = f.read()
            m = MARK_RE.search(old)
            if not m:
                raise Stop("이 스크립트가 만든 노트가 아닙니다")
            if m.group(1) != r["gen"] and not accept_new_gen:
                raise Stop("세대가 바뀌었습니다 — 누적이 처음부터 다시 시작됐습니다(--accept-new-gen)")
            if m.group(1) == r["gen"] and r["rev"] < int(m.group(2)):
                raise Stop("저장 번호가 뒤로 갔습니다 — 서버가 옛 상태 파일을 쓰고 있을 수 있습니다")
            if m.group(1) == r["gen"] and r["rev"] == int(m.group(2)):
                print("변경 없음")
                return 0
            c = re.search(r"^created: (\d{4}-\d{2}-\d{2})$", old, re.M)
            created = c.group(1) if c else today
        out = render(r, created, today, _titles())
    except Stop as e:
        print(f"중단: 노트를 고치지 않았습니다 — {e}", file=sys.stderr)
        return 3
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(note)), prefix=".usage-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(out)
        os.replace(tmp, note)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    print(f"마감된 일 {len(r['closed']['day'])} · 주 {len(r['closed']['week'])} · 월 {len(r['closed']['month'])} · 연 {len(r['closed']['year'])}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="usage-report.json을 볼트 노트로 옮긴다")
    ap.add_argument("--note", required=True, help="볼트 노트(.md) 경로")
    ap.add_argument("--accept-new-gen", action="store_true", help="세대가 바뀐 것을 확인하고 새로 쓴다")
    a = ap.parse_args(argv)
    return run(a.note, sys.stdin.read(20_000_000), accept_new_gen=a.accept_new_gen)


if __name__ == "__main__":
    sys.exit(main())
