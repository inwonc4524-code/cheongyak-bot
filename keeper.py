#!/usr/bin/env python3
"""예약 지킴이 — GitHub 가 빼먹은 예약 실행을 대신 돌려 줘요.

GitHub 의 '예약(schedule)' 실행은 바쁜 날 몇 시간씩 늦거나 아예 빠져요
(2026-12-08~09: 하루 내내 대부분 빠짐). 반면 '직접 실행(workflow_dispatch)'은 바로 돌아요.
그래서 이 지킴이는 5분마다 '예정 시각이 40분 넘게 지났는데 실행이 없는 예약'을 찾아
직접 실행으로 대신 돌려요. 약 5시간 40분 돌고 나면 자기 자신을 다시 불러 이어 가요.

환경 변수
  WATCH   살필 작업 목록, 띄어쓰기로 구분. 예: "stock-bot.yml:slot attention.yml checkup.yml:report=false"
          ':slot' 이 붙으면 빠진 예약 시각(cron 글자)을 slot 입력으로 넘겨요(작업이 그 예약인 척 일해요).
          'a=b' 가 붙으면 그 입력값을 넘겨요.
  GH_TOKEN  github.token (같은 저장소 작업만 부를 수 있어요)
"""
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time

REPO = os.environ["GITHUB_REPOSITORY"]
RUN_ID = int(os.environ.get("GITHUB_RUN_ID") or 0)
WATCH = os.environ.get("WATCH", "").split()
LOOP_MIN = int(os.environ.get("LOOP_MINUTES", "340"))   # 이만큼 돌고 다음 지킴이를 불러요
EVERY_MIN = int(os.environ.get("EVERY_MINUTES", "5"))
LOOK_BACK = dt.timedelta(hours=4)      # 이보다 오래된 예약은 대신 돌리지 않아요 (지난 숫자라서)
GRACE = dt.timedelta(minutes=40)       # 보통 늦는 정도(30~60분)는 기다려 줘요
MATCH = dt.timedelta(minutes=45)       # 예정 45분 전부터 시작된 실행도 '돌았다'로 봐요 (30분 짝 예약 때문)
BUSY = {"queued", "in_progress", "waiting", "pending", "requested"}


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    return r.stdout


def api(path):
    return json.loads(gh("api", path))


def parse(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---- cron 읽기 (분 시 일 월 요일, UTC) ----
def _field(spec, lo, hi):
    vals = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-"))
        else:
            a = int(part)
            b = hi if step > 1 else a
        vals.update(range(a, b + 1, step))
    return vals


class Cron:
    def __init__(self, expr):
        self.expr = expr
        m, h, dom, mon, dow = expr.split()
        self.m, self.h = _field(m, 0, 59), _field(h, 0, 23)
        self.dom, self.mon = _field(dom, 1, 31), _field(mon, 1, 12)
        self.dow = {d % 7 for d in _field(dow, 0, 7)}
        self.dom_any, self.dow_any = dom == "*", dow == "*"

    def match(self, t):
        if t.minute not in self.m or t.hour not in self.h or t.month not in self.mon:
            return False
        d_ok = t.day in self.dom
        w_ok = (t.isoweekday() % 7) in self.dow
        if self.dom_any or self.dow_any:
            return d_ok and w_ok
        return d_ok or w_ok


def crons_of(wf):
    try:
        text = open(f".github/workflows/{wf}", encoding="utf-8").read()
    except OSError:
        return []
    return [Cron(c) for c in re.findall(r'^\s*-\s*cron:\s*["\']([^"\']+)["\']', text, re.M)]


def due_slots(crons, now):
    """지금부터 4시간 전 ~ 40분 전 사이에 예정됐던 (시각, cron) 목록, 오래된 것부터"""
    out = []
    t = (now - LOOK_BACK).replace(second=0, microsecond=0)
    end = now - GRACE
    while t <= end:
        for c in crons:
            if c.match(t):
                out.append((t, c.expr))
        t += dt.timedelta(minutes=1)
    return out


def satisfied(runs, due, expr, uses_slot):
    for r in runs:
        if parse(r["created_at"]) < due - MATCH:
            continue
        if r["event"] != "workflow_dispatch":
            return True               # 예약·push 실행이 그 뒤에 돌았음
        if not uses_slot or expr in (r.get("display_title") or ""):
            return True               # 지킴이(또는 사람)가 이미 대신 돌림
    return False


DISPATCHED = set()


def check_once():
    now = dt.datetime.now(dt.timezone.utc)
    for item in WATCH:
        wf, _, opt = item.partition(":")
        uses_slot = opt == "slot"
        crons = crons_of(wf)
        if not crons:
            continue
        slots = due_slots(crons, now)
        if not slots:
            continue
        try:
            runs = api(f"/repos/{REPO}/actions/workflows/{wf}/runs?per_page=40")["workflow_runs"]
        except Exception as e:
            print(f"  {wf}: 실행 기록을 못 읽음 ({e})")
            continue
        missed = [(t, e) for t, e in slots
                  if (wf, e, t) not in DISPATCHED and not satisfied(runs, t, e, uses_slot)]
        if not missed:
            continue
        if any(r["status"] in BUSY for r in runs):
            print(f"  {wf}: 빠진 예약 {len(missed)}개 — 지금 다른 실행이 돌고 있어 다음 차례에 대신 돌려요")
            continue
        t, expr = missed[0]            # 오래된 것부터 하나씩 (한 줄에 대기 자리는 하나뿐이라서)
        args = ["workflow", "run", wf, "--ref", "main", "-R", REPO]
        if uses_slot:
            args += ["-f", f"slot={expr}"]
        elif "=" in opt:
            args += ["-f", opt]
        kst = (t + dt.timedelta(hours=9)).strftime("%m/%d %H:%M")
        try:
            gh(*args)
            DISPATCHED.add((wf, expr, t))
            print(f"  ✅ {wf}: 한국 {kst} 예약('{expr}')이 빠져서 대신 실행했어요")
        except Exception as e:
            print(f"  ⚠️ {wf}: 대신 실행 실패 ({e})")


def another_keeper_running():
    try:
        runs = api(f"/repos/{REPO}/actions/workflows/keeper.yml/runs?per_page=20")["workflow_runs"]
    except Exception as e:
        print("지킴이 실행 기록을 못 읽음:", e)
        return False
    return any(r["status"] in BUSY and r["id"] < RUN_ID for r in runs)


def main():
    if LOOP_MIN <= 0:
        # 한 번만 살피고 끝내기 (Actions 사용 시간 아끼기 — 매시간 예약으로 불려요)
        print(f"지킴이 한 번 살피기 · 살필 작업: {' '.join(WATCH)}")
        check_once()
        return
    if another_keeper_running():
        print("먼저 시작한 지킴이가 이미 돌고 있어요 → 이번 건 바로 끝내요")
        return
    print(f"지킴이 시작 · 살필 작업: {' '.join(WATCH)}")
    start = time.time()
    while True:
        try:
            check_once()
        except Exception as e:  # 한 번 실패해도 계속 살펴요
            print("  확인 중 오류:", e)
        if time.time() - start > LOOP_MIN * 60:
            break
        time.sleep(EVERY_MIN * 60)
    try:
        gh("workflow", "run", "keeper.yml", "--ref", "main", "-R", REPO)
        print("다음 지킴이를 불렀어요")
    except Exception as e:
        print("다음 지킴이 부르기 실패 (2시간마다 예약으로 다시 시작해요):", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
