import time
import re
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from io import BytesIO
from urllib.parse import urlencode

import pandas as pd
import requests
import streamlit as st


# =========================================================
# 0. 基本設定
# =========================================================
st.set_page_config(
    page_title="政府採購標案搜尋系統",
    page_icon="🏛️",
    layout="wide",
)

API_BASE = "https://pcc-api.openfun.app/api"
VIEWER_BASE = "https://openfunltd.github.io/pcc-viewer/tender.html"
PCC_DETAIL_BASE = "https://web.pcc.gov.tw/tps/QueryTender/query/searchTenderDetail"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}
try:
    _api_token = str(st.secrets.get("OPENFUN_API_TOKEN", "") or "").strip()
except Exception:
    _api_token = ""
if _api_token:
    HEADERS["Authorization"] = f"Bearer {_api_token}"

REQUEST_TIMEOUT = 18
REQUEST_PAUSE_SECONDS = 0.15
DETAIL_WORKERS = 4
OFFICIAL_REQUEST_PAUSE = 2.1

EMPTY_CONTACT = "詳見原公告"
EMPTY_BUDGET = "未公開 / 詳見公告"
EMPTY_DEADLINE = "未提供"
EMPTY_OPEN_TIME = "未提供"

CONTACT_KEYWORDS = (
    "聯絡人", "聯絡電話", "聯絡電話號碼", "承辦人", "承辦單位",
    "電話", "傳真", "電子郵件", "電子信箱", "信箱", "e-mail", "email",
)
BUDGET_KEYWORDS = ("預算金額", "採購預算")
DEADLINE_KEYWORDS = (
    "截止投標", "截止收件", "投標截止", "投標期限", "截標",
    "收件截止", "截止日期", "截止時間",
)
OPEN_TIME_KEYWORDS = ("開標時間", "開標日期", "開標日時")
JOB_NUMBER_KEYWORDS = ("標案案號", "採購案號", "案號")


# =========================================================
# 1. 登入驗證
# =========================================================
def check_password():
    if st.session_state.get("password_correct", False):
        return True

    st.title("🔒 系統登入")
    st.markdown("請輸入存取密碼以使用政府採購標案查詢系統。")

    with st.form("login_form"):
        password = st.text_input("密碼", type="password")
        submitted = st.form_submit_button("登入", type="primary")

        if submitted:
            # 正式部署請在 Streamlit Secrets 設定 APP_PASSWORD。
            correct_password = st.secrets.get("APP_PASSWORD", "1234")
            if password == correct_password:
                st.session_state["password_correct"] = True
                st.rerun()
            else:
                st.error("❌ 密碼錯誤，請重新輸入。")

    return False


if not check_password():
    st.stop()

# 響應式版面：手機上採單欄卡片，桌面維持寬版內容。
st.markdown(
    """
    <style>
    .block-container {padding-top: 1.2rem; padding-bottom: 2rem; max-width: 1600px;}
    [data-testid="stMetric"] {background: rgba(120,120,120,.07); padding: 12px; border-radius: 12px;}
    [data-testid="stVerticalBlockBorderWrapper"] {border-radius: 14px;}
    @media (max-width: 760px) {
      .block-container {padding-left: .8rem; padding-right: .8rem;}
      h1 {font-size: 1.55rem !important;}
      h2 {font-size: 1.25rem !important;}
      h3 {font-size: 1.08rem !important;}
      [data-testid="stHorizontalBlock"] {gap: .5rem;}
      [data-testid="stMetric"] {padding: 8px;}
      div[data-testid="stButton"] button, div[data-testid="stDownloadButton"] button {width: 100%;}
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# =========================================================
# 2. 共用工具
# =========================================================
def clean_text(value):
    """將 API 欄位轉成乾淨字串；保留數字 0。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return ""
    text = " ".join(str(value).split()).strip()
    return "" if text.lower() in {"none", "null", "nan"} else text


def get_record_type(record):
    brief = record.get("brief") or {}
    if not isinstance(brief, dict):
        brief = {}
    return clean_text(brief.get("type") or record.get("type"))


def get_record_title(record):
    brief = record.get("brief") or {}
    if not isinstance(brief, dict):
        brief = {}
    return clean_text(brief.get("title") or record.get("title"))


def get_record_date(record):
    value = clean_text(record.get("date"))
    # API 通常使用 YYYYMMDD；若為其他格式，仍保留原值供排序。
    return value


def record_matches_date(record, start_int, end_int):
    """判斷公告日期是否落在查詢區間內。API 日期通常為 YYYYMMDD。"""
    value = get_record_date(record)
    digits = "".join(ch for ch in value if ch.isdigit())

    # 只取日期前 8 碼，避免未來 API 若附帶時間時影響日期比較。
    if len(digits) < 8:
        return False

    try:
        record_date_int = int(digits[:8])
        # 驗證日期本身有效，避免像 20261340 這類資料被誤判。
        datetime.strptime(digits[:8], "%Y%m%d")
    except (TypeError, ValueError):
        return False

    return int(start_int) <= record_date_int <= int(end_int)


def date_sort_key(record):
    value = get_record_date(record)
    digits = "".join(ch for ch in value if ch.isdigit())
    return digits or value


def sort_records_newest_first(records):
    """排序不依賴 API 回傳順序；同日資料保留 API 原始相對順序。"""
    return sorted(
        records,
        key=lambda item: date_sort_key(item),
        reverse=True,
    )


def is_no_award_type(record_type):
    text = clean_text(record_type)
    return "無法決標" in text or "未能決標" in text


def is_award_type(record_type):
    text = clean_text(record_type)
    return ("決標" in text or "決標公告" in text) and not is_no_award_type(text)


def is_tender_stage_type(record_type):
    """
    公開招標流程：
    - 招標公告納入
    - 更正招標公告納入
    - 更正決標、決標公告、無法決標不當作招標公告
    """
    text = clean_text(record_type)
    if not text:
        return False
    if is_no_award_type(text) or is_award_type(text):
        return False
    return "招標" in text or "更正" in text


def is_contact_key(key):
    k = clean_text(key).lower().replace(" ", "")
    return any(word.lower().replace(" ", "") in k for word in CONTACT_KEYWORDS)


def is_budget_key(key):
    k = clean_text(key)
    # 不把決標金額、底價、採購金額當成「預算」。
    return any(word in k for word in BUDGET_KEYWORDS) and not any(
        word in k for word in ("決標", "底價", "是否", "級距")
    )


def is_deadline_key(key):
    k = clean_text(key)
    return any(word in k for word in DEADLINE_KEYWORDS) and not any(
        word in k for word in ("是否", "已截止", "是否截止")
    )


def is_open_time_key(key):
    k = clean_text(key)
    return any(word in k for word in OPEN_TIME_KEYWORDS) and "是否" not in k


def flatten_detail(obj, prefix="", output=None):
    """遞迴攤平 detail，保留完整欄位路徑。"""
    if output is None:
        output = {}

    if isinstance(obj, dict):
        for key, value in obj.items():
            new_key = f"{prefix}:{key}" if prefix else str(key)
            if isinstance(value, (dict, list)):
                flatten_detail(value, new_key, output)
            else:
                text = clean_text(value)
                if text:
                    output[new_key] = text

    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            new_key = f"{prefix}[{index}]" if prefix else f"[{index}]"
            if isinstance(value, (dict, list)):
                flatten_detail(value, new_key, output)
            else:
                text = clean_text(value)
                if text:
                    output[new_key] = text

    return output


def last_key(full_key):
    return full_key.split(":")[-1].split("[")[0].strip()


def first_matching_value(flat, predicate):
    """依 detail 原始欄位順序取第一個符合的值。"""
    for full_key, value in flat.items():
        if predicate(last_key(full_key)):
            return value
    return ""


def extract_detail_fields(detail):
    """
    從單筆公告 detail 擷取欄位。
    預算只接受明確的預算欄位，不以決標金額或底價代替。
    """
    if not isinstance(detail, dict):
        detail = {}

    flat = flatten_detail(detail)

    contacts = []
    for full_key, value in flat.items():
        key = last_key(full_key)
        if is_contact_key(key):
            # 排除「是否提供電話」等狀態欄位。
            if "是否" in key:
                continue
            item = f"{key}: {value}"
            if item not in contacts:
                contacts.append(item)

    budget = first_matching_value(flat, is_budget_key)
    deadline = first_matching_value(flat, is_deadline_key)
    open_time = first_matching_value(flat, is_open_time_key)
    job_number = first_matching_value(
        flat,
        lambda key: any(word in key for word in JOB_NUMBER_KEYWORDS),
    )

    return {
        "聯絡資訊": " | ".join(contacts) if contacts else EMPTY_CONTACT,
        "預算": budget if budget else EMPTY_BUDGET,
        "投標期限": deadline if deadline else EMPTY_DEADLINE,
        "開標時間": open_time if open_time else EMPTY_OPEN_TIME,
        "detail_job_no": job_number,
        "flat": flat,
    }


class TenderHTMLParser(HTMLParser):
    """解析政府採購網明細頁的表格欄位，不嘗試繞過驗證或反爬機制。"""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.in_row = False
        self.in_cell = False
        self.cell_text = []
        self.cells = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "tr":
            self.in_row = True
            self.cells = []
        elif tag.lower() in ("td", "th") and self.in_row:
            self.in_cell = True
            self.cell_text = []

    def handle_data(self, data):
        if self.in_cell:
            self.cell_text.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self.in_cell:
            value = " ".join(" ".join(self.cell_text).split())
            self.cells.append(value)
            self.in_cell = False
        elif tag == "tr" and self.in_row:
            if self.cells:
                self.rows.append(self.cells)
            self.in_row = False


def parse_official_detail_html(html):
    """從官方明細表格抽取聯絡、預算、截止投標與開標時間。"""
    parser = TenderHTMLParser()
    parser.feed(html or "")
    flat = {}
    for row in parser.rows:
        # 官方頁常見 label/value 成對排列；一列可能有多組欄位。
        for i in range(0, len(row) - 1, 2):
            label = clean_text(row[i]).rstrip("：:")
            value = clean_text(row[i + 1])
            if label and value:
                flat[label] = value
        # 兼容 label 與 value 被拆成相鄰單格的表格。
        for i, label_cell in enumerate(row[:-1]):
            label = clean_text(label_cell).rstrip("：:")
            if any(k in label for k in CONTACT_KEYWORDS + BUDGET_KEYWORDS + DEADLINE_KEYWORDS + OPEN_TIME_KEYWORDS):
                value = clean_text(row[i + 1])
                if value:
                    flat[label] = value

    return extract_detail_fields(flat)


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_official_detail(url):
    """官方頁只在 API 欄位不足且 API 有提供原始網址時備援；遵守低頻率存取。"""
    if not clean_text(url).startswith("https://web.pcc.gov.tw/"):
        return {}
    try:
        response = requests.get(
            url,
            headers={**HEADERS, "Accept": "text/html,application/xhtml+xml"},
            timeout=12,
        )
        response.raise_for_status()
        html = response.text
        blocked_words = ("驗證碼", "captcha", "請輸入圖形驗證碼", "系統忙碌")
        if any(word.lower() in html.lower() for word in blocked_words):
            return {"_official_status": "官方頁面要求驗證或暫時限制存取"}
        fields = parse_official_detail_html(html)
        fields["_official_status"] = "官方頁面已讀取"
        return fields
    except requests.HTTPError as exc:
        # 保留 HTTP 狀態碼，方便區分網站拒絕、限流或伺服器異常。
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        reason = clean_text(getattr(response, "reason", ""))
        if status_code:
            detail = f"HTTP {status_code}" + (f" {reason}" if reason else "")
            if status_code == 403:
                detail += "（網站拒絕自動化連線）"
            elif status_code == 429:
                detail += "（請求頻率受限）"
            elif status_code in (500, 502, 503, 504):
                detail += "（官方網站暫時異常）"
            return {"_official_status": f"官方頁面連線失敗：{detail}"}
        return {"_official_status": "官方頁面連線失敗：HTTPError（未取得狀態碼）"}
    except requests.RequestException as exc:
        return {"_official_status": f"官方頁面連線失敗：{type(exc).__name__}：{clean_text(exc)}"}


# =========================================================
# 3. API 呼叫與快取
# =========================================================
def request_json(url, params=None, timeout=REQUEST_TIMEOUT):
    try:
        response = requests.get(
            url,
            params=params,
            headers=HEADERS,
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, (dict, list)) else None
    except (requests.RequestException, ValueError):
        return None


@st.cache_data(ttl=1800, show_spinner=False)
def get_db_info():
    payload = request_json(f"{API_BASE}/getinfo", timeout=10)
    return payload if isinstance(payload, dict) else None


# /api/tender 本身會回傳單一標案的完整公告歷程與明細。
# columns[] 是搜尋/清單類端點的選擇性欄位參數，不應套用在 /api/tender。

def _history_record_key(record):
    brief = record.get("brief") or {}
    if not isinstance(brief, dict):
        brief = {}
    return (
        clean_text(record.get("date")),
        clean_text(record.get("filename")),
        clean_text(record.get("job_number")),
        clean_text(brief.get("type")),
        clean_text(brief.get("title")),
    )


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_tender_records(unit_id, job_number):
    """一次取得標案完整公告歷程；不對 /api/tender 傳送 columns[]。"""
    unit_id = clean_text(unit_id)
    job_number = clean_text(job_number)
    if not unit_id or not job_number:
        return []

    endpoint = f"{API_BASE}/tender"
    params = {
        "unit_id": unit_id,
        "job_number": job_number,
    }
    payload = request_json(endpoint, params=params)
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        records = payload.get("records", [])
        # 相容 API 若直接以 notices 回傳公告歷程的格式。
        if not isinstance(records, list):
            records = payload.get("notices", [])
        # 同案號若掛在其他機關，API 會回 matched_units 與可直接使用的 tender_api_url。
        if not records:
            for matched in payload.get("matched_units", []) or []:
                if not isinstance(matched, dict):
                    continue
                alternate_url = clean_text(matched.get("tender_api_url"))
                if alternate_url.startswith(API_BASE + "/tender"):
                    alternate_payload = request_json(alternate_url)
                    if isinstance(alternate_payload, dict):
                        candidate = alternate_payload.get("records", [])
                        if isinstance(candidate, list) and candidate:
                            records = candidate
                            break
    else:
        return []

    if not isinstance(records, list):
        return []

    # 保留完整 detail 原始結構，後續由 flatten_detail 遞迴擷取欄位。
    cleaned_records = []
    for item in records:
        if not isinstance(item, dict):
            continue
        record = dict(item)
        if not isinstance(record.get("detail"), dict):
            record["detail"] = {}
        cleaned_records.append(record)

    return cleaned_records


@st.cache_data(ttl=300, show_spinner=False)
def fetch_search_page(endpoint, params):
    """搜尋公告清單快取 5 分鐘，避免相同條件重複呼叫 API。"""
    payload = request_json(f"{API_BASE}/{endpoint}", params=params)
    if isinstance(payload, dict):
        records = payload.get("records", [])
        if isinstance(records, list):
            return records, payload
    return [], payload if isinstance(payload, dict) else {}


# =========================================================
# 4. 公告歷程判斷與欄位合併
# =========================================================
def latest_record(records):
    ordered = sort_records_newest_first(records)
    return ordered[0] if ordered else None


def get_latest_status(records, fallback_type=""):
    """
    以整個標案最新公告判斷狀態。
    最新公告為無法決標時，類型顯示「無法決標」。
    """
    latest = latest_record(records)
    if not latest:
        return clean_text(fallback_type)

    latest_type = get_record_type(latest)
    if is_no_award_type(latest_type):
        return "無法決標"

    return latest_type or clean_text(fallback_type)


def choose_tender_records(records):
    """
    只用招標流程公告提供聯絡資訊、預算、期限與開標時間。
    更正招標公告依日期新到舊優先；決標公告不覆蓋招標欄位。
    """
    return [
        record
        for record in sort_records_newest_first(records)
        if is_tender_stage_type(get_record_type(record))
    ]



def get_record_source_url(record):
    """取得 OpenFun API 提供的政府採購網原始公告網址。"""
    detail = record.get("detail")
    candidates = [record.get("source_url")]
    if isinstance(detail, dict):
        # OpenFun /api/tender 的實際回傳格式通常將官方網址放在 detail.url，
        # 不一定會提供 source_url。
        candidates.extend([
            detail.get("source_url"),
            detail.get("url"),
        ])
    for value in candidates:
        url = clean_text(value)
        if url.startswith("https://web.pcc.gov.tw/"):
            return url
    return ""


def merge_tender_fields(records):
    """
    欄位優先順序：
    1. 最新招標/更正招標公告
    2. 較早的招標/更正招標公告（只補缺漏）
    決標金額不會拿來填入預算欄位。
    """
    candidates = choose_tender_records(records)

    merged = {
        "聯絡資訊": EMPTY_CONTACT,
        "預算": EMPTY_BUDGET,
        "投標期限": EMPTY_DEADLINE,
        "開標時間": EMPTY_OPEN_TIME,
        "採購網連結": "",
    }

    for record in candidates:
        detail = record.get("detail")
        fields = extract_detail_fields(detail if isinstance(detail, dict) else {})

        for field in ("聯絡資訊", "預算", "投標期限", "開標時間"):
            empty_value = {
                "聯絡資訊": EMPTY_CONTACT,
                "預算": EMPTY_BUDGET,
                "投標期限": EMPTY_DEADLINE,
                "開標時間": EMPTY_OPEN_TIME,
            }[field]

            if merged[field] == empty_value and fields[field] != empty_value:
                merged[field] = fields[field]

        # 保存 API 提供的政府採購網原始公告網址。
        source_url = get_record_source_url(record)
        if source_url.startswith("http") and not merged["採購網連結"]:
            merged["採購網連結"] = source_url

        if all(
            merged[field] != empty
            for field, empty in (
                ("聯絡資訊", EMPTY_CONTACT),
                ("預算", EMPTY_BUDGET),
                ("投標期限", EMPTY_DEADLINE),
                ("開標時間", EMPTY_OPEN_TIME),
            )
        ):
            break

    return merged


def build_viewer_url(record, unit_id, job_number):
    """建立標案檢視頁連結，盡可能附上公告日期及檔名參數。"""
    params = {
        "unit_id": clean_text(unit_id),
        "job_number": clean_text(job_number),
    }

    record_date = get_record_date(record)
    if record_date:
        params["date"] = record_date

    filename = clean_text(record.get("filename"))
    if filename:
        params["filename"] = filename

    return f"{VIEWER_BASE}?{urlencode(params)}"


def build_enriched_row(record, history):
    brief = record.get("brief") or {}
    if not isinstance(brief, dict):
        brief = {}

    unit_id = clean_text(record.get("unit_id"))
    job_number = clean_text(record.get("job_number"))
    if not job_number:
        detail = record.get("detail") or {}
        if isinstance(detail, dict):
            job_number = extract_detail_fields(detail)["detail_job_no"]

    merged = merge_tender_fields(history)
    status = get_latest_status(history, get_record_type(record))

    record_date = get_record_date(record)
    date_display = (
        f"{record_date[:4]}-{record_date[4:6]}-{record_date[6:8]}"
        if len(record_date) == 8 and record_date.isdigit()
        else record_date
    )

    source_url = merged.get("採購網連結", "")
    if not source_url.startswith("http"):
        source_url = build_viewer_url(record, unit_id, job_number)

    return {
        "選取": False,
        "案名": clean_text(brief.get("title") or record.get("title")),
        "標案案號": job_number,
        "招標機關": clean_text(record.get("unit_name")),
        "機關代碼": unit_id,
        "原始日期": record_date,
        "原始類型": get_record_type(record),
        "類型": status,
        "聯絡資訊": merged["聯絡資訊"],
        "預算": merged["預算"],
        "公告時間": date_display,
        "投標期限": merged["投標期限"],
        "開標時間": merged["開標時間"],
        "公告連結": source_url,
        "API明細網址": clean_text(record.get("tender_api_url")),
        "抓取狀態": "尚未取得完整明細",
    }


def matches_tender_type(record_type, tender_type):
    if tender_type == "全部":
        return True
    if tender_type == "招標公告":
        return is_tender_stage_type(record_type)
    if tender_type == "無法決標":
        return is_no_award_type(record_type)
    if tender_type == "決標公告":
        return is_award_type(record_type)
    return tender_type in clean_text(record_type)


def search_tenders(
    keyword,
    job_no,
    tender_type,
    start_date,
    end_date,
    max_pages=25,
):
    raw_records = []
    hit_page_limit = False

    start_int = int(start_date.strftime("%Y%m%d"))
    end_int = int(end_date.strftime("%Y%m%d"))

    keyword = clean_text(keyword)
    job_no = clean_text(job_no).lower()

    if keyword:
        page = 1
        total_pages = 1

        while page <= int(max_pages):
            records, payload = fetch_search_page(
                "searchbytitle",
                {"query": keyword, "page": page},
            )

            if not records:
                break

            raw_records.extend(
                record for record in records
                if record_matches_date(record, start_int, end_int)
            )

            try:
                total_pages = int(payload.get("total_pages", 1))
            except (TypeError, ValueError):
                total_pages = 1

            if page >= total_pages:
                break

            if page == int(max_pages) and total_pages > int(max_pages):
                hit_page_limit = True
                break

            page += 1
            time.sleep(REQUEST_PAUSE_SECONDS)

    else:
        actual_start = start_date
        if (end_date - start_date).days > 21:
            st.warning(
                "⚠️ 未輸入標案名稱關鍵字時，單次最多查詢 21 天，"
                "已自動從結束日往前推算 21 天。"
            )
            actual_start = end_date - timedelta(days=21)

        current = actual_start
        while current <= end_date:
            records, _ = fetch_search_page(
                "listbydate",
                {"date": current.strftime("%Y%m%d")},
            )
            raw_records.extend(records)
            current += timedelta(days=1)
            time.sleep(REQUEST_PAUSE_SECONDS)

    # 先整理搜尋清單，搜尋完成後由主畫面自動批次取得每案公告歷程。
    grouped_records = {}
    grouped = {}

    for record in raw_records:
        if not isinstance(record, dict):
            continue

        unit_id = clean_text(record.get("unit_id"))
        detail = record.get("detail") or {}
        if not isinstance(detail, dict):
            detail = {}

        job_number = clean_text(record.get("job_number"))
        if not job_number:
            job_number = extract_detail_fields(detail)["detail_job_no"]

        if job_no and job_no not in job_number.lower():
            continue

        if not unit_id or not job_number:
            # 缺少機關代碼或案號時，保留可辨識的單筆公告。
            if matches_tender_type(get_record_type(record), tender_type):
                row = build_enriched_row(record, [record])
                key = (
                    unit_id,
                    job_number,
                    get_record_date(record),
                    get_record_type(record),
                )
                grouped[key] = row
            continue

        key = (unit_id, job_number)
        grouped_records.setdefault(key, []).append(record)

    # 同一標案只顯示一列；以本次搜尋日期範圍內最新公告作為代表。
    for key, notices in grouped_records.items():
        ordered_notices = sort_records_newest_first(notices)
        if not ordered_notices:
            continue

        latest_notice = ordered_notices[0]
        latest_type = get_record_type(latest_notice)

        if tender_type == "招標公告":
            if not any(
                is_tender_stage_type(get_record_type(item))
                for item in ordered_notices
            ):
                continue
        elif tender_type == "無法決標":
            if not is_no_award_type(latest_type):
                continue
        elif tender_type == "決標公告":
            if not is_award_type(latest_type):
                continue
        elif tender_type != "全部":
            if not any(
                matches_tender_type(get_record_type(item), tender_type)
                for item in ordered_notices
            ):
                continue

        representative = latest_notice
        # 此時 history 只傳入搜尋結果中的代表公告，避免觸發逐案歷程查詢。
        grouped[key] = build_enriched_row(representative, [representative])

    rows = list(grouped.values())
    rows.sort(
        key=lambda row: (
            clean_text(row.get("原始日期")),
            clean_text(row.get("標案案號")),
        ),
        reverse=True,
    )

    return pd.DataFrame(rows), len(raw_records), hit_page_limit


# =========================================================
# 6. 自動取得完整明細
# =========================================================
def enrich_rows_with_detail(df, indices):
    """平行讀取 OpenFun 單案歷程；官方頁備援採低頻率串行，避免觸發限制。"""
    updated = df.copy()
    indices = list(indices)
    if not indices:
        return updated

    jobs = {}
    for index in indices:
        row = updated.loc[index]
        jobs[index] = (
            clean_text(row.get("機關代碼")),
            clean_text(row.get("標案案號")),
        )

    progress = st.progress(0, text=f"正在取得 {len(indices)} 筆標案完整資料…")
    completed = 0
    histories = {}
    with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as pool:
        futures = {
            pool.submit(fetch_tender_records, unit_id, job_no): index
            for index, (unit_id, job_no) in jobs.items()
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                histories[index] = future.result() or []
            except Exception:
                histories[index] = []
            completed += 1
            progress.progress(completed / len(indices), text=f"API 明細讀取中（{completed}/{len(indices)}）…")

    official_urls = []
    for index in indices:
        history = histories.get(index, [])
        if history:
            merged = merge_tender_fields(history)
            latest_status = get_latest_status(history, clean_text(updated.at[index, "原始類型"]))
            updated.at[index, "抓取狀態"] = "API 已取得公告歷程"
            for field in ("聯絡資訊", "預算", "投標期限", "開標時間"):
                empty = {"聯絡資訊": EMPTY_CONTACT, "預算": EMPTY_BUDGET, "投標期限": EMPTY_DEADLINE, "開標時間": EMPTY_OPEN_TIME}[field]
                if merged.get(field) != empty:
                    updated.at[index, field] = merged[field]
            updated.at[index, "類型"] = latest_status
            url = merged.get("採購網連結", "") or next((get_record_source_url(r) for r in history if get_record_source_url(r)), "")
            if url:
                updated.at[index, "公告連結"] = url

        if not history:
            updated.at[index, "抓取狀態"] = "API 未回傳公告歷程"

        # 只在 API 欄位仍缺漏時，且確實有官方明細 URL 才備援。
        missing = any(
            updated.at[index, field] == empty
            for field, empty in (("聯絡資訊", EMPTY_CONTACT), ("預算", EMPTY_BUDGET), ("投標期限", EMPTY_DEADLINE), ("開標時間", EMPTY_OPEN_TIME))
        )
        url = clean_text(updated.at[index, "公告連結"])
        if missing and url.startswith("https://web.pcc.gov.tw/"):
            official_urls.append((index, url))
        elif missing:
            updated.at[index, "抓取狀態"] = "API 未取得完整欄位，且沒有官方明細網址可備援"

    # 官方網站有軟性限流，依公開實測採保守間隔，不用多工硬抓。
    for pos, (index, url) in enumerate(official_urls, start=1):
        fields = fetch_official_detail(url)
        for field in ("聯絡資訊", "預算", "投標期限", "開標時間"):
            value = fields.get(field)
            if value and value not in (EMPTY_CONTACT, EMPTY_BUDGET, EMPTY_DEADLINE, EMPTY_OPEN_TIME):
                updated.at[index, field] = value
        if fields.get("_official_status"):
            if fields.get("聯絡資訊") not in (None, "", EMPTY_CONTACT) or fields.get("預算") not in (None, "", EMPTY_BUDGET) or fields.get("投標期限") not in (None, "", EMPTY_DEADLINE) or fields.get("開標時間") not in (None, "", EMPTY_OPEN_TIME):
                updated.at[index, "抓取狀態"] = "官方頁面已讀取（部分欄位）"
            else:
                updated.at[index, "抓取狀態"] = fields["_official_status"]
        if pos < len(official_urls):
            time.sleep(OFFICIAL_REQUEST_PAUSE)
        progress.progress((len(indices) + pos) / (len(indices) + len(official_urls)), text=f"官方頁補充中（{pos}/{len(official_urls)}）…")

    progress.empty()
    return updated


# =========================================================
# 7. Excel 匯出
# =========================================================
def to_excel_bytes(df):
    output = BytesIO()
    export_df = df.drop(
        columns=["選取", "機關代碼", "原始日期", "原始類型", "API明細網址"],
        errors="ignore",
    )

    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export_df.to_excel(
            writer,
            index=False,
            sheet_name="標案清單",
        )

        worksheet = writer.sheets["標案清單"]
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions

        for column_cells in worksheet.columns:
            max_length = 0
            column_letter = column_cells[0].column_letter
            for cell in column_cells:
                try:
                    max_length = max(max_length, len(str(cell.value or "")))
                except Exception:
                    pass
            worksheet.column_dimensions[column_letter].width = min(
                max(max_length + 2, 12),
                55,
            )

    return output.getvalue()


# =========================================================
# 8. 主畫面
# =========================================================
st.title("🏛️ 政府採購網標案搜尋與匯出系統")
st.caption("標案完整明細由 OpenFun API /api/tender 取得，再依公告類型擷取可用欄位。")

db_info = get_db_info()
if db_info:
    latest_data = clean_text(db_info.get("最新資料時間"))
    total_count = db_info.get("公告數", "")
    try:
        total_text = f"{int(total_count):,}"
    except (TypeError, ValueError):
        total_text = clean_text(total_count)

    st.caption(
        f"📡 資料來源：pcc-api.openfun.app ｜ "
        f"資料庫最新公告日期：**{latest_data or '未提供'}** ｜ "
        f"總收錄筆數：**{total_text or '未提供'}** 筆"
    )

with st.form("search_form"):
    col1, col2, col3 = st.columns([2, 1.5, 1.5])

    with col1:
        keyword_input = st.text_input(
            "標案名稱關鍵字（部分字串）",
            placeholder="例如：資訊系統、清潔、工程...",
        )

    with col2:
        job_input = st.text_input(
            "標案案號（部分或完整）",
            placeholder="例如：NE15711P054",
        )

    with col3:
        type_input = st.selectbox(
            "公告類型",
            ["全部", "招標公告", "公開徵求", "決標公告", "無法決標"],
            index=1,
        )

    col4, col5, col6 = st.columns([1.5, 1.5, 1])

    with col4:
        start_date = st.date_input(
            "公告起始日期",
            value=date.today() - timedelta(days=14),
        )

    with col5:
        end_date = st.date_input(
            "公告結束日期",
            value=date.today(),
        )

    with col6:
        max_pages = st.number_input(
            "關鍵字最大翻頁數",
            min_value=5,
            max_value=100,
            value=25,
            step=5,
        )

    submitted = st.form_submit_button(
        "🔍 開始搜尋採購網公告",
        type="primary",
        use_container_width=True,
    )

if submitted:
    if start_date > end_date:
        st.error("❌ 起始日期不能晚於結束日期！")
    else:
        with st.spinner("正在搜尋公告並自動取得標案完整明細…"):
            result_df, raw_count, hit_limit = search_tenders(
                keyword_input,
                job_input,
                type_input,
                start_date,
                end_date,
                max_pages=int(max_pages),
            )
            if not result_df.empty:
                result_df = enrich_rows_with_detail(result_df, result_df.index.tolist())
            # 新搜尋時清除舊案件的勾選狀態，避免相同列號沿用舊選取。
            for state_key in list(st.session_state.keys()):
                if str(state_key).startswith("pick_"):
                    del st.session_state[state_key]
            st.session_state["search_df"] = result_df
            st.session_state["search_meta"] = (raw_count, hit_limit)


# =========================================================
# 9. 搜尋結果與匯出（精簡列表）
# =========================================================
if "search_df" in st.session_state:
    df = st.session_state["search_df"].copy()
    raw_count, hit_limit = st.session_state.get("search_meta", (0, False))

    st.divider()
    st.subheader(f"📋 搜尋結果：{len(df):,} 筆")

    metric1, metric2, metric3 = st.columns(3)
    metric1.metric("符合標案", f"{len(df):,} 筆")
    metric2.metric("初篩公告", f"{raw_count:,} 筆")
    ready_count = sum(
        1 for _, r in df.iterrows()
        if r.get("抓取狀態") == "官方頁面已讀取"
        or any(
            r.get(k) not in (v, "")
            for k, v in (
                ("聯絡資訊", EMPTY_CONTACT),
                ("預算", EMPTY_BUDGET),
                ("投標期限", EMPTY_DEADLINE),
                ("開標時間", EMPTY_OPEN_TIME),
            )
        )
    )
    metric3.metric("已取得部分明細", f"{ready_count:,} 筆")

    if hit_limit:
        st.warning(
            "⚠️ 關鍵字搜尋結果超過目前設定的最大翻頁數；"
            "可調高翻頁數或縮小日期區間。"
        )

    if df.empty:
        st.info("查無符合條件的標案。建議放寬日期區間或改選「全部」測試。")
    else:
        st.caption(
            "以下採單列列表顯示，每個標案只佔一列。"
            "可直接勾選案件，再匯出 Excel；欄位較多時可左右滑動檢視。"
        )

        select_all_col, clear_col, info_col = st.columns([1, 1, 3])
        if select_all_col.button("☑️ 全選", use_container_width=True):
            st.session_state["search_df"]["選取"] = True
            st.session_state.pop("results_editor", None)
            st.rerun()

        if clear_col.button("取消全選", use_container_width=True):
            st.session_state["search_df"]["選取"] = False
            st.session_state.pop("results_editor", None)
            st.rerun()

        info_col.caption("列表可直接勾選；手機版可左右滑動查看完整欄位。")

        preferred_columns = [
            "選取", "案名", "招標機關", "標案案號", "類型", "預算",
            "投標期限", "開標時間", "公告時間", "聯絡資訊", "抓取狀態", "公告連結",
        ]
        display_columns = [c for c in preferred_columns if c in df.columns]
        display_df = df[display_columns].copy()

        column_config = {
            "選取": st.column_config.CheckboxColumn(
                "選取", help="勾選要匯出的標案", default=False, width="small"
            ),
            "案名": st.column_config.TextColumn("標案名稱", width="large"),
            "招標機關": st.column_config.TextColumn("招標機關", width="medium"),
            "標案案號": st.column_config.TextColumn("標案案號", width="medium"),
            "類型": st.column_config.TextColumn("公告類型", width="small"),
            "預算": st.column_config.TextColumn("預算金額", width="medium"),
            "投標期限": st.column_config.TextColumn("投標期限", width="medium"),
            "開標時間": st.column_config.TextColumn("開標時間", width="medium"),
            "公告時間": st.column_config.TextColumn("公告日期", width="small"),
            "聯絡資訊": st.column_config.TextColumn("聯絡資訊", width="large"),
            "抓取狀態": st.column_config.TextColumn("抓取狀態", width="medium"),
            "公告連結": st.column_config.LinkColumn(
                "原始公告", display_text="開啟公告", width="small"
            ),
        }

        edited_df = st.data_editor(
            display_df,
            key="results_editor",
            column_config=column_config,
            disabled=[c for c in display_columns if c != "選取"],
            hide_index=True,
            use_container_width=True,
            height=min(680, 38 + 36 * max(len(display_df), 1)),
        )

        st.session_state["search_df"].loc[edited_df.index, "選取"] = (
            edited_df["選取"].fillna(False).astype(bool)
        )
        selected_rows = st.session_state["search_df"][
            st.session_state["search_df"]["選取"].fillna(False).astype(bool)
        ]
        st.markdown(f"目前已選取 **{len(selected_rows):,}** 筆案件。")

        if not selected_rows.empty:
            excel_data = to_excel_bytes(selected_rows)
            filename = (
                f"政府採購標案匯出_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
            )
            st.download_button(
                label=f"📥 匯出已選取的 {len(selected_rows):,} 筆案件為 Excel",
                data=excel_data,
                file_name=filename,
                mime=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
                type="primary",
                use_container_width=True,
            )

        with st.expander("🔧 明細抓取診斷"):
            st.write(
                "OpenFun API 明細：平行讀取；官方頁備援：逐筆低頻率讀取。"
            )
            if "抓取狀態" in df.columns:
                st.dataframe(
                    df[["案名", "標案案號", "抓取狀態"]],
                    use_container_width=True,
                    hide_index=True,
                )
