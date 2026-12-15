import os
import re
import json
from flask import Flask, request, jsonify
from slack_sdk import WebClient
from datetime import datetime, timezone, timedelta
import threading
import time
import gspread
from google.oauth2.service_account import Credentials

app = Flask(__name__)

SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
CHANNEL_ID = os.environ.get("CHANNEL_ID")               # 출고오더 원본 채널
CALENDAR_CHANNEL_ID = "C0B92726KKM"                     # 캘린더용 채널
ACCIDENT_CHANNEL_ID = "C0AGWG4QALV"                     # 4-사고접수
RETURN_CHANNEL_ID = os.environ.get("RETURN_CHANNEL_ID", "C0AGXSCAM1U")  # 4-반품

slack_client = WebClient(token=SLACK_TOKEN)
processed_events = set()
KST = timezone(timedelta(hours=9))

MANAGERS = {
    "U0AHCLVUW3T": "심햇님",
    "U0B4CRHTSJZ": "오태완",
}

# ----- 사고접수 스레드 댓글 상태 판정 키워드 (반드시 '띄어쓰기 없이' 작성) -----
DONE_WORDS = ("확인완료", "확인되었", "확인됐", "확인했습니다", "확인하였습니다")
CHECKING_WORDS = ("확인후답변", "확인후회신")
EXCLUDE_WORDS = ("확인되었는지", "확인됐는지", "확인되었나")

# ----- 사고접수 시트 열 번호 (A=1). 시트에서 열 위치를 옮기면 여기 숫자만 맞추면 됨 -----
ACC_COL = {
    "요청일": 1, "주문번호": 2, "송장번호": 3, "요청내용": 4,
    "상태": 5, "담당자": 6, "완료일": 7, "메시지ID": 9,
    "사고카테고리": 10,   # J열 (신규)
    "사고결과": 11,       # K열 (신규)
}
ACC_NEW_HEADERS = ("사고카테고리", "사고결과")
_acc_headers_checked = False

# 댓글에 '# 결과' 줄이 있으면 완료 처리까지 할지 여부
RESULT_MEANS_DONE = True

# 사고카테고리 분류 규칙: 제목에 키워드가 있으면 해당 카테고리 (위에서부터 먼저 걸리는 것 적용)
# 키워드는 띄어쓰기 없이, 영문은 소문자로 작성. 어디에도 안 걸리면 제목(확인요청 제거)을 그대로 기록
CATEGORY_RULES = [
    ("출고 누락",     ["누락"]),
    ("오출고",        ["오출고", "오배송", "과출고", "오부착"]),
    ("분실",          ["분실", "무적화물"]),
    ("파손",          ["파손"]),
    ("CCTV/출고이력", ["cctv", "출고이력", "출고내역", "출고상품", "출고사실"]),
    ("배송상태",      ["배송", "택배", "지연", "현위치", "흐름"]),
]

# 사고결과 표준 명칭: 띄어쓰기/하이픈이 달라도 여기 이름으로 통일 (목록에 없으면 입력 그대로)
STANDARD_RESULTS = ["배송 중 파손", "정상 출고", "휴먼에러-부분출고"]

# 이 상태인 행은 봇이 상태를 바꾸지 않음 (수동 지정 보호)
PROTECTED_STATUS = ("미대상",)

# 제목 끝의 '확인 요청 / 확인요청 / 요청 / 문의 / 부탁(드립니다)' 제거
CATEGORY_TAIL = re.compile(
    r"\s*(?:확\s*인\s*)?(?:요\s*청|부\s*탁|문\s*의)(?:\s*드\s*립\s*니\s*다)?\s*$")

# ==========================================================
# [반품] 4-반품 → Google Sheets(반품시트)
# 시트 열: A요청일 B송장번호 C요청내용 D완료여부 E완료일
#          F(내부용) 메시지ID  ← 스레드 매칭용. 숨김 권장, 삭제 금지
# ==========================================================
RETURN_SPREADSHEET_ID = os.environ.get(
    "RETURN_SPREADSHEET_ID", "18ITb0eOy4XRuFaPTQA_SQyn02L-AOs6cZH0MsycqpqE")
RETURN_SHEET_GID = int(os.environ.get("RETURN_SHEET_GID", "1313334669"))
RETURN_HEADERS = ["요청일", "송장번호", "요청내용", "완료여부", "완료일"]
_return_headers_checked = False

TITLE_KEYWORD = "확인요청"   # 제목에 이 단어가 있는 글만 수집
RETURN_ACK = "확인후"        # '확인 후 / 확인후' = 중간 접수 표시(→ 확인중)


# ==========================================================
# 구글시트 공통
# ==========================================================
def _gspread_client():
    creds_info = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    creds = Credentials.from_service_account_info(
        creds_info,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    return gspread.authorize(creds)


def get_worksheet():
    """사고접수 시트"""
    gc = _gspread_client()
    sh = gc.open_by_key(os.environ["SPREADSHEET_ID"])
    return sh.worksheet(os.environ.get("SHEET_NAME", "사고접수"))


def get_return_worksheet():
    """반품 시트 (gid로 지정 → 탭 이름 바뀌어도 안전)"""
    gc = _gspread_client()
    sh = gc.open_by_key(RETURN_SPREADSHEET_ID)
    return sh.get_worksheet_by_id(RETURN_SHEET_GID)


def ensure_return_headers(ws):
    global _return_headers_checked
    if _return_headers_checked:
        return
    try:
        first = ws.row_values(1)
        if first[:5] != RETURN_HEADERS:
            ws.update(range_name="A1:E1", values=[RETURN_HEADERS])
    except Exception as e:
        print(f"반품 헤더 확인 오류: {e}")
    _return_headers_checked = True


# ==========================================================
# 텍스트 처리 (공통 clean + 사고접수용 normalize/extract_field)
# ==========================================================
def clean(text):
    text = re.sub(r'<@[A-Z0-9]+\|[^>]+>', '', text)
    text = re.sub(r'<@[A-Z0-9]+>', '', text)
    text = re.sub(r'<!subteam\^[^>]+>', '', text)
    text = re.sub(r'<tel:[^>|]+\|([^>]+)>', r'\1', text)
    text = re.sub(r'<tel:[^>]+>', '', text)
    text = re.sub(r'<http[^>]+>', '', text)
    emoji_pattern = re.compile(
        "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U0000FE00-\U0000FE0F\U00002190-\U000021FF\U00002B00-\U00002BFF]+",
        flags=re.UNICODE
    )
    text = emoji_pattern.sub('', text)
    text = re.sub(r':[a-z_]+:', '', text)
    text = re.sub(r'\[[^\]]*\]', '', text)
    return text


def rclean(text):
    """반품용: 멘션/링크/이모지만 제거하고 대괄호[]는 보존(상품명 보호)"""
    text = re.sub(r'<@[A-Z0-9]+\|[^>]+>', '', text)
    text = re.sub(r'<@[A-Z0-9]+>', '', text)
    text = re.sub(r'<!subteam\^[^>]+>', '', text)
    text = re.sub(r'<tel:[^>|]+\|([^>]+)>', r'\1', text)
    text = re.sub(r'<tel:[^>]+>', '', text)
    text = re.sub(r'<(https?:[^>|]+)\|([^>]+)>', r'\2', text)
    text = re.sub(r'<https?:[^>]+>', '', text)
    text = re.sub(r':[a-z0-9_+\-]+:', '', text)
    return text


def normalize(text):
    """별표(굵게), 목록기호(1. •) 제거"""
    text = text.replace("*", "")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"^\s*(?:\d+[.)]|[•◦▪-])\s*", "", line)
        lines.append(line)
    return "\n".join(lines)


def extract_field(text, field_name):
    m = re.search(rf"{field_name}\s*[:：]\s*([^\n]*)", text)
    if not m:
        return ""
    value = m.group(1).strip()
    if "번호" in field_name:
        value = re.sub(r"[^A-Za-z0-9\-]", "", value)
    return value


# ==========================================================
# [사고접수] 카테고리/결과 추출
# ==========================================================
def _key(s):
    """비교용 키: 띄어쓰기, 하이픈 등 제거"""
    return re.sub(r"[\s\-_/·]", "", s or "")


def _standardize(value, standards):
    k = _key(value)
    for s in standards:
        if _key(s) == k:
            return s
    return value


def _first_hash_line(text):
    """'#'으로 시작하는 첫 줄의 # 뒤 내용"""
    for line in text.split("\n"):
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()
    return ""


def categorize_title(title):
    """제목 → 카테고리. 키워드 규칙 우선, 없으면 '확인요청' 떼고 그대로"""
    title = (title or "").strip().lstrip("#").strip()
    if not title:
        return ""
    k = _key(title).lower()
    for cat, words in CATEGORY_RULES:
        if any(w in k for w in words):
            return cat
    cat = CATEGORY_TAIL.sub("", title).strip()
    return cat or title


def extract_category(text):
    """'#배송상태 확인 요청' → '배송상태', '#출고누락 확인요청' → '출고 누락'"""
    return categorize_title(_first_hash_line(text))


def extract_result(text):
    """댓글의 '# 정상 출고' → '정상 출고' (# 줄이 없으면 빈 값)"""
    res = _first_hash_line(text)
    return _standardize(res, STANDARD_RESULTS) if res else ""


def ensure_accident_headers(ws):
    """J/K열 헤더가 비어 있으면 자동 입력 (열이 모자라면 추가)"""
    global _acc_headers_checked
    if _acc_headers_checked:
        return
    try:
        need = max(ACC_COL.values())
        if ws.col_count < need:
            ws.add_cols(need - ws.col_count)
        header = ws.row_values(1)
        for name in ACC_NEW_HEADERS:
            col = ACC_COL[name]
            if len(header) < col or not str(header[col - 1]).strip():
                ws.update_cell(1, col, name)
    except Exception as e:
        print(f"[사고] 헤더 확인 오류: {e}")
    _acc_headers_checked = True


# ==========================================================
# [사고접수] 새 접수 → 행 추가 / 댓글 → 상태 업데이트
# ==========================================================
def handle_accident_message(event):
    raw = event.get("text", "")
    text = normalize(clean(raw))
    ts = event.get("ts")

    flat = re.sub(r"\s+", " ", text).strip()
    if not flat and not event.get("files"):
        return

    order_no = extract_field(text, "주문번호") or ""
    invoice_no = extract_field(text, "송장번호") or ""
    req_content = extract_field(text, "요청내용") or ""
    category = extract_category(text)

    # D열(타이틀/요청내용): 기존과 동일하게 '[제목] 요청내용' 형태 유지
    if req_content:
        title_m = re.search(r"#\s*([^\n]+)", text)
        if title_m:
            req_content = f"[{title_m.group(1).strip()}] {req_content}"
    else:
        req_content = flat

    if event.get("files"):
        req_content = (req_content + " [첨부있음]").strip() if req_content else "(파일/이미지 첨부)"

    req_date = datetime.fromtimestamp(float(ts), KST).strftime("%Y-%m-%d")

    values = {
        "요청일": req_date,
        "주문번호": order_no,
        "송장번호": invoice_no,
        "요청내용": str(req_content)[:500],
        "상태": "미진행",
        "담당자": "심햇님,오태완",
        "메시지ID": "'" + str(ts),
        "사고카테고리": category,
    }
    row = [""] * max(ACC_COL.values())
    for k, v in values.items():
        row[ACC_COL[k] - 1] = str(v)

    try:
        ws = get_worksheet()
        ensure_accident_headers(ws)
        ws.append_row(row, value_input_option="USER_ENTERED", table_range="A1")
        print(f"[사고] 행 추가: [{category}] [{order_no}] [{invoice_no}] {req_content[:30]}")
    except Exception as e:
        print(f"[사고] 행 추가 오류: {e}")


def handle_accident_reply(event):
    thread_ts = event.get("thread_ts")
    text = clean(event.get("text", ""))
    user = event.get("user", "")
    reply_ts = event.get("ts")

    try:
        ws = get_worksheet()
        ensure_accident_headers(ws)
        id_column = ws.col_values(ACC_COL["메시지ID"])

        target = str(thread_ts).split(".")[0]
        row = None
        for i, val in enumerate(id_column):
            v = str(val).replace("'", "").strip()
            if v.split(".")[0] == target:
                row = i + 1
                break

        if not row:
            print(f"[사고] 원글 못 찾음: {thread_ts}")
            return

        if user in MANAGERS:
            ws.update_cell(row, ACC_COL["담당자"], MANAGERS[user])

        # 사고결과: 댓글의 '# ○○○' 줄
        result = extract_result(normalize(text))
        if result:
            ws.update_cell(row, ACC_COL["사고결과"], result)
            print(f"[사고] {row}행 사고결과: {result}")

        norm = text.replace(" ", "")
        is_done = any(w in norm for w in DONE_WORDS) and not any(w in norm for w in EXCLUDE_WORDS)
        is_done = is_done or (bool(result) and RESULT_MEANS_DONE)
        is_checking = any(w in norm for w in CHECKING_WORDS)

        if (is_done or is_checking) and \
                ws.cell(row, ACC_COL["상태"]).value in PROTECTED_STATUS:
            print(f"[사고] {row}행 보호 상태 → 상태 변경 안 함")
            return

        if is_done:
            done_date = datetime.fromtimestamp(float(reply_ts), KST).strftime("%Y-%m-%d")
            ws.update_cell(row, ACC_COL["상태"], "완료")
            ws.update_cell(row, ACC_COL["완료일"], done_date)
            print(f"[사고] {row}행 완료 처리")
        elif is_checking:
            current = ws.cell(row, ACC_COL["상태"]).value
            if current != "완료":
                ws.update_cell(row, ACC_COL["상태"], "확인중")
                print(f"[사고] {row}행 확인중 처리")
    except Exception as e:
        print(f"[사고] 업데이트 오류: {e}")


# ==========================================================
# [반품] 새 접수 → 행 추가 / 댓글 → 상태 업데이트
# ==========================================================
def get_title(text):
    for line in text.split("\n"):
        s = line.strip().lstrip("#").strip()
        if s:
            return s
    return ""


def extract_invoice(text):
    m = re.search(r"송장번호\s*[:：]\s*([^\n]*)", text)
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1)).strip()


def extract_content(text):
    m = re.search(r"요청내용\s*[:：]\s*(.*?)(?=\n\s*\d+\s*[.)]|\Z)", text, re.DOTALL)
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1)).strip()[:1000]


def is_return_ack(reply_text):
    return RETURN_ACK in rclean(reply_text).replace(" ", "")


def handle_return_post(event):
    raw = event.get("text", "")
    text = normalize(rclean(raw))
    ts = event.get("ts")

    # 제목에 '확인요청' 없는 글은 수집 안 함
    title = get_title(text).replace(" ", "")
    if TITLE_KEYWORD not in title:
        print(f"[반품] 수집 제외(제목에 '{TITLE_KEYWORD}' 없음): {get_title(text)[:40]}")
        return

    invoice = extract_invoice(text)
    content = extract_content(text)
    if not content:
        content = re.sub(r"\s+", " ", text).strip()[:1000]

    req_date = datetime.fromtimestamp(float(ts), KST).strftime("%Y-%m-%d")

    # A요청일 B송장번호 C요청내용 D완료여부 E완료일 F메시지ID(내부용)
    row = [req_date, invoice, content, "미진행", "", "'" + str(ts)]
    try:
        ws = get_return_worksheet()
        ensure_return_headers(ws)
        ws.append_row(row, value_input_option="USER_ENTERED", table_range="A1")
        print(f"[반품] 행 추가: [{invoice}] {content[:30]}")
    except Exception as e:
        print(f"[반품] 행 추가 오류: {e}")


def compute_return_status(replies):
    """replies: 부모글 제외, 시간순 정렬 → (완료여부, 완료일ts|None)"""
    if not replies:
        return ("미진행", None)
    for idx, r in enumerate(replies):
        if not is_return_ack(r.get("text", "")):
            return ("완료", r.get("ts"))            # 확인후 없이 바로 답변
        if idx + 1 < len(replies):
            return ("완료", replies[idx + 1].get("ts"))  # 확인후 뒤에 댓글 또 있음
    return ("확인중", None)                          # 확인후 하나뿐


def handle_return_reply(event):
    thread_ts = event.get("thread_ts")
    try:
        ws = get_return_worksheet()
        id_col = ws.col_values(6)  # F열(메시지ID)

        target = str(thread_ts)
        row = None
        for i, val in enumerate(id_col):
            if str(val).replace("'", "").strip() == target:
                row = i + 1
                break
        if not row:
            print(f"[반품] 원글 못 찾음(수집 대상 아님): {thread_ts}")
            return

        resp = slack_client.conversations_replies(
            channel=RETURN_CHANNEL_ID, ts=thread_ts, limit=200)
        msgs = resp.get("messages", [])
        replies = [m for m in msgs if m.get("ts") != thread_ts and not m.get("bot_id")]
        replies.sort(key=lambda m: float(m.get("ts", "0")))

        status, done_ts = compute_return_status(replies)

        if status == "완료":
            done_date = datetime.fromtimestamp(float(done_ts), KST).strftime("%Y-%m-%d")
            ws.update_cell(row, 4, "완료")
            ws.update_cell(row, 5, done_date)
            print(f"[반품] {row}행 완료 처리 ({done_date})")
        elif status == "확인중":
            ws.update_cell(row, 4, "확인중")
            ws.update_cell(row, 5, "")
            print(f"[반품] {row}행 확인중 처리")
    except Exception as e:
        print(f"[반품] 업데이트 오류: {e}")


# ==========================================================
# [기존] 출고오더 캘린더 봇
# ==========================================================
def extract_date(text):
    target_line = None
    for line in text.split('\n'):
        if '출고일' in line or '도착일' in line or '출고 요청일' in line or '출고요청일' in line:
            target_line = line
            break
    search_text = target_line if target_line else text

    patterns = [
        (r'26년\s*(\d{1,2})월\s*(\d{1,2})일', 'ymd_kr'),
        (r'(\d{4})[.\-](\d{1,2})[.\-](\d{1,2})', 'ymd'),
        (r'26\.(\d{1,2})\.(\d{1,2})', 'short'),
        (r'(\d{1,2})\s*월\s*/?\s*(\d{1,2})\s*[일(]', 'md'),
        (r'(\d{1,2})\s*월\s*/?\s*(\d{1,2})', 'md'),
        (r'(\d{1,2})\s*/\s*(\d{1,2})\s*일?', 'slash'),
    ]
    for pattern, ptype in patterns:
        match = re.search(pattern, search_text)
        if match:
            g = match.groups()
            if ptype == 'ymd_kr':
                return f"2026-{g[0].zfill(2)}-{g[1].zfill(2)}"
            elif ptype == 'ymd':
                return f"{g[0]}-{g[1].zfill(2)}-{g[2].zfill(2)}"
            elif ptype == 'short':
                return f"2026-{g[0].zfill(2)}-{g[1].zfill(2)}"
            elif ptype == 'md':
                return f"2026-{g[0].zfill(2)}-{g[1].zfill(2)}"
            elif ptype == 'slash':
                return f"2026-{g[0].zfill(2)}-{g[1].zfill(2)}"
    return None


def extract_brand(text):
    brand = '-'
    for line in text.split('\n'):
        line_s = line.strip().lstrip('*').strip()
        if line_s.startswith('#'):
            content = line_s.lstrip('#').strip()
            content = re.sub(r'\s*(퀵\s*)?출고\s*요청.*$', '', content)
            content = re.sub(r'\s*(퀵\s*)?출고.*$', '', content)
            content = re.sub(r'\s*\d+월\s*\d+차.*$', '', content)
            content = re.sub(r'\s*\d+차.*$', '', content)
            content = re.sub(r'\s*퀵$', '', content)
            content = re.sub(r'\*', '', content)
            brand = content.strip()
            if brand:
                return brand

    m = re.search(r'([가-힣A-Za-z0-9]+(?:\s[가-힣A-Za-z0-9]+){0,3})\s*(?:퀵\s*)?출고\s*요청', text)
    if m:
        cand = m.group(1).strip()
        cand = re.sub(r'^(안녕하세요|안녕하십니까)\s*,?\s*', '', cand)
        cand = cand.split(',')[-1].strip()
        if cand:
            return cand

    return brand


def extract_driver_from_reply(text):
    lines = [l.strip() for l in text.split('\n')]
    for i, line in enumerate(lines):
        if '차량정보' in line:
            info = []
            for nxt in lines[i+1:]:
                if nxt:
                    info.append(nxt)
                if len(info) >= 3:
                    break
            if info:
                return ' / '.join(info)
    return None


def parse_message(text):
    result = {}
    clean_text = clean(text)

    order_pattern = r'26\d{4}_[A-Za-z가-힣]+_[A-Za-z가-힣0-9()]+(?:\([^)]+\))?'
    orders = re.findall(order_pattern, clean_text)
    result['order_number'] = ' / '.join(orders) if orders else '-'

    result['date'] = extract_date(clean_text)
    result['brand'] = extract_brand(clean_text)
    result['driver'] = '-'

    time_match = re.search(r'(?:오전|오후)\s*(\d{1,2}시(?:\s*\d{1,2}분)?)', clean_text)
    if time_match:
        result['arrival_time'] = time_match.group(0)
    elif '추후' in clean_text:
        result['arrival_time'] = '추후 업데이트'
    else:
        result['arrival_time'] = '-'

    return result


def get_weekday(date_str):
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        return ["(월)", "(화)", "(수)", "(목)", "(금)", "(토)", "(일)"][dt.weekday()]
    except:
        return ""


def collect_and_sort():
    print("정렬 시작!")
    try:
        result = slack_client.conversations_history(channel=CHANNEL_ID, limit=200)
        messages = result.get("messages", [])

        parsed_list = []
        for msg in messages:
            text = msg.get("text", "")
            if "출고" not in text:
                continue
            parsed = parse_message(text)
            if not parsed.get("date"):
                continue

            if msg.get("reply_count", 0) > 0:
                try:
                    replies = slack_client.conversations_replies(
                        channel=CHANNEL_ID, ts=msg["ts"], limit=50
                    )
                    for reply in replies.get("messages", []):
                        if reply.get("ts") == msg["ts"]:
                            continue
                        r_text = clean(reply.get("text", ""))
                        driver = extract_driver_from_reply(r_text)
                        if driver:
                            parsed['driver'] = driver
                            break
                except Exception as e:
                    print(f"스레드 읽기 오류: {e}")

            parsed_list.append(parsed)

        if not parsed_list:
            print("파싱된 메시지 없음")
            return

        def sort_key(p):
            date = p.get('date', '9999-99-99')
            time_str = p.get('arrival_time', '')
            hour = 99
            m = re.search(r'(\d{1,2})시', time_str)
            if m:
                hour = int(m.group(1))
                if '오후' in time_str and hour != 12:
                    hour += 12
            return (date, hour)

        parsed_list.sort(key=sort_key)

        cal_result = slack_client.conversations_history(channel=CALENDAR_CHANNEL_ID, limit=200)
        for msg in cal_result.get("messages", []):
            try:
                slack_client.chat_delete(channel=CALENDAR_CHANNEL_ID, ts=msg["ts"])
            except Exception as e:
                print(f"메시지 삭제 오류: {e}")

        from itertools import groupby
        for date, group in groupby(parsed_list, key=lambda x: x['date']):
            weekday = get_weekday(date)
            items = list(group)
            lines = [f"*📦 {date} {weekday}*", "```"]
            lines.append(f"{'브랜드/건명':<20} {'도착시간':<10} {'오더번호':<26} {'기사정보'}")
            lines.append("-" * 95)
            for item in items:
                lines.append(f"{item['brand']:<20} {item['arrival_time']:<10} {item['order_number']:<26} {item.get('driver','-')}")
            lines.append("```")
            slack_client.chat_postMessage(channel=CALENDAR_CHANNEL_ID, text="\n".join(lines))

        print(f"정렬 완료! 총 {len(parsed_list)}건")
    except Exception as e:
        print(f"정렬 오류: {e}")


def scheduler():
    while True:
        now = datetime.now()
        if now.hour == 8 and now.minute == 0:
            collect_and_sort()
            time.sleep(60)
        time.sleep(30)


scheduler_thread = threading.Thread(target=scheduler, daemon=True)
scheduler_thread.start()

# ==========================================================
# Slack Events (전 채널 공용)
# ==========================================================
ALLOWED_SUBTYPES = (None, "thread_broadcast", "file_share")


@app.route("/slack/events", methods=["POST"])
def slack_events():
    data = request.json
    if "challenge" in data:
        return jsonify({"challenge": data["challenge"]})

    event = data.get("event", {})
    event_id = data.get("event_id", "")
    if event_id in processed_events:
        return "OK"
    processed_events.add(event_id)

    if event.get("type") == "message" and event.get("subtype") in ALLOWED_SUBTYPES and not event.get("bot_id"):
        channel = event.get("channel")
        text = event.get("text", "")
        print(f"메시지 수신: channel={channel}, text={text[:80]}")

        # [출고오더] → 캘린더 채널
        if channel == CHANNEL_ID and "출고" in text:
            parsed = parse_message(text)
            print(f"파싱 결과: {parsed}")
            if parsed.get('date'):
                weekday = get_weekday(parsed['date'])
                message = f"*📦 {parsed['date']} {weekday}*\n*브랜드/건명:* {parsed['brand']}\n*도착시간:* {parsed['arrival_time']}\n*오더번호:* {parsed['order_number']}\n*기사정보:* {parsed.get('driver','-')}"
                try:
                    slack_client.chat_postMessage(channel=CALENDAR_CHANNEL_ID, text=message)
                    print("즉시 포스팅 성공")
                except Exception as e:
                    print(f"즉시 포스팅 오류: {e}")

        # [사고접수]
        if channel == ACCIDENT_CHANNEL_ID:
            if event.get("thread_ts") and event.get("thread_ts") != event.get("ts"):
                handle_accident_reply(event)
            else:
                handle_accident_message(event)

        # [반품]
        if channel == RETURN_CHANNEL_ID:
            if event.get("thread_ts") and event.get("thread_ts") != event.get("ts"):
                handle_return_reply(event)
            else:
                handle_return_post(event)

    return "OK"


@app.route("/trigger-sort", methods=["GET"])
def trigger_sort():
    t = threading.Thread(target=collect_and_sort, daemon=True)
    t.start()
    return "정렬 시작! 1~2분 후 캘린더 채널을 확인해주세요."


def backfill_accident_categories():
    """기존 행 중 사고카테고리(J열)가 빈 행만 D열 '[제목]'에서 채움 (한 번에 일괄 업데이트)"""
    try:
        ws = get_worksheet()
        ensure_accident_headers(ws)
        d_col = ws.col_values(ACC_COL["요청내용"])
        j_col = ws.col_values(ACC_COL["사고카테고리"])
        n = len(d_col)
        j_col += [""] * (n - len(j_col))

        out, filled = [], 0
        for i in range(1, n):  # 1행(헤더) 제외
            cur = j_col[i]
            if not str(cur).strip():
                d = str(d_col[i] or "").strip()
                m = re.match(r"\[([^\]]+)\]", d)
                if m:
                    title = m.group(1)
                elif d.startswith("#"):
                    # '#출고누락 확인요청 주문번호: ...'처럼 본문과 붙은 경우 '요청/공유'까지만 제목으로
                    t = re.match(r"#+\s*(.{1,30}?(?:요\s*청|공\s*유))", d)
                    title = t.group(1) if t else d.lstrip("#")[:20]
                else:
                    title = ""
                cur = categorize_title(title)
                if cur:
                    filled += 1
            out.append([cur])

        if out:
            col = gspread.utils.rowcol_to_a1(1, ACC_COL["사고카테고리"])[:-1]
            ws.update(range_name=f"{col}2:{col}{n}", values=out)
        print(f"[사고] 카테고리 백필 완료: {filled}건")
    except Exception as e:
        print(f"[사고] 카테고리 백필 오류: {e}")


@app.route("/backfill-accident", methods=["GET"])
def backfill_accident():
    threading.Thread(target=backfill_accident_categories, daemon=True).start()
    return "사고카테고리 백필 시작! 잠시 후 시트 J열을 확인해주세요."


@app.route("/ping", methods=["GET"])
def ping():
    return "alive"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))
