"""
신혼부부 청약 알림 봇
- 청약홈(민영·공공 아파트, 신혼희망타운), LH청약플러스(전국 공고 포함), SH(서울), iH(인천), GH(경기) 공고를 확인해서
  서울·경기·인천 + 신혼부부에게 맞는 새 공고를 휴대폰(ntfy 앱 + 텔레그램)으로 알려줍니다.
- 특별공급 접수 전날 / 접수 당일 / 마감 날에 한 번 더 알려줍니다. (SH·iH·GH 는 공고 글에서 마감일을 찾아 마감 날 알려줘요)

실행:  python bot.py          (보통 실행)
       python bot.py --test   (연결 점검: 시험 알림 + 사이트별 상태 보고)
"""

import datetime as dt
import hashlib
import html as htmllib
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ───────────────────────── 기본 설정 ─────────────────────────
KST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime.now(KST)
TODAY = NOW.date()
BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "seen.json"
SETTINGS = json.loads((BASE / "settings.json").read_text(encoding="utf-8"))

API_KEY = os.environ.get("DATA_GO_KR_KEY", "").strip()
TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
# 여러 명이 받으려면 쉼표로 구분 (예: 남편ID,아내ID)
TG_CHATS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
TEST_MODE = "--test" in sys.argv
LIST_ALL = "--list" in sys.argv
NOTIFY_ERRORS = []
RAW = {}  # 사이트별로 이번에 읽은 전체 공고 수 (걸러내기 전) — 0건 감지용
HEALTH_FILE = BASE / "health.json"

REGIONS = SETTINGS.get("지역", ["서울", "경기"])
PRICE_LIMIT = int(SETTINGS.get("대출쿠폰_분양가_상한_만원", 60000))
AREA_LIMIT = float(SETTINGS.get("대출쿠폰_전용면적_상한_m2", 85))
LOAN_STATUS = SETTINGS.get("청년주택드림대출_은행확인", "확인 필요")
MAX_PUSH = int(SETTINGS.get("한번에_보낼_최대_알림수", 10))
STRONG_WORDS = SETTINGS.get("꼭_포함할_단어", [])
GOOD_WORDS = SETTINGS.get("포함할_단어", [])
BAD_WORDS = SETTINGS.get("뺄_단어", [])
BUDGET = int(SETTINGS.get("분양가_상한_만원", 0) or 0)
TOP_WORDS = SETTINGS.get("우선_알림_단어", ["신혼", "신생아", "신혼희망", "행복주택"])


def is_top(n, info=None):
    """신혼부부 특별공급 또는 행복주택 → 최우선 알림."""
    if info and info.get("newlywed"):
        return True
    text = f"{n.get('title', '')} {n.get('kind', '')}"
    return any(w in text for w in TOP_WORDS)

HEADERS = {"User-Agent": "Mozilla/5.0 (cheongyak-alert-bot)"}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9",
}
TIMEOUT = 30


# ───────────────────────── 작은 도구들 ─────────────────────────
def get(d, *keys, default=""):
    """대소문자 상관없이 여러 후보 이름 중 값이 있는 첫 번째를 돌려줌."""
    lower = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = lower.get(k.lower())
        if v not in (None, "", "-"):
            return v
    return default


def parse_date(s):
    if not s:
        return None
    digits = re.sub(r"\D", "", str(s))[:8]
    if len(digits) != 8:
        return None
    try:
        return dt.date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    except ValueError:
        return None


def md(d):
    """날짜를 '11/20(목)' 처럼 보기 쉽게."""
    if not d:
        return "?"
    return f"{d.month}/{d.day}({'월화수목금토일'[d.weekday()]})"


def hide_key(text):
    """오류 문장 안에 API 키(공공데이터 열쇠)가 섞여 있으면 *** 로 가려요.
    저장소가 공개라서 Actions 기록·health.json·알림에 키가 보이면 안 돼요."""
    text = str(text)
    if API_KEY:
        for k in {API_KEY, requests.utils.quote(API_KEY, safe=""), requests.utils.quote(API_KEY)}:
            text = text.replace(k, "***")
    return re.sub(r"(serviceKey=)[^&\s]+", r"\1***", text)


def short_id(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:12]


def region_ok(*texts):
    joined = " ".join(str(t) for t in texts if t)
    return any(r in joined for r in REGIONS)


def keyword_ok(title, always_keep=False):
    """신혼부부에게 맞는 공고인지 단어로 판단."""
    if any(w in title for w in STRONG_WORDS):
        return True
    if any(w in title for w in BAD_WORDS):
        return False
    if always_keep:
        return True
    return any(w in title for w in GOOD_WORDS)


# ───────────────────────── 저장 상태 ─────────────────────────
def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"initialized": False, "seen": {}, "tracked": {}, "reminded": {}, "warned": {}}


def save_state(state):
    # 너무 오래된 기록은 정리 (파일이 커지지 않게)
    cutoff = (TODAY - dt.timedelta(days=200)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    state["reminded"] = {k: v for k, v in state["reminded"].items() if v >= cutoff}
    state["rn_seen"] = {k: v for k, v in state.get("rn_seen", {}).items() if v >= cutoff}
    state["mc_seen"] = {k: v for k, v in state.get("mc_seen", {}).items() if v >= (TODAY - dt.timedelta(days=1000)).isoformat()}
    state["warned"] = {k: v for k, v in state.get("warned", {}).items() if v >= cutoff}
    state["dl_checked"] = {k: v for k, v in state.get("dl_checked", {}).items()
                           if (v.get("day") if isinstance(v, dict) else "") >= cutoff}
    state["tracked"] = {
        k: v for k, v in state["tracked"].items()
        if (parse_date(v.get("end")) or TODAY) >= TODAY - dt.timedelta(days=3)
    }
    state["last_run"] = NOW.isoformat(timespec="minutes")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ───────────────────────── 휴대폰 알림 (ntfy + 텔레그램) ─────────────────────────
# 같은 알림을 ntfy 와 텔레그램 두 곳으로 보내요. 한쪽이 고장 나도 다른 쪽으로 받아요.
def send_ntfy(title, message, click=None, tags=None, priority=3):
    body = {"topic": TOPIC, "title": title, "message": message, "priority": priority}
    if click:
        body["click"] = click
    if tags:
        body["tags"] = tags
    try:
        r = requests.post("https://ntfy.sh", json=body, timeout=20)
        print(f"ntfy 응답: {r.status_code} (채널 이름 길이 {len(TOPIC)}글자)")
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        print("ntfy 보내기 실패:", e)
        NOTIFY_ERRORS.append(f"ntfy 전송 실패: {e}")
        return False


def _tg_post(body):
    """텔레그램에 보내기. 서버가 늦게 대답하거나(시간 초과) 연결이 끊기면 잠깐 쉬었다가 최대 3번까지 다시.
    (2026-11-17: 'Read timed out'으로 텔레그램만 안 온 일이 있어서 추가)"""
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    last_err = None
    for attempt in range(3):
        try:
            return requests.post(url, json=body, timeout=(10, 60))
        except (requests.Timeout, requests.ConnectionError) as e:
            last_err = e
            print(f"텔레그램 대답 없음 ({attempt + 1}/3) — 잠깐 뒤 다시 보내요")
            time.sleep(5 * (attempt + 1))
    raise last_err


def send_telegram(title, message, click=None, priority=3):
    text = f"<b>{htmllib.escape(title)}</b>\n\n{htmllib.escape(message)}"
    if len(text) > 4000:  # 텔레그램은 한 번에 4096글자까지
        text = text[:4000] + "…"
    ok = True
    for chat_id in TG_CHATS:
        body = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            # 중요도 낮은 알림(점검 경고 등)은 소리 없이
            "disable_notification": priority <= 2,
        }
        if click:
            body["reply_markup"] = {"inline_keyboard": [[{"text": "👉 공고 열기", "url": click}]]}
        try:
            r = _tg_post(body)
            if r.status_code == 400 and click:
                # 링크 버튼이 거절되면 링크를 글로 붙여서 다시 보내기
                body.pop("reply_markup")
                body["text"] = text + f"\n\n🔗 {htmllib.escape(click)}"
                r = _tg_post(body)
            print(f"텔레그램 응답: {r.status_code}")
            if r.status_code == 429:  # 너무 빨리 보내면 잠깐 쉬었다가 한 번 더
                time.sleep(int(r.json().get("parameters", {}).get("retry_after", 3)) + 1)
                r = _tg_post(body)
            if not r.ok:
                raise requests.RequestException(f"{r.status_code} {r.text[:150]}")
        except requests.RequestException as e:
            # 오류 메시지에 봇 토큰이 섞이지 않게 지우기
            msg = str(e).replace(TG_TOKEN, "***")
            print("텔레그램 보내기 실패:", msg)
            NOTIFY_ERRORS.append(f"텔레그램 전송 실패: {msg}")
            ok = False
        time.sleep(0.5)
    return ok


def notify(title, message, click=None, tags=None, priority=3):
    print("\n=== 알림 ===\n" + title + "\n" + message + (f"\n링크: {click}" if click else ""))
    if not TOPIC and not (TG_TOKEN and TG_CHATS):
        print("(알림 채널이 하나도 없어서 실제로 보내지는 않았어요)")
        NOTIFY_ERRORS.append("NTFY_TOPIC 과 텔레그램 비밀값이 모두 비어 있어요 (Secrets 이름 확인)")
        return
    if TOPIC:
        send_ntfy(title, message, click, tags, priority)
    if TG_TOKEN and TG_CHATS:
        send_telegram(title, message, click, priority)


# ───────────────────────── 1) 청약홈 ─────────────────────────
ODCLOUD = "https://api.odcloud.kr/api/ApplyhomeInfoDetailSvc/v1/"


def applyhome_models(house_no):
    """주택형별 정보: 신혼부부 세대수, 6억 이하·85㎡ 이하 집이 있는지."""
    params = {"page": 1, "perPage": 100, "serviceKey": API_KEY,
              "cond[HOUSE_MANAGE_NO::EQ]": house_no}
    r = requests.get(ODCLOUD + "getAPTLttotPblancMdl", params=params, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    rows = r.json().get("data", [])
    newlywed, instt, cheap = 0, 0, []
    min_price = max_price = None
    for m in rows:
        try:
            newlywed += int(float(get(m, "NWWDS_HSHLDCO", default=0) or 0))
            instt += int(float(get(m, "INSTT_RECOMEND_HSHLDCO", default=0) or 0))
        except ValueError:
            pass
        area_txt = str(get(m, "SUPLY_AR", "HOUSE_TY"))
        m_area = re.match(r"\s*0*(\d+(?:\.\d+)?)", str(get(m, "HOUSE_TY")) or area_txt)
        try:
            price = int(float(str(get(m, "LTTOT_TOP_AMOUNT", default=0)).replace(",", "") or 0))
        except ValueError:
            price = 0
        area = float(m_area.group(1)) if m_area else None
        if price:
            min_price = price if min_price is None else min(min_price, price)
            max_price = price if max_price is None else max(max_price, price)
        if price and price <= PRICE_LIMIT and area and area <= AREA_LIMIT:
            cheap.append(f"{area:g}㎡ {price/10000:.1f}억")
    return {"newlywed": newlywed, "instt": instt, "cheap": cheap, "min_price": min_price, "max_price": max_price, "models": len(rows)}


def fetch_applyhome():
    out = []
    start = (TODAY - dt.timedelta(days=45)).isoformat()
    for region in REGIONS:
        params = {"page": 1, "perPage": 200, "serviceKey": API_KEY,
                  "cond[SUBSCRPT_AREA_CODE_NM::EQ]": region,
                  "cond[RCRIT_PBLANC_DE::GTE]": start}
        r = requests.get(ODCLOUD + "getAPTLttotPblancDetail", params=params, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json().get("data", [])
        RAW["청약홈"] = RAW.get("청약홈", 0) + len(data)
        for it in data:
            house_no = str(get(it, "HOUSE_MANAGE_NO"))
            pblanc_no = str(get(it, "PBLANC_NO"))
            sp_start = parse_date(get(it, "SPSPLY_RCEPT_BGNDE"))
            sp_end = parse_date(get(it, "SPSPLY_RCEPT_ENDDE"))
            gen_end = parse_date(get(it, "RCEPT_ENDDE", "GNRL_RNK1_CRSPAREA_ENDDE"))
            end = max([d for d in (sp_end, gen_end) if d], default=None)
            if end and end < TODAY:
                continue  # 이미 끝난 공고
            url = get(it, "PBLANC_URL") or (
                "https://www.applyhome.co.kr/ai/aia/selectAPTLttotPblancDetail.do"
                f"?houseManageNo={house_no}&pblancNo={pblanc_no}")
            kind = get(it, "HOUSE_DTL_SECD_NM", "HOUSE_SECD_NM", default="아파트")
            out.append({
                "id": f"AH-{house_no}-{pblanc_no}",
                "source": "청약홈",
                "title": str(get(it, "HOUSE_NM", default="(이름 없음)")),
                "region": region,
                "address": str(get(it, "HSSPLY_ADRES")),
                "kind": "공공(국민)주택" if "국민" in str(kind) else ("민영 아파트" if "민영" in str(kind) else str(kind)),
                "sp_start": sp_start, "sp_end": sp_end, "end": end,
                "winner": parse_date(get(it, "PRZWNER_PRESNATN_DE")),
                "url": url, "house_no": house_no, "has_special": bool(sp_start),
            })
    return out


# ───────────────────────── 2) LH청약플러스 ─────────────────────────
LH_URL = "https://apis.data.go.kr/B552555/lhLeaseNoticeInfo1/lhLeaseNoticeInfo1"
LH_TYPES = {"05": "분양주택", "39": "신혼희망타운", "06": "임대주택", "13": "주거복지"}


def walk_rows(obj):
    """LH 응답 안에서 공고(PAN_ID 가 있는 칸)를 모두 찾아냄."""
    if isinstance(obj, dict):
        if any(k.upper() == "PAN_ID" for k in obj):
            yield obj
        for v in obj.values():
            yield from walk_rows(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_rows(v)


def lh_get(params):
    """공공데이터포털이 가끔 30초 넘게 늦어서(2026-11-15 아침 ReadTimeout), 한 번 더 기다려 봐요.
    두 번 모두 https 주소로 보내요 (http 는 API 키가 암호 없이 오가서 뺐어요).
    연결이 끊기는 오류(ConnectionError)는 금방 끝나고 잠깐 뒤엔 다시 되는 일이 많아서
    (2026-12-15 22:33 주거복지·접수중), 조금 쉬었다가 한 번 더 물어봐요."""
    last_err = None
    tries = ((TIMEOUT, 0), (60, 3), (60, 8))
    for i, (timeout, rest) in enumerate(tries):
        cut = isinstance(last_err, requests.ConnectionError) and not isinstance(last_err, requests.Timeout)
        if i == 2 and not cut:
            break   # 세 번째는 연결 끊김일 때만 (늦어서 실패한 거면 더 기다리지 않아요)
        time.sleep(rest)
        try:
            r = requests.get(LH_URL, params=params, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last_err = e
    raise last_err


def lh_request(params):
    variants = [
        {},
        {"PAN_ST_DT": (TODAY - dt.timedelta(days=60)).strftime("%Y%m%d"), "PAN_ED_DT": TODAY.strftime("%Y%m%d")},
        {"PAN_ST_DT": (TODAY - dt.timedelta(days=60)).strftime("%Y.%m.%d"), "PAN_ED_DT": TODAY.strftime("%Y.%m.%d")},
    ]
    last_err = None
    for extra in variants:
        try:
            rows = list(walk_rows(lh_get({**params, **extra})))
            if rows:
                return rows
        except (requests.Timeout, requests.ConnectionError):
            raise   # 서버가 늦거나 막힌 것 → 다른 날짜 방식으로 또 묻지 않고 바로 실패 (기다리는 시간이 너무 길어지지 않게)
        except (requests.RequestException, ValueError) as e:
            last_err = e
    if last_err:
        raise last_err
    return []


LH_DIAG = ""


def fetch_lh():
    """종류·상태별로 8번 물어봐요. 몇 번 실패해도 받은 것은 쓰고, 전부 실패할 때만 고장으로 알려요."""
    global LH_DIAG
    out, seen_ids, fails, calls = [], set(), [], 0
    for upp, upp_name in LH_TYPES.items():
        for status in ("공고중", "접수중"):
            params = {"serviceKey": API_KEY, "PG_SZ": 100, "PAGE": 1,
                      "UPP_AIS_TP_CD": upp, "PAN_SS": status}
            calls += 1
            try:
                rows = lh_request(params)
            except (requests.RequestException, ValueError) as e:
                fails.append(f"{upp_name}·{status}: {type(e).__name__}")
                if len(fails) >= 3 and len(fails) == calls:   # 처음부터 3번 연속 실패 = 서버가 쉬는 중 → 그만 물어보기
                    raise RuntimeError(f"서버 응답 없음 (3번 연속 실패) — {fails[0]}")
                continue
            RAW["LH청약플러스"] = RAW.get("LH청약플러스", 0) + len(rows)
            for it in rows:
                pan_id = str(get(it, "PAN_ID"))
                if not pan_id or pan_id in seen_ids:
                    continue
                title = str(get(it, "PAN_NM"))
                area = str(get(it, "CNP_CD_NM"))
                # '전국' 공고(전세임대 등)는 지역 이름이 없어도 서울·경기·인천 사람이 신청할 수 있어서 같이 봐요
                if not (region_ok(area, title) or "전국" in area or "전국" in title):
                    continue
                if not keyword_ok(title, always_keep=upp in ("05", "39")):
                    continue
                end = parse_date(get(it, "CLSG_DT"))
                if end and end < TODAY:
                    continue
                seen_ids.add(pan_id)
                url = get(it, "DTL_URL", "DTL_URL_MOB") or (
                    "https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancInfo.do"
                    f"?panId={pan_id}&ccrCnntSysDsCd={get(it, 'CCR_CNNT_SYS_DS_CD')}"
                    f"&uppAisTpCd={upp}&aisTpCd={get(it, 'AIS_TP_CD')}")
                out.append({
                    "id": f"LH-{pan_id}",
                    "lh": {"PAN_ID": pan_id, "CCR_CNNT_SYS_DS_CD": str(get(it, "CCR_CNNT_SYS_DS_CD")),
                           "SPL_INF_TP_CD": str(get(it, "SPL_INF_TP_CD")), "UPP_AIS_TP_CD": upp,
                           "AIS_TP_CD": str(get(it, "AIS_TP_CD"))},
                    "source": "LH청약플러스",
                    "title": title,
                    "region": area,
                    "address": "",
                    "kind": str(get(it, "AIS_TP_CD_NM", "UPP_AIS_TP_NM", default=upp_name)),
                    "sp_start": None, "sp_end": None, "end": end,
                    "posted": parse_date(get(it, "PAN_NT_ST_DT", "PAN_DT")),
                    "url": url,
                })
    LH_DIAG = f"(일부 못 읽음 {len(fails)}/{calls}: {', '.join(fails[:3])})" if fails else ""
    if fails and len(fails) == calls:
        raise RuntimeError(f"8번 모두 실패 — {fails[0]}")
    return out


# ───────────────────────── 3) SH (서울주거포털) ─────────────────────────
SH_PAGES = {
    "SH 임대": "https://housing.seoul.go.kr/site/main/sh/publicLease/list",
    "SH 임대(국민·공공임대)": "https://housing.seoul.go.kr/site/main/sh/publicLease/02/list",
    "SH 임대(장기전세)": "https://housing.seoul.go.kr/site/main/sh/publicLease/03/list",
    "SH 임대(매입임대)": "https://housing.seoul.go.kr/site/main/sh/publicLease/04/list",
    "SH 임대(행복주택)": "https://housing.seoul.go.kr/site/main/sh/publicLease/07/list",
    "SH 분양": "https://housing.seoul.go.kr/site/main/sh/publicSale/list",
}


SH_DIAG = ""


def fetch_sh():
    if "서울" not in REGIONS:
        return []
    out, errors, table_rows, active_rows, active_titles = [], [], 0, 0, []
    for label, page_url in SH_PAGES.items():
        try:
            r = requests.get(page_url, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as e:
            errors.append(f"{label}: {e}")
            continue
        soup = BeautifulSoup(r.text, "html.parser")
        for tr in soup.select("tr"):
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue
            texts = [td.get_text(" ", strip=True) for td in tds]
            row_text = " ".join(texts)
            table_rows += 1
            if "모집중" not in row_text:
                continue
            active_rows += 1
            title = max(texts, key=len)
            kind = texts[1] if len(texts) > 1 else ""
            if title[:25] not in active_titles:
                active_titles.append(title[:25])
            if not keyword_ok(row_text, always_keep=(label == "SH 분양")):
                continue
            dates = [parse_date(t) for t in texts if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t)]
            link = None
            for a in tr.find_all("a", href=True):
                href = a["href"]
                if href.startswith("javascript"):
                    continue
                link = requests.compat.urljoin(page_url, href)
                if "바로가기" in a.get_text():
                    break
            if any(o["id"] == f"SH-{short_id(title)}" for o in out):
                continue
            out.append({
                "id": f"SH-{short_id(title)}",
                "source": label,
                "title": title,
                "region": "서울",
                "address": "",
                "kind": kind,
                "sp_start": None, "sp_end": None, "end": None,
                "posted": dates[0] if dates else None,
                "url": link or page_url,
            })
    global SH_DIAG
    RAW["SH(서울주거포털)"] = table_rows
    SH_DIAG = f"(표 {table_rows}줄 · 모집중 {active_rows}줄)" + (
        "\n   모집중: " + " / ".join(active_titles[:5]) if active_titles else "")
    print("SH:", SH_DIAG, f"신혼부부용 {len(out)}건")
    if len(errors) == len(SH_PAGES):
        raise RuntimeError("; ".join(errors)[:200])
    if errors:
        SH_DIAG += f" · 못 연 목록 {len(errors)}개"
    if table_rows == 0:
        raise RuntimeError(f"페이지는 열렸는데 공고 표를 못 찾았어요 (받은 글자 수 {len(r.text)})")
    return out


# ───────────────────────── 3-2) iH (인천도시공사) ─────────────────────────
IH_DIAG = ""
IH_SKIP = ("발표", "결과", "당첨자", "명단", "계약", "서류제출", "동호수", "동·호", "선정", "정정", "연기", "취소")


def ih_rows(html, base):
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for a in soup.find_all("a"):
        text = " ".join(a.get_text(" ", strip=True).split())
        if len(text) < 8 or "모집" not in text:
            continue
        holder = a.find_parent(["tr", "li"]) or a
        row_text = " ".join(holder.get_text(" ", strip=True).split())
        m = re.search(r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", row_text)
        posted = None
        if m:
            try:
                posted = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                pass
        href = a.get("href") or ""
        link = base if (not href or href.startswith(("javascript", "#"))) else requests.compat.urljoin(base, href)
        mm = re.search(r"마감\s*(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", row_text)
        if mm:
            try:
                if dt.date(int(mm.group(1)), int(mm.group(2)), int(mm.group(3))) < TODAY:
                    continue  # 이미 마감된 공고
            except ValueError:
                pass
        end = None
        if mm:
            try:
                end = dt.date(int(mm.group(1)), int(mm.group(2)), int(mm.group(3)))
            except ValueError:
                pass
        rows.append({"title": re.sub(r"\s*마감\s*20\d{2}.*$", "", text), "row": row_text, "posted": posted,
                     "url": link, "end": end})
    return rows


def fetch_ih():
    global IH_DIAG
    if "인천" not in REGIONS:
        return []
    pages = SETTINGS.get("iH_게시판", ["https://www.ih.co.kr"])
    rows, opened, errs, card_count = [], 0, [], 0
    for url in pages:
        try:
            r = requests.get(url, headers=HEADERS, timeout=12)
            r.raise_for_status()
        except requests.RequestException as e:
            errs.append(f"{url.split('/')[2]}: {type(e).__name__}")
            continue
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        opened += 1
        if "jugeo.co.kr" in url:
            # 주거나침반: iH 카드만 (아래쪽 '비슷한 공고'의 LH·GH 공고는 빼요)
            cards = jugeo_cards(r.text, url, "IH")
            card_count += len(cards)
            rows.extend({"title": c["title"], "row": f"{c['place']} {c['title']}", "posted": None,
                         "url": c["url"], "end": c["end"]}
                        for c in cards if not (c["end"] and c["end"] < TODAY))
            continue
        found = ih_rows(r.text, url)
        if not found:
            # 첫 화면이면 '모집공고' 게시판 링크를 찾아 한 번 더 들어감
            soup = BeautifulSoup(r.text, "html.parser")
            for a in soup.find_all("a", href=True):
                t = a.get_text(" ", strip=True)
                if ("모집공고" in t or "분양" in t and "임대" in t) and not a["href"].startswith("javascript"):
                    sub = requests.compat.urljoin(url, a["href"])
                    try:
                        r2 = requests.get(sub, headers=HEADERS, timeout=TIMEOUT)
                    except requests.RequestException as e:
                        # 하위 게시판 하나가 안 열려도 iH 전체를 실패로 만들지 않아요
                        errs.append(f"{sub.split('/')[2]}(하위): {type(e).__name__}")
                        continue
                    if r2.ok:
                        if not r2.encoding or r2.encoding.lower() == "iso-8859-1":
                            r2.encoding = r2.apparent_encoding
                        found = ih_rows(r2.text, sub)
                        if found:
                            break
        rows.extend(found)
    out, kept = [], 0
    for row in rows:
        title = row["title"]
        if any(w in title for w in IH_SKIP):
            continue
        if row["posted"] and row["posted"] < TODAY - dt.timedelta(days=60):
            continue
        if not keyword_ok(title, always_keep=False):
            continue
        nid = f"IH-{short_id(title)}"
        if any(o["id"] == nid for o in out):
            continue
        kept += 1
        out.append({
            "id": nid, "source": "iH(인천도시공사)", "title": title[:80], "region": "인천",
            "address": "", "kind": "인천 공공임대·분양",
            "sp_start": None, "sp_end": None, "end": row.get("end"),
            "posted": row["posted"], "url": row["url"],
        })
    RAW["iH(인천도시공사)"] = max(len(rows), card_count)   # 마감된 공고도 읽었으면 '읽기는 됨'
    IH_DIAG = f"(모집 글 {len(rows)}개 중 신혼부부용 {kept}개" + (f", 주거나침반 iH 공고 {card_count}개 읽음" if card_count else "") + ")" + (f" · 못 연 곳: {', '.join(errs)}" if errs else "")
    if not opened:
        raise RuntimeError("iH 공고를 볼 수 있는 곳을 하나도 못 열었어요: " + ", ".join(errs))
    if opened and not rows and not card_count:
        raise RuntimeError("페이지는 열렸는데 모집공고 글을 못 찾았어요")
    return out


# ───────────────────────── 3-3) GH (경기주택도시공사) ─────────────────────────
# GH 공식 홈페이지 임대 공고는 봇이 읽기 어려워서, GH 공고를 모아 보여주는 '주거나침반' 페이지를 읽어요.
# (GH 분양 아파트는 청약홈에도 올라와서 청약홈 쪽에서 알려줘요)
GH_DIAG = ""
KO_DATE = r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})"


def ko_date(m):
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except (ValueError, AttributeError):
        return None


def jugeo_cards(html, base, agency):
    """주거나침반 페이지의 공고 카드(기관 표시 · 지역 · 제목 · 마감일)를 읽어요.
    페이지 아래쪽 '비슷한 공고'에는 다른 기관(LH·GH 등) 공고도 섞여 있어서, 기관 표시가 맞는 카드만 가져요."""
    soup = BeautifulSoup(html, "html.parser")
    cards = []
    for a in soup.find_all("a", href=True):
        h3 = a.find("h3")
        if not h3:
            continue
        badge = a.find("div", string=re.compile(r"^\s*[A-Za-z]{2,4}\s*$"))
        if not badge or badge.get_text(strip=True).upper() != agency:
            continue
        title = " ".join(h3.get_text(" ", strip=True).split())
        spans = [" ".join(s.get_text(" ", strip=True).split()) for s in a.find_all("span")]
        place = next((s for s in spans if "·" in s or "도" in s or "시" in s), "")
        end = start = None
        for s in spans:
            if s.startswith("마감"):
                end = ko_date(re.search(KO_DATE, s))
            elif "접수" in s and "시작" in s:
                start = ko_date(re.search(KO_DATE, s))
        cards.append({"title": title, "place": place, "start": start, "end": end,
                      "url": requests.compat.urljoin(base, a["href"])})
    return cards


def fetch_gh():
    global GH_DIAG
    if "경기" not in REGIONS:
        return []
    pages = SETTINGS.get("GH_게시판", ["https://jugeo.co.kr/announcements/agency/gh"])
    cards, errs = [], []
    for url in pages:
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as e:
            errs.append(f"{url.split('/')[2]}: {type(e).__name__}")
            continue
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        cards.extend(jugeo_cards(r.text, url, "GH"))
    out = []
    for c in cards:
        if c["end"] and c["end"] < TODAY:
            continue  # 이미 마감된 공고
        if "모집" not in c["title"] or any(w in c["title"] for w in IH_SKIP):
            continue
        if not keyword_ok(c["title"], always_keep=False):
            continue
        nid = f"GH-{short_id(c['title'])}"
        if any(o["id"] == nid for o in out):
            continue
        town = c["place"].split("·")[-1].strip().replace("경기도 ", "")
        out.append({
            "id": nid, "source": "GH(경기주택도시공사)", "title": c["title"][:80],
            "region": f"경기 {town}".strip(), "address": c["place"].split("·")[-1].strip(),
            "kind": "경기 공공임대",
            "sp_start": None, "sp_end": None, "end": c["end"], "start": c["start"],
            "posted": None, "url": c["url"],
        })
    RAW["GH(경기주택도시공사)"] = len(cards)
    GH_DIAG = f"(공고 {len(cards)}개 중 지금·곧 접수하는 신혼부부용 {len(out)}개)" + (
        f" · 못 연 곳: {', '.join(errs)}" if errs else "")
    if errs and len(errs) == len(pages):
        raise RuntimeError("GH 공고를 볼 수 있는 곳을 하나도 못 열었어요: " + ", ".join(errs))
    if not cards:
        raise RuntimeError("페이지는 열렸는데 GH 공고 글을 못 찾았어요")
    return out


# ───────────────────────── 3-4) 마감일 찾기 (SH·iH·GH) ─────────────────────────
# SH·iH·GH 목록에는 마감일이 없는 경우가 많아서, 공고 글을 한 번 열어 '접수기간 ~ 마감' 을 읽어요.
PERIOD_WORDS = r"(?:접수\s*기간|신청\s*기간|청약\s*접수|모집\s*기간|접수\s*일정|신청\s*일정)"


def period_from_text(text):
    """'접수기간 : 2026.12.21.(월) ~ 2027.01.04.(월)' 또는 '신청 기간 2026. 12. 16.(수) ~ 12. 24.(목)' → (시작, 마감)."""
    text = " ".join(htmllib.unescape(text).split())
    for m in re.finditer(PERIOD_WORDS, text):
        chunk = text[m.end(): m.end() + 120]
        d1 = re.search(KO_DATE, chunk)
        if not d1:
            continue
        start = ko_date(d1)
        rest = chunk[d1.end():]
        tilde = re.match(r"[^~∼～]{0,20}[~∼～]\s*", rest)
        if not tilde:
            return start, None
        rest = rest[tilde.end():]
        d2 = re.match(KO_DATE, rest)
        if d2:
            return start, ko_date(d2)
        d2 = re.match(r"(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", rest)   # 마감에 연도가 없을 때 (12. 24.)
        if d2 and start:
            try:
                end = dt.date(start.year, int(d2.group(1)), int(d2.group(2)))
                if end < start:
                    end = dt.date(start.year + 1, end.month, end.day)
                return start, end
            except ValueError:
                pass
        return start, None
    return None, None


def detail_period(url):
    r = requests.get(url, headers=BROWSER_HEADERS, timeout=15)
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding
    text = BeautifulSoup(r.text, "html.parser").get_text(" ")
    return period_from_text(text)


def fill_deadlines(items, state, limit=20):
    """마감일을 모르는 SH·iH·GH 공고는 공고 글을 열어 마감일을 찾아요. 한 공고는 한 번만 열어요."""
    checked = state.setdefault("dl_checked", {})
    opened = 0
    for n in items:
        if n.get("end") or not n["source"].startswith(("SH", "iH", "GH")):
            continue
        if n["id"] in checked:
            saved = checked[n["id"]]
            n["end"] = parse_date(saved.get("end")) if isinstance(saved, dict) else None
            continue
        if opened >= limit:
            break
        opened += 1
        try:
            start, end = detail_period(n["url"])
        except Exception as e:
            print("마감일 못 읽음:", n["title"][:30], type(e).__name__)
            continue  # 다음 실행 때 다시 시도
        n["end"] = end
        if start and not n.get("start"):
            n["start"] = start
        checked[n["id"]] = {"end": end.isoformat() if end else None, "day": TODAY.isoformat()}


# ───────────────────────── 4) 다문화 특별공급 안내 게시판 ─────────────────────────
MC_MAIN = ("다문화",)
MC_HOUSING = ("특별공급", "기관추천", "특별분양", "분양", "국민주택", "주택공급")


def fetch_multicultural():
    """서울시·관악구 게시판에서 '다문화 + 특별공급' 글을 찾음."""
    pages = SETTINGS.get("다문화_게시판", {})
    found, ok, errors = [], 0, []
    for label, page_url in pages.items():
        try:
            # 관악구가족센터는 봇 이름이 붙은 접속을 막는 것 같아서(매번 HTTPError) 보통 브라우저처럼 접속해요
            r = requests.get(page_url, headers=BROWSER_HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding
            html = r.text
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            errors.append(f"{label}: {type(e).__name__}" + (f" {code}" if code else ""))
            continue
        ok += 1
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            text = " ".join(a.get_text(" ", strip=True).split())
            if len(text) < 6 or not any(w in text for w in MC_MAIN) or not any(w in text for w in MC_HOUSING):
                continue
            href = a["href"]
            link = page_url if href.startswith(("javascript", "#")) else requests.compat.urljoin(page_url, href)
            nid = f"MC-{short_id(text)}"
            if all(f["id"] != nid for f in found):
                found.append({"id": nid, "title": text[:80], "url": link, "board": label})
    diag = f"게시판 {ok}/{len(pages)}곳 읽음" + (f" (못 읽음: {', '.join(errors)})" if errors else "")
    if pages and ok == 0:
        raise RuntimeError(diag)
    return found, diag


# ───────────────────────── 5) 규제지역 변경 뉴스 ─────────────────────────
REG_NEWS_Q = ["조정대상지역 지정", "조정대상지역 해제", "투기과열지구 지정", "투기과열지구 해제", "규제지역 추가 지정"]


def fetch_reg_news():
    from email.utils import parsedate_to_datetime
    out = []
    for q in REG_NEWS_Q:
        r = requests.get("https://news.google.com/rss/search",
                         params={"q": f"{q} when:7d", "hl": "ko", "gl": "KR", "ceid": "KR:ko"},
                         headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        for item in soup.find_all("item"):
            title = item.title.get_text(strip=True) if item.title else ""
            if not re.search(r"조정대상지역|투기과열지구|규제지역", title):
                continue
            if not re.search(r"지정|해제|추가|확대|풀", title):
                continue
            if not re.search(r"서울|경기|인천|수도권|[가-힣]{1,4}(시|구|군)", title):
                continue
            try:
                # html.parser 는 태그 이름을 소문자로 바꿔서 'pubdate' 로 찾아야 해요
                pub = item.find("pubdate") or item.find("pubDate")
                when = parsedate_to_datetime(pub.get_text(strip=True)).date()
                if when < TODAY - dt.timedelta(days=7):
                    continue
            except Exception:
                pass
            link = item.link.next_sibling if item.link and not item.link.get_text(strip=True) else (item.link.get_text(strip=True) if item.link else "")
            if all(o["title"] != title for o in out):
                out.append({"id": f"RN-{short_id(title)}", "title": title, "url": str(link).strip()})
    return out


# ───────────────────────── 알림 문장 만들기 ─────────────────────────
def loan_line(info):
    if not info or not info.get("cheap"):
        return None
    note = {"확인 완료": "쓸 수 있어요 ✅",
            "해당 안 됨": "은행 확인 결과 해당 안 돼요."}.get(LOAN_STATUS, "은행 확인이 필요해요.")
    return f"⭐ 저금리 대출(청년주택드림대출) 가능 주택형: {', '.join(info['cheap'][:3])} → {note}"


# ───────────────────────── 주소 찾기 (공고 안을 들여다봄) ─────────────────────────
ADDR_RE = re.compile(
    r"((?:서울특별시|서울시|서울|경기도|경기|인천광역시|인천)\s*[가-힣]{1,5}(?:시|군|구)"
    r"(?:\s*[가-힣]{1,5}구)?(?:\s*[가-힣0-9]{1,10}(?:동|읍|면|리|로|길|지구|블록))?)")
ADDR_KEYS = ("소재지", "위치", "주소", "단지위치", "공급위치", "대상지")
LH_DTL_URL = "https://apis.data.go.kr/B552555/lhLeaseNoticeDtlInfo1/getLeaseNoticeDtlInfo1"


def addr_from_text(text):
    text = " ".join(text.split())
    for key in ADDR_KEYS:
        for m in re.finditer(key, text):
            hit = ADDR_RE.search(text, m.end(), m.end() + 80)
            if hit:
                return hit.group(1).strip()
    return ""


def addr_from_lh_api(n):
    codes = n.get("lh")
    if not codes or not API_KEY:
        return ""
    r = requests.get(LH_DTL_URL, params={"serviceKey": API_KEY, **codes}, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    found = []  # (키 이름, 주소)

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if "ADR" in k.upper() and isinstance(v, str) and v.strip():
                    found.append((k.upper(), v.strip()))
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(r.json())
    print("LH 상세 주소 칸:", [k for k, _ in found][:8])
    # 계약 장소(LH 지역본부 사무실) 주소는 빼고, 단지 소재지 주소만 씀
    homes = [a for k, a in found if "CTRT" not in k and "PLC" not in k and "CNT" not in k]
    homes = [a for a in homes if ADDR_RE.search(a)] or homes
    uniq = list(dict.fromkeys(homes))
    return " / ".join(uniq[:2])


def find_address(n):
    """주소가 없는 공고는 상세 정보나 공고 페이지를 열어서 주소를 찾아요."""
    if n.get("address"):
        return
    addr = ""
    try:
        addr = addr_from_lh_api(n)
    except Exception as e:
        print("LH 상세 주소 실패:", n["title"][:20], type(e).__name__)
    if not addr and n.get("url", "").startswith("http"):
        try:
            r = requests.get(n["url"], headers=HEADERS, timeout=TIMEOUT)
            if r.ok:
                if not r.encoding or r.encoding.lower() == "iso-8859-1":
                    r.encoding = r.apparent_encoding
                addr = addr_from_text(BeautifulSoup(r.text, "html.parser").get_text(" "))
        except Exception as e:
            print("공고 페이지 주소 실패:", n["title"][:20], type(e).__name__)
    if not addr:
        hit = ADDR_RE.search(n.get("title", ""))
        addr = hit.group(1) if hit else ""
    n["address"] = addr
    n["address_found"] = bool(addr)


REG_AREAS = SETTINGS.get("규제지역", {})


def reg_status(n):
    """'규제' / '비규제' / '일부 규제' / '' (모름)."""
    text = f"{n.get('region', '')} {n.get('address', '')} {n.get('title', '')}"
    if "서울" in text:
        return "규제"
    for city, districts in REG_AREAS.items():
        if city == "서울":
            continue
        if districts and any(d in text for d in districts):
            return "규제"
        if city in text:
            if not districts:
                return "규제"
            # 'OO시 OO구' 가 보이는데 그 구가 규제 목록에 없으면 비규제
            gu = re.search(city + r"(?:시)?\s*([가-힣]{1,4}구)", text)
            return "비규제" if gu else "일부 규제"
    if "인천" in text or "경기" in text:
        return "비규제"
    return ""


def is_rental(n):
    """빌려 사는 집(임대) 공고인지. 분양전환 임대도 처음엔 빌려 사는 집이라 임대로 봐요."""
    text = f"{n.get('kind', '')} {n.get('title', '')}"
    rental = any(w in text for w in ("임대", "행복주택", "장기전세", "미리내집"))
    sale = "분양" in text.replace("분양전환", "")
    return rental and not sale


def reg_line(n):
    if is_rental(n):
        return None  # 임대는 집을 사는 게 아니라서 대출 비율(LTV) 줄이 필요 없어요
    st = reg_status(n)
    return {
        "규제": "🏛️ 규제지역이에요. LTV(집값 대비 대출 한도)는 40%예요. 생애 첫 집이면 70%까지 돼요.",
        "비규제": "🏛️ 비규제지역이에요. LTV(집값 대비 대출 한도)는 70%예요.",
        "일부 규제": "🏛️ 이 시는 일부 구만 규제지역이에요. 공고문에서 정확한 주소를 확인하세요.",
    }.get(st)


def reg_tag(n):
    return {"규제": " · 규제", "비규제": " · 비규제", "일부 규제": " · 규제?"}.get(reg_status(n), "")


def price_line(n, info):
    if info and info.get("min_price"):
        lo, hi = info["min_price"] / 10000, (info.get("max_price") or info["min_price"]) / 10000
        return (f"💰 얼마: 분양가(새 아파트를 처음 파는 값) 약 {lo:.1f}억" + (f" ~ {hi:.1f}억" if hi - lo >= 0.05 else "")
                + "이에요.")
    text = f"{n.get('kind', '')} {n.get('title', '')}"
    if "분양" in text or "신혼희망" in text or "뉴:홈" in text or "뉴홈" in text:
        return "💰 얼마: 분양가(새 아파트를 처음 파는 값)는 공고문에서 확인하세요."
    if "임대" in text or "행복주택" in text:
        return "💰 얼마: 임대(사지 않고 빌려 사는 집)예요. 보증금과 월세를 내요. 금액은 공고문에서 확인하세요."
    return None


def who_line(n):
    """누가 신청할 수 있는지 짧게. 공고마다 세부 조건이 달라서 큰 기준만 적어요."""
    text = f"{n.get('kind', '')} {n.get('title', '')}"
    if "다문화" in text:
        who = "다문화가족(외국 국적 배우자가 있는 가족)이에요."
    elif "신혼희망" in text:
        who = "무주택(집이 없는) 신혼부부예요. 결혼 7년 이내이거나 6세 이하 자녀가 있으면 돼요."
    elif "행복주택" in text:
        who = "무주택(집이 없는) 청년, 신혼부부 등이에요."
    elif any(k in text for k in ("국민임대", "영구임대", "매입임대", "전세임대", "임대")):
        who = "무주택 가구 중 소득(버는 돈)과 자산(가진 재산)이 기준 이하인 가구예요."
    elif "민영" in text:
        who = ("청약통장(아파트 신청에 쓰는 저축 통장)이 있으면 돼요. "
               "특별공급(일부 물량을 따로 먼저 뽑는 것)은 무주택자만 가능해요.")
    elif any(k in text for k in ("공공", "국민", "뉴:홈", "뉴홈", "분양")):
        who = "무주택 세대(집이 없는 가구)여야 하고, 청약통장(아파트 신청에 쓰는 저축 통장)이 필요해요."
    else:
        return "🙋 누가: 공고문에서 확인하세요."
    return f"🙋 누가: {who} 세부 조건은 공고문에서 확인하세요."


def build_message(n, info=None):
    lines = [f"🏠 {n['title']}"]
    if "다문화" in n["title"]:
        lines.append("🌏 다문화가족 대상 공고예요!")
    # 1) 어디 → 2) 얼마 → 3) 언제 → 4) 누가 순서로 먼저 보여 줘요
    if n.get("address"):
        lines.append(f"📍 어디: {n['address']}")
    elif n.get("address_found") is False:
        lines.append("📍 어디: 공고문에서 확인하세요.")
    pl = price_line(n, info)
    if pl:
        lines.append(pl)
    if n.get("sp_start"):
        lines.append(f"📅 언제: 특별공급(일부 물량을 따로 먼저 뽑는 것) 접수 {md(n['sp_start'])} ~ {md(n.get('sp_end') or n['sp_start'])}")
    elif n.get("end"):
        lines.append(f"📅 언제: " + (f"{md(n['start'])} ~ " if n.get("start") else "") + f"{md(n['end'])} 접수예요. {md(n['end'])}이 마감일이에요.")
    elif n.get("start"):
        lines.append(f"📅 언제: {md(n['start'])}부터 접수해요. 마감일은 공고문에서 확인하세요.")
    lines.append(who_line(n))
    # 그 밖의 정보
    lines.append(f"🏷️ 종류: {n['kind']} · 출처: {n['source']}")
    rl = reg_line(n)
    if rl:
        lines.append(rl)
    if info:
        if info.get("newlywed"):
            lines.append(f"💑 신혼부부 특별공급: {info['newlywed']}세대(가구)를 따로 뽑아요.")
        if info.get("instt") and "공공" in str(n.get("kind")):
            lines.append(f"🌏 기관추천 특별공급: {info['instt']}세대예요. 다문화가족 물량이 여기 들어 있을 수 있어요(공고문 확인).")
    if n.get("winner"):
        lines.append(f"🎉 당첨자 발표: {md(n['winner'])}")
    ll = loan_line(info)
    if ll:
        lines.append(ll)
    lines.append("👉 알림을 누르면 공고문이 열려요.")
    return "\n\n".join(lines)


def is_star(info):
    return bool(info and info.get("cheap"))


# ───────────────────────── 날짜 다시 알려주기 ─────────────────────────
def send_reminders(state):
    tomorrow = TODAY + dt.timedelta(days=1)
    for nid, t in state["tracked"].items():
        checks = [
            ("sp_eve", parse_date(t.get("sp_start")), tomorrow, "⏰ 내일 특별공급 접수 시작!"),
            ("sp_day", parse_date(t.get("sp_start")), TODAY, "🔔 오늘 특별공급 접수일이에요!"),
            ("end_day", parse_date(t.get("end")), TODAY, "⚠️ 오늘 마감이에요!"),
        ]
        for kind, date, when, title in checks:
            key = f"{nid}:{kind}"
            if date and date == when and key not in state["reminded"]:
                if kind == "end_day" and t.get("sp_start") and parse_date(t.get("sp_end")) != date:
                    continue  # 일반공급 마감은 신혼부부에게 덜 중요해서 생략
                notify(title, f"🏠 {t['title']}\n\n📅 {md(date)}\n\n👉 알림을 누르면 공고문이 열려요.",
                       click=t.get("url"), tags=["alarm_clock"], priority=4)
                state["reminded"][key] = TODAY.isoformat()


# ───────────────────────── 메인 ─────────────────────────
def save_health(status):
    """사이트별로 '읽은 전체 공고 수'를 health.json 에 남겨요.
    점검 봇(CheckUp_MasterBot)이 이걸 보고, 0건이나 오류가 오래 이어지면 '고장 의심' 알림을 보내요."""
    old = {}
    if HEALTH_FILE.exists():
        try:
            old = json.loads(HEALTH_FILE.read_text(encoding="utf-8")).get("sources", {})
        except json.JSONDecodeError:
            pass
    now = NOW.isoformat(timespec="minutes")
    sources = {}
    for name, st in status.items():
        if name not in RAW and not st.startswith("❌"):
            continue  # 개수를 셀 수 없는 항목(뉴스 등)은 빼요
        prev = old.get(name, {})
        ok = not st.startswith("❌")
        read = RAW.get(name) if ok else None
        sources[name] = {
            "read": read,
            "ok": ok,
            "status": st[:150],
            "zero_since": (prev.get("zero_since") or now) if ok and read == 0 else None,
            "error_since": (prev.get("error_since") or now) if not ok else None,
            "last_good": now if ok and read else prev.get("last_good"),
        }
    HEALTH_FILE.write_text(json.dumps({"updated": now, "alert_hours": 24, "sources": sources},
                                      ensure_ascii=False, indent=1), encoding="utf-8")


def main():
    state = load_state()
    if not API_KEY:
        print("DATA_GO_KR_KEY 가 없어요. 청약홈·LH는 건너뛰어요.")

    sources = {
        "청약홈": fetch_applyhome if API_KEY else None,
        "LH청약플러스": fetch_lh if API_KEY else None,
        "SH(서울주거포털)": fetch_sh,
        "iH(인천도시공사)": fetch_ih,
        "GH(경기주택도시공사)": fetch_gh,
    }
    results, status = [], {}
    for name, fn in sources.items():
        if fn is None:
            status[name] = "⏭️ 키 없음"
            continue
        try:
            items = fn()
            results.extend(items)
            status[name] = f"✅ {len(items)}건" + (f" {SH_DIAG}" if name.startswith("SH") else "") \
                + (f" {IH_DIAG}" if name.startswith("iH") else "") \
                + (f" {GH_DIAG}" if name.startswith("GH") else "") + (
                f" {LH_DIAG}" if name.startswith("LH") and LH_DIAG else "")
        except Exception as e:  # 한 사이트가 고장 나도 나머지는 계속
            status[name] = f"❌ {type(e).__name__}: {hide_key(e)[:120]}"
    mc_items = []
    try:
        mc_items, mc_diag = fetch_multicultural()
        status["다문화 게시판"] = f"✅ {mc_diag}"
    except Exception as e:
        status["다문화 게시판"] = f"❌ {hide_key(e)[:150]}"
    print("사이트 상태:", status, "| 읽은 전체 공고 수:", RAW)
    try:
        save_health(status)
    except Exception as e:
        print("health.json 저장 실패:", e)

    # 새 공고 고르기
    if state.get("initialized") and not state.get("ih_initialized") and any(n["source"].startswith("iH") for n in results):
        ih_now = [n for n in results if n["source"].startswith("iH")]
        notify("🏙️ 인천(iH) 공고도 이제 지켜봐요!",
               f"지금 iH 게시판에 있는 신혼부부용 모집 공고 {len(ih_now)}건:\n\n"
               + "\n\n".join(f"• {n['title'][:40]}" for n in ih_now[:10])
               + "\n\n앞으로 새 공고가 올라오면 하나씩 알려드릴게요.",
               click="https://www.ih.co.kr", tags=["house"])
        for n in ih_now:
            state["seen"][n["id"]] = TODAY.isoformat()
    if any(n["source"].startswith("iH") for n in results) or not state.get("initialized"):
        state["ih_initialized"] = True
    # GH(경기)도 처음 붙는 날에는 지금 있는 공고를 한 번에 묶어서 알려요 (알림이 한꺼번에 쏟아지지 않게)
    gh_now = [n for n in results if n["source"].startswith("GH")]
    if state.get("initialized") and not state.get("gh_initialized") and gh_now:
        fill_deadlines(gh_now, state)
        notify("🏞️ 경기(GH) 공고도 이제 지켜봐요!",
               f"지금 GH에 있는 신혼부부용 모집 공고 {len(gh_now)}건:\n\n"
               + "\n\n".join(f"• {n['title'][:40]}"
                             + (f" ({md(n['end'])} 마감)" if n.get("end") else
                                (f" ({md(n['start'])} 접수 시작)" if n.get("start") else ""))
                             for n in gh_now[:10])
               + "\n\n앞으로 새 공고가 올라오면 하나씩 알려드릴게요.",
               click=SETTINGS.get("GH_게시판", ["https://jugeo.co.kr/announcements/agency/gh"])[0], tags=["house"])
        for n in gh_now:
            state["seen"][n["id"]] = TODAY.isoformat()
    if gh_now or not state.get("initialized"):
        state["gh_initialized"] = True
    new_items = [n for n in results if n["id"] not in state["seen"]]
    infos = {}
    for n in (results if LIST_ALL or TEST_MODE or not state.get("initialized") else new_items):
        if n["source"] == "청약홈":
            try:
                infos[n["id"]] = applyhome_models(n["house_no"])
            except Exception as e:
                print("주택형 정보 실패:", n["title"], hide_key(e))

    # 신혼 특별공급이 확실히 없는 청약홈 공고는 빼기
    def wanted(n):
        if n["source"] != "청약홈":
            return True
        info = infos.get(n["id"])
        if info and info["models"] and info["newlywed"] == 0:
            return False
        if BUDGET and info and info.get("min_price") and info["min_price"] > BUDGET:
            return False  # 가장 싼 집도 예산보다 비싸면 빼기
        return n["has_special"] or info is None
    order = lambda n: (not is_top(n, infos.get(n["id"])), not is_star(infos.get(n["id"])),
                       n.get("sp_start") or n.get("end") or dt.date.max)
    picked = sorted([n for n in new_items if wanted(n)], key=order)
    current = sorted([n for n in results if wanted(n)], key=order)
    # SH·iH·GH 공고는 마감일을 공고 글에서 찾아요 (마감 날 다시 알려주려고)
    try:
        fill_deadlines(current, state)
    except Exception as e:
        print("마감일 찾기 실패:", hide_key(e))

    # 규제지역 변경 뉴스 (하루 한 번)
    if state.get("reg_news_day") != TODAY.isoformat():
        try:
            news = fetch_reg_news()
            rn_seen = state.setdefault("rn_seen", {})
            fresh = [x for x in news if x["id"] not in rn_seen]
            for x in news:
                rn_seen[x["id"]] = TODAY.isoformat()
            if fresh and state.get("rn_initialized"):
                notify("📰 규제지역이 바뀌었을 수 있어요",
                       "\n\n".join(f"• {x['title'][:60]}" for x in fresh[:5])
                       + "\n\nClaude가 매주 월요일에 확인해서 봇의 규제지역 목록을 고쳐요.",
                       click=fresh[0]["url"] or None, tags=["newspaper"], priority=3)
            state["rn_initialized"] = True
            state["reg_news_day"] = TODAY.isoformat()
            status["규제지역 뉴스"] = f"✅ 이번 주 관련 기사 {len(news)}건"
        except Exception as e:
            status["규제지역 뉴스"] = f"❌ {type(e).__name__}"

    if TEST_MODE:
        notify("🧪 청약 봇 연결 점검",
               "휴대폰 알림이 잘 와요!\n\n" + "\n\n".join(f"{k}: {v}" for k, v in status.items())
               + f"\n\n지금 진행 중인 신혼부부용 공고: {len(current)}건"
               + f"\n(그중 오늘 처음 본 새 공고: {len(picked)}건)",
               tags=["white_check_mark"])

    def push_each(items, header):
        for n in items[:MAX_PUSH]:
            info = infos.get(n["id"])
            star = " ⭐" if is_star(info) else ""
            find_address(n)
            top = is_top(n, info)
            label = "💑 " if top else ""
            notify(f"{label}{header} [{n['region'][:2]}{reg_tag(n)}]{star}", build_message(n, info),
                   click=n["url"], tags=["house"], priority=5 if top else (4 if star else 3))
        if len(items) > MAX_PUSH:
            rest = items[MAX_PUSH:]
            notify(f"📋 공고 {len(rest)}건 더 있어요",
                   "\n\n".join(f"• {n['title'][:30]}" for n in rest[:25])
                   + "\n\n링크와 함께 전부 받으려면 GitHub Actions에서 '목록 전체 다시 받기'를 체크하고 실행하세요.",
                   tags=["house"])

    if LIST_ALL:
        notify("📋 지금 진행 중인 공고 전체", f"{len(current)}건을 하나씩 보내드릴게요. 알림을 누르면 그 공고가 열려요.", tags=["house"])
        saved_max = MAX_PUSH
        globals()["MAX_PUSH"] = 50
        push_each(current, "📌 진행 중 공고")
        globals()["MAX_PUSH"] = saved_max
    elif not state.get("initialized"):
        notify("🏠 청약 봇 시작!", f"지금 진행 중인 신혼부부용 공고 {len(current)}건을 하나씩 보내드릴게요.\n알림을 누르면 그 공고가 바로 열려요.", tags=["house"])
        push_each(current, "📌 진행 중 공고")
    else:
        push_each(picked, "🆕 새 청약 공고")
    state["initialized"] = True

    # 기록 남기기 (아직 진행 중인 공고는 날짜를 새로 적어서, 오래돼도 다시 알리지 않게)
    for n in results:
        state["seen"][n["id"]] = TODAY.isoformat()
    # SH·iH·GH 는 전에 알린 공고라도 마감일을 새로 알게 되면 '오늘 마감' 알림 목록에 넣어요
    later = [n for n in current if n not in picked and n["id"] not in state["tracked"]
             and n["source"].startswith(("SH", "iH", "GH")) and n.get("end") and n["end"] >= TODAY]
    for n in picked + later:
        if n.get("sp_start") or n.get("end"):
            state["tracked"][n["id"]] = {
                "title": n["title"], "url": n["url"],
                "sp_start": n["sp_start"].isoformat() if n.get("sp_start") else None,
                "sp_end": n["sp_end"].isoformat() if n.get("sp_end") else None,
                "end": n["end"].isoformat() if n.get("end") else None,
            }

    # 다문화 특별공급 안내: 처음엔 조용히 기록만, 그 뒤 새 글이 보이면 알림
    mc_seen = state.setdefault("mc_seen", {})
    first_mc = not state.get("mc_initialized")
    for it in mc_items:
        if it["id"] in mc_seen:
            continue
        mc_seen[it["id"]] = TODAY.isoformat()
        if not first_mc:
            notify("🌏 다문화가족 특별공급 안내가 올라왔어요!",
                   f"📋 {it['title']}\n\n🏛️ {it['board']}\n\n"
                   "⚠️ 다문화 특공은 아파트 공고보다 먼저, 가족센터(관악구가족센터 02-883-9383)에 추천 신청을 해야 해요."
                   "\n\n👉 눌러서 안내 보기", click=it["url"], tags=["earth_asia"], priority=5)
    state["mc_initialized"] = True

    send_reminders(state)

    # 사이트 고장 경고 (하루 한 번만)
    broken = {k: v for k, v in status.items() if v.startswith("❌")}
    warn_key = TODAY.isoformat()
    if broken and state.setdefault("warned", {}).get("last") != warn_key:
        notify("🛠️ 청약 봇 점검 필요", "아래 사이트를 못 읽었어요. Claude에게 이 메시지를 보여주세요.\n\n"
               + "\n".join(f"{k}: {v}" for k, v in broken.items()), tags=["warning"], priority=2)
        state["warned"]["last"] = warn_key

    save_state(state)

    if NOTIFY_ERRORS:
        print("\n❌ 휴대폰 알림 문제:", *sorted(set(NOTIFY_ERRORS)), sep="\n- ")
        sys.exit(1)  # GitHub Actions 에 빨간 X 로 보이게


if __name__ == "__main__":
    main()
