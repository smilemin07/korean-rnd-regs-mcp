"""기간별 이용 현황 — 재시작을 넘어 일·주·월·연·누적을 센다.

무엇을 하는가(비프로그래머용): 원격(HTTP) 서버에서 서로 다른 API Key 수를 기간별로 세고, 마감된 기간의
숫자만 담은 보고 파일을 만든다. 환경변수 RND_REGS_USAGE_DIR(저장 폴더)과 RND_REGS_USAGE_PEPPER_DIR(비밀값
폴더)이 둘 다 있을 때만 켜진다. 하나라도 없으면 스레드도 파일도 만들지 않는다.

저장하는 것:
  - usage-state.json(0600): 가명(비밀값과 키의 HMAC) → 가장 최근 시점. 시점은 그 주가 끝날 때까지 날짜,
    그 뒤 월 → 연도 → "*"(온 적 있음)로 뭉갠다. 그리고 숫자들.
  - usage-report.json(0640): 마감된 기간의 숫자만. 가명과 열린 기간의 값은 싣지 않는다.
저장하지 않는 것: 키 원문, 검색어, IP, 이용자별 사용 내역. 로그에도 가명을 쓰지 않는다.

규칙:
  - 이용자 수는 따로 세지 않고 하루 마감 때 가명 목록에서 센다(강제 종료 뒤에도 숫자와 목록이 어긋나지 않게).
  - 마감은 세기 전에 한다. 자정 직후 다시 온 이용자의 전날 기록을 덮어쓰지 않게 하기 위해서다.
  - 집계가 고장 나면 집계만 멈춘다. 요청 경로에서는 메모리만 고치고, 잠금·읽기·쓰기는 스레드 1개가 한다.
  - 빠진 구간이 있으면 그 날과 그 날이 든 주·월·연·누적에 incomplete=1을 붙인다(0명과 구분).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("rnd-regs-mcp")

ENV_DIR = "RND_REGS_USAGE_DIR"
ENV_PEPPER_DIR = "RND_REGS_USAGE_PEPPER_DIR"
STATE_NAME = "usage-state.json"
REPORT_NAME = "usage-report.json"
LOCK_NAME = "usage.lock"
PEPPER_NAME = "pepper"

SCHEMA = 1
TOOLS = ("search_provision", "suggest_review_sources", "get_provision_detail", "search_manual",
         "get_manual_section", "list_rule_sets", "health")
FAIL_CLASSES = ("no_key", "key_error", "transient", "not_found_input", "no_result", "partial")
MIN_USERS_FOR_DETAIL = 5       # 그 주·그 달 이용자가 이보다 적으면 내역을 버리고 호출 합계만 남긴다
USERS_CAP = 10_000
STATE_MAX_BYTES = 5_000_000
KEY_MAX_LEN = 256              # main의 관문과 같은 상한
TICK_S = 10.0                  # 바뀐 것이 있을 때 저장하는 주기
RETRY_S = 60.0                 # 열기에 실패했을 때 다시 하는 주기
HEARTBEAT_S = 60.0             # 바뀐 것이 없어도 저장 시각을 갱신하는 주기
GAP_S = 600.0                  # 서버가 멈춘 시간이 이만큼이면 그 구간을 incomplete로 본다
DRIFT_S = 300.0                # 벽시계가 경과 시간과 이만큼 어긋나면 시계 이상
HOLD_ACCEPT_S = 3600.0         # 어긋난 시각이 이만큼 그대로면 스레드가 새 기준으로 받아들인다
GAP_MAX_DAYS = 400
_KST = timezone(timedelta(hours=9))
_ONE = timedelta(days=1)
_PERIODS = ("day", "week", "month", "year")
_PEPPER_RE = re.compile(rb"[0-9a-f]{64}")  # openssl rand -hex 32
_HASH_RE = re.compile(r"[0-9a-f]{32}")
_LABEL_RE = re.compile(r"\*|\d{4}|\d{4}-(0[1-9]|1[0-2])|\d{4}-\d{2}-\d{2}")


# --- 순수 함수 --------------------------------------------------------------
def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def coarsen(label: str, today: date) -> str:
    """가명의 최근 시점을 오늘 기준으로 뭉갠다. 날짜(그 주) → YYYY-MM → YYYY → '*'."""
    if len(label) == 10:
        if monday(date.fromisoformat(label)) == monday(today):
            return label
        label = label[:7]
    t = today.isoformat()
    if len(label) == 7:
        if label == t[:7]:
            return label
        label = label[:4]
    return label if label == t[:4] else "*"


def count_users(users: dict[str, str], day: date) -> dict[str, int]:
    """day를 마감하는 시점의 일·주·월·연·누적. users에는 day보다 뒤의 시점이 없어야 한다."""
    t = day.isoformat()
    week = monday(day).isoformat()
    n = {"day": 0, "week": 0, "month": 0, "year": 0, "all": len(users)}
    for v in users.values():
        if len(v) == 10:
            n["day"] += v == t
            n["week"] += week <= v <= t
        n["month"] += v[:7] == t[:7]
        n["year"] += v[:4] == t[:4]
    return n


def classify(tool: str, has_key: bool, result: object) -> tuple[str | None, str | None]:
    """도구 결과 → (실패 분류 또는 None, 검색 결과 'ok'·'zero' 또는 None).

    분류할 수 없는 모양이면 ('unclassified', None). 응답은 읽기만 한다.
    """
    if result is None:  # 없는 도구·인자 오류·도구 예외
        return "no_result", None
    sc = getattr(result, "structured_content", None)
    if not isinstance(sc, dict):
        return "unclassified", None
    got = any(sc.get(k) for k in ("results", "candidates", "matches"))
    errors = sc.get("errors")
    if not errors:
        if tool == "search_provision":
            return None, "ok" if sc.get("results") else "zero"
        if tool == "search_manual":
            return None, "ok" if sc.get("matches") else "zero"
        return None, None
    if not isinstance(errors, list):
        return "unclassified", None
    codes = {str(e.get("code")) for e in errors if isinstance(e, dict)}
    if got:
        return "partial", None
    if "auth_failed" in codes:
        return ("key_error" if has_key else "no_key"), None
    if any(c in ("timeout", "rate_limited") or c.endswith(("parse_failed", "_unavailable")) for c in codes):
        return "transient", None
    if codes and all(c == "not_found" or c.startswith("invalid_") for c in codes):
        return "not_found_input", None
    return "unclassified", None


class _Off(Exception):
    """집계를 켤 수 없는 이유(고정 문구만 — 경로·내용을 싣지 않는다)."""


# --- 본체 -------------------------------------------------------------------
class PeriodStats:
    def __init__(self, directory: str, pepper_dir: str, rule_ids: dict[str, str],
                 wall=None, mono=None) -> None:
        self._dir = directory
        self._pepper_dir = pepper_dir
        self._rules = dict(rule_ids)  # 문서 제목 → rule_set_id
        self._wall = wall or (lambda: datetime.now(_KST))
        self._mono = mono or _elapsed_clock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ready = False
        self._missed = False          # 준비 전에 온 호출이 있었는가
        self._pepper = b""
        self._s: dict = {}
        self._dirty = False
        self._report_due = False
        self._saved_mono = 0.0
        self._alive = 0.0             # 스레드가 마지막으로 돈 경과 초(멈췄다 깨어난 구간을 알아보려고)
        self._anchor: tuple[float, float] | None = None  # (벽시계 초, 경과 초)
        self._hold: tuple[float, float] | None = None    # (어긋난 정도, 시작한 경과 초)
        self._lock_fd: int | None = None
        self._status = ("", "")

    # --- 요청 경로(메모리만·never-raise) -----------------------------------
    def note_http(self, path: str, has_key: bool) -> None:
        try:
            if has_key or not path.startswith("/mcp"):
                return
            with self._lock:
                if self._enter():
                    self._s["week"]["http_no_key"] += 1
                    self._dirty = True
        except Exception:  # noqa: BLE001 — 집계가 요청을 막지 않게
            pass

    def note_call(self, tool: str, key: str, verified: bool, result: object) -> None:
        try:
            fail, search = classify(tool, bool(key), result)
            rule = None
            if tool == "get_provision_detail" and fail is None:
                sc = getattr(result, "structured_content", None) or {}
                if sc.get("content_format") == "plain_text_verbatim":  # 원문을 돌려준 것만(문서 목록·별표 안내 제외)
                    rule = self._rules.get(sc.get("document_title"))
            with self._lock:
                if not self._enter():
                    return
                s, w = self._s, self._s["week"]
                name = tool if tool in TOOLS else "other"
                w["tools"][name] = w["tools"].get(name, 0) + 1
                if not key:
                    w["calls_no_key"] += 1
                if fail:
                    w["fail"][fail] = w["fail"].get(fail, 0) + 1
                if search:
                    k = f"{tool}_{search}"
                    w["search"][k] = w["search"].get(k, 0) + 1
                if rule:
                    s["month"]["rules"][rule] = s["month"]["rules"].get(rule, 0) + 1
                self._note_user(tool, key, verified, fail)
                self._dirty = True
        except Exception:  # noqa: BLE001
            pass

    def _note_user(self, tool: str, key: str, verified: bool, fail: str | None) -> None:
        if not key or tool == "health" or fail in ("key_error", "no_result") or len(key) > KEY_MAX_LEN:
            return
        users = self._s["users"]
        h = hmac.new(self._pepper, key.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:32]
        if h not in users:
            if not verified:
                self._s["week"]["calls_unverified"] += 1
                return
            if len(users) >= USERS_CAP:
                self._s["saturated"] = 1
                return
        users[h] = self._s["day"]

    def _enter(self) -> bool:
        """세기 전에 부른다(잠금 안). 시계를 보고 지난 날을 마감한다. False면 세지 않는다."""
        if not self._ready:
            self._missed = True
            return False
        now = self._wall()
        if not self._clock_ok(now):
            self._mark_incomplete()
            return False
        self._roll(now.date(), gap=self._was_paused())
        if now.date() < date.fromisoformat(self._s["day"]):
            self._mark_incomplete()  # 시계가 이미 마감한 날로 돌아감 — 열린 날에 센다
            self._mark_closed_incomplete(now.date())
        return True

    def _was_paused(self) -> bool:
        """프로세스가 꺼지지 않은 채 멈췄다 깨어났는가(호스트 절전·docker pause). 스레드가 오래 막힌 경우도 든다."""
        return self._mono() - self._alive > GAP_S

    # --- 시계 --------------------------------------------------------------
    def _clock_ok(self, now: datetime) -> bool:
        wall, mono = now.timestamp(), self._mono()
        if self._anchor is None:
            self._anchor = (wall, mono)
            return True
        drift = (wall - self._anchor[0]) - (mono - self._anchor[1])
        if drift <= DRIFT_S:
            self._hold = None
            return True
        if self._hold is None or abs(drift - self._hold[0]) > DRIFT_S:
            self._hold = (drift, mono)
        return False

    def _accept_clock(self) -> None:
        """(스레드) 어긋난 시각이 한 시간 그대로면 받아들인다. 건너뛴 날은 전부 incomplete로 마감한다.

        여러 날 마감은 오래 걸릴 수 있어, 집계를 잠시 끄고(요청은 그냥 지나간다) 잠금 밖에서 한다.
        """
        with self._lock:
            if self._hold is None or self._mono() - self._hold[1] < HOLD_ACCEPT_S:
                return
            self._ready = False
        now = self._wall()
        self._check_behind(self._s, now)
        self._roll(now.date(), gap=True)
        with self._lock:
            self._anchor, self._hold = (self._wall().timestamp(), self._mono()), None
            self._mark_incomplete()
            self._alive = self._mono()
            self._ready, self._missed = True, False

    @staticmethod
    def _check_behind(state: dict, now: datetime) -> None:
        if (now.date() - date.fromisoformat(state["day"])).days > GAP_MAX_DAYS:
            raise _Off("gap_too_long")

    # --- 마감(잠금 안) ------------------------------------------------------
    def _roll(self, today: date, gap: bool = False) -> None:
        while (day := date.fromisoformat(self._s["day"])) < today:
            if gap:
                self._mark_incomplete()
            self._close(day)
        if gap:
            self._mark_incomplete()

    def _close(self, day: date) -> None:
        s = self._s
        n = count_users(s["users"], day)
        nxt = day + _ONE
        users = {k: coarsen(v, nxt) for k, v in s["users"].items()}  # 실패할 수 있는 계산을 먼저 끝낸다
        closed, inc, base = s["closed"], s["incomplete"], s["base"]

        def entry(p: str) -> dict:
            new = n["all"] - base[p]
            e = {"users": n[p], "new": new, "returning": max(n[p] - new, 0), "total": n["all"],
                 "incomplete": inc[p]}
            base[p], inc[p] = n["all"], 0
            return e

        closed["day"][day.isoformat()] = entry("day")
        if nxt.weekday() == 0:
            w = s["week"]
            e = entry("week")
            e["calls"] = sum(w["tools"].values())
            if e["users"] >= MIN_USERS_FOR_DETAIL:
                e.update({k: v for k, v in w.items()})
            closed["week"][monday(day).isoformat()] = e
            s["week"] = _new_week()
        if nxt.month != day.month:
            e = entry("month")
            rules = s["month"]["rules"]
            e["lookups"] = sum(rules.values())
            if e["users"] >= MIN_USERS_FOR_DETAIL:
                e["rules"] = rules
            closed["month"][day.isoformat()[:7]] = e
            s["month"] = {"rules": {}}
        if nxt.year != day.year:
            closed["year"][day.isoformat()[:4]] = entry("year")
        s["day"] = nxt.isoformat()
        s["users"] = users
        self._dirty = self._report_due = True

    def _mark_incomplete(self) -> None:
        inc = self._s["incomplete"]
        if not all(inc.values()):
            for k in inc:
                inc[k] = 1
            self._dirty = True

    def _mark_closed_incomplete(self, d: date) -> None:
        t = d.isoformat()
        for p, k in (("day", t), ("week", monday(d).isoformat()), ("month", t[:7]), ("year", t[:4])):
            e = self._s["closed"][p].get(k)
            if e and not e["incomplete"]:
                self._s["closed"][p][k] = {**e, "incomplete": 1}  # 저장 중인 사본과 나눠 쓰므로 새로 만든다
                self._dirty = self._report_due = True

    # --- 열기(스레드) -------------------------------------------------------
    def _open(self) -> None:
        """배타 잠금 → 읽기 → 집계 시작. 실패하면 _Off. 읽기 전에는 아무것도 저장하지 않는다."""
        pepper = self._read_pepper()
        self._take_lock()
        try:
            self._load(pepper)
        except BaseException:
            self._release_lock()
            raise

    def _load(self, pepper: bytes) -> None:
        for name in os.listdir(self._dir):
            if name.startswith(".usage-") and name.endswith(".tmp"):
                try:
                    os.unlink(os.path.join(self._dir, name))
                except OSError:
                    pass
        check = hmac.new(pepper, b"usage-pepper-check", hashlib.sha256).hexdigest()[:16]
        report = self._read_json(REPORT_NAME, "report_corrupt")
        state = self._read_json(STATE_NAME, "state_corrupt")
        if state is None:
            if report is not None:
                raise _Off("state_missing")  # 있던 상태가 사라짐 — 누적을 몰래 처음부터 세지 않는다
            state = _new_state(self._wall(), check)
            self._missed = False  # 기록의 시작이라 그 전의 호출은 빠진 것이 아니다
        now = self._wall()
        _validate(state)
        if state["pepper_check"] != check:
            raise _Off("pepper_mismatch")
        if report is not None:
            if not isinstance(report.get("gen"), str) or type(report.get("rev")) is not int:
                raise _Off("report_corrupt")
            if report["gen"] != state["gen"] or report["rev"] > state["rev"]:
                raise _Off("state_older_than_report")
        self._check_behind(state, now)
        gap = self._missed or abs(now.timestamp() - state["saved_at"]) > GAP_S
        # _ready가 False인 동안 요청은 _s를 건드리지 않는다. 여러 날 마감은 오래 걸릴 수 있어 잠금 밖에서 한다.
        self._s, self._pepper = state, pepper
        self._anchor, self._hold = None, None
        self._roll(now.date(), gap=gap)
        with self._lock:
            self._clock_ok(self._wall())  # 읽기가 오래 걸렸을 수 있어 두 시계를 여기서 함께 읽는다
            if self._missed:
                self._mark_incomplete()
            self._missed = False
            self._alive = self._mono()
            self._dirty = self._report_due = True  # 직전에 보고 파일만 못 쓰고 꺼졌을 수 있어 늘 다시 쓴다
            self._ready = True

    def _read_pepper(self) -> bytes:
        try:
            with open(os.path.join(self._pepper_dir, PEPPER_NAME), "rb") as f:
                v = f.read(1024).strip()
            same = os.path.realpath(self._pepper_dir) == os.path.realpath(self._dir)
        except OSError:
            raise _Off("pepper_unreadable") from None
        if not _PEPPER_RE.fullmatch(v):
            raise _Off("pepper_bad_format")
        if same:
            raise _Off("pepper_in_data_dir")
        return v

    def _take_lock(self) -> None:
        if self._lock_fd is not None:
            return
        import fcntl  # Unix 전용 — 꺼진 채 쓰는 Windows 설치본이 import에서 멈추지 않게 여기서 부른다

        fd = -1
        try:
            fd = os.open(os.path.join(self._dir, LOCK_NAME), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise _Off("locked") from None
        except OSError:
            if fd >= 0:
                os.close(fd)
            raise _Off("dir_unusable") from None
        self._lock_fd = fd

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _read_json(self, name: str, reason: str) -> dict | None:
        try:
            with open(os.path.join(self._dir, name), encoding="utf-8") as f:
                v = json.loads(f.read(STATE_MAX_BYTES * 2))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise _Off(reason) from None
        if not isinstance(v, dict):
            raise _Off(reason)
        return v

    # --- 저장(스레드) -------------------------------------------------------
    def _tick(self) -> None:
        """지난 날을 마감하고, 바뀐 것이 있으면 저장한다. 디스크 작업은 잠금 밖에서 한다."""
        self._accept_clock()
        report = snap = None
        with self._lock:
            now = self._wall()
            ok = self._clock_ok(now)
            if ok:
                self._roll(now.date(), gap=self._was_paused())
            else:
                self._mark_incomplete()
            self._alive = self._mono()
            s = self._s
            status = "clock_hold" if not ok else "clock_behind" if now.date().isoformat() < s["day"] else "ok"
            if self._dirty or self._mono() - self._saved_mono >= HEARTBEAT_S:
                s["rev"] += 1
                if status == "ok":  # 시계가 이상한 동안의 시각은 남기지 않는다
                    s["saved_at"] = int(now.timestamp())
                snap = _copy_state(s)
                if self._report_due:
                    report = {k: snap[k] for k in ("schema", "gen", "started", "rev", "saturated", "closed")}
                    report["generated_at"] = now.isoformat(timespec="seconds")
                    report["incomplete_all"] = snap["incomplete"]["all"]
                self._dirty = self._report_due = False
        if snap is None:
            self._set_status(status, "")
            return
        try:
            data = json.dumps(snap, ensure_ascii=False, sort_keys=True).encode("utf-8")
            if len(data) > STATE_MAX_BYTES:
                raise _Off("state_too_large")
            self._write(STATE_NAME, data, 0o600)
            if report is not None:  # 상태를 먼저 확정한다 — 보고가 상태보다 앞서지 않게
                self._write(REPORT_NAME, json.dumps(report, ensure_ascii=False, sort_keys=True,
                                                    indent=1).encode("utf-8"), 0o640)
        except OSError as e:
            with self._lock:
                self._dirty = True
                self._report_due = self._report_due or report is not None
            self._set_status("save_error", type(e).__name__)
            return
        self._saved_mono = self._mono()
        self._set_status(status, "")

    def _write(self, name: str, data: bytes, mode: int) -> None:
        tmp = os.path.join(self._dir, f".usage-{name}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                os.fchmod(f.fileno(), mode)  # umask와 무관하게. 그룹은 폴더의 setgid를 물려받는다
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, os.path.join(self._dir, name))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        dfd = os.open(self._dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    # --- 스레드 -------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="usage-periods", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """시험용 — 스레드를 멈추고 잠금을 놓는다(저장하지 않는다)."""
        self._stop.set()
        if self._thread:
            self._thread.join(5)
        self._release_lock()

    def _run(self) -> None:
        wait = 0.0
        while not self._stop.wait(wait):
            wait = TICK_S
            try:
                if not self._ready:
                    self._open()
                self._tick()
            except Exception as e:  # noqa: BLE001 — 예외 본문은 경로를 담을 수 있어 종류만 남긴다
                # 메모리 상태를 버리고, 다음에 마지막으로 저장된 파일부터 다시 연다.
                wait = RETRY_S
                with self._lock:
                    self._ready, self._missed = False, True
                self._release_lock()
                self._set_status("off", str(e) if isinstance(e, _Off) else type(e).__name__)

    def _set_status(self, status: str, reason: str) -> None:
        """(스레드·잠금 밖) 상태가 바뀔 때와 날짜가 바뀔 때 로그 한 줄. 키·가명·경로는 쓰지 않는다."""
        cur = (status, reason, self._wall().date().isoformat())
        if cur == self._status:
            return
        self._status = cur
        try:
            logger.info("event=usage_store status=%s reason=%s gen=%s rev=%s", status, reason or "-",
                        self._s.get("gen", "-"), self._s.get("rev", "-"))
        except Exception:  # noqa: BLE001 — 로그 실패로 스레드가 끝나지 않게
            pass


# --- 상태 모양 ---------------------------------------------------------------
def _new_week() -> dict:
    return {"tools": {}, "fail": {}, "search": {}, "calls_no_key": 0, "calls_unverified": 0, "http_no_key": 0}


def _new_state(now: datetime, check: str) -> dict:
    return {
        "schema": SCHEMA, "gen": secrets.token_hex(4), "started": now.date().isoformat(), "rev": 0,
        "saved_at": int(now.timestamp()), "pepper_check": check, "day": now.date().isoformat(),
        "users": {}, "saturated": 0, "week": _new_week(), "month": {"rules": {}},
        "base": dict.fromkeys(_PERIODS, 0),
        # 첫 날·주·월·연은 중간에 시작하므로 처음부터 incomplete다. 누적은 기록 시작 이후라는 뜻이라 0.
        "incomplete": {**dict.fromkeys(_PERIODS, 1), "all": 0},
        "closed": {p: {} for p in _PERIODS},
    }


def _validate(s: dict) -> None:
    """읽은 상태를 확인한다. 하나라도 어긋나면 덮어쓰지 않고 멈춘다."""
    def num(v) -> bool:
        return type(v) is int and v >= 0

    def counters(v) -> bool:
        return isinstance(v, dict) and all(isinstance(k, str) and num(n) for k, n in v.items())

    try:
        if s["schema"] != SCHEMA:
            raise _Off("schema_mismatch")
        day = date.fromisoformat(s["day"])
        date.fromisoformat(s["started"])
        for h, v in s["users"].items():
            if not (_HASH_RE.fullmatch(h) and _LABEL_RE.fullmatch(v)):
                raise ValueError
            if len(v) == 10 and not monday(day) <= date.fromisoformat(v) <= day:
                raise ValueError
        week = _new_week()
        ok = (all(num(s[k]) for k in ("rev", "saved_at", "saturated"))
              and all(isinstance(s[k], str) for k in ("gen", "pepper_check"))
              and set(s["week"]) == set(week)
              and all(num(s["week"][k]) if week[k] == 0 else counters(s["week"][k]) for k in week)
              and counters(s["month"]["rules"])
              and all(num(s["base"][p]) and s["base"][p] <= len(s["users"]) for p in _PERIODS)
              and all(s["incomplete"][p] in (0, 1) for p in (*_PERIODS, "all"))
              and all(num(e["incomplete"]) and num(e["users"]) for p in _PERIODS for e in s["closed"][p].values()))
    except (KeyError, TypeError, ValueError, AttributeError):
        ok = False
    if not ok:
        raise _Off("state_corrupt")


def _copy_state(s: dict) -> dict:
    """저장용 사본(잠금 안). 마감된 항목은 다시 고치지 않으므로 겉만 복사한다."""
    c = dict(s)
    c["users"] = dict(s["users"])
    c["week"] = {k: dict(v) if isinstance(v, dict) else v for k, v in s["week"].items()}
    c["month"] = {"rules": dict(s["month"]["rules"])}
    c["base"], c["incomplete"] = dict(s["base"]), dict(s["incomplete"])
    c["closed"] = {p: dict(v) for p, v in s["closed"].items()}
    return c


def _elapsed_clock():
    """부팅 뒤 경과 시간. 절전 시간까지 세는 시계가 있으면 그것을 쓴다."""
    boottime = getattr(time, "CLOCK_BOOTTIME", None)
    if boottime is None:
        return time.monotonic
    return lambda: time.clock_gettime(boottime)


def from_env(rule_ids, env=None) -> PeriodStats | None:
    """환경변수 둘이 모두 있으면 PeriodStats, 아니면 None. rule_ids는 켤 때만 부르는 함수다."""
    env = os.environ if env is None else env
    d, p = (env.get(ENV_DIR) or "").strip(), (env.get(ENV_PEPPER_DIR) or "").strip()
    return PeriodStats(d, p, rule_ids()) if d and p else None
