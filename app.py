import time
import re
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
DETAIL_WORKERS = 3
API_RETRY_COUNT = 2
API_RETRY_BACKOFF = 1.2

EMPTY_CONTACT = "詳見原公告"
EMPTY_BUDGET = "未公開 / 詳見公告"
EMPTY_DEADLINE = "未提供"
EMPTY_OPEN_TIME = "未提供"

CONTACT_PERSON_KEYWORDS = ("聯絡人", "承辦人", "承辦窗口", "聯絡窗口")
PHONE_KEYWORDS = ("聯絡電話", "聯絡電話號碼", "電話", "分機", "手機")
FAX_KEYWORDS = ("傳真", "FAX")
EMAIL_KEYWORDS = ("電子郵件", "電子信箱", "信箱", "E-MAIL", "EMAIL")
CONTACT_KEYWORDS = CONTACT_PERSON_KEYWORDS + PHONE_KEYWORDS + FAX_KEYWORDS + EMAIL_KEYWORDS
BUDGET_KEYWORDS = ("預算金額", "採購預算", "預算")
DEADLINE_KEYWORDS = (
    "截止投標", "截止收件", "投標截止", "投標期限", "截標",
    "收件截止", "截止日期", "截止時間", "投標截止日期", "投標截止時間",
)
OPEN_TIME_KEYWORDS = ("開標時間", "開標日期", "開標日時", "開標日期時間")
JOB_NUMBER_KEYWORDS = ("標案案號", "採購案號", "案號")

# 搜尋 API 的 columns[] 在未帶 Token 時最多 3 個；帶 Token 時最多 30 個。
# 完整欄位仍以 /api/tender 回傳的公告歷程 detail 為準。
SEARCH_COLUMNS = [
    "機關資料:聯絡人",
    "機關資料:聯絡電話",
    "已公告資料:預算金額",
]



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
            try:
                correct_password = st.secrets.get("APP_PASSWORD", "1234")
            except Exception:
                correct_password = "1234"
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
    return any(word in text for word in ("招標", "更正", "徵求"))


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
    """遞迴攤平 API detail，保留欄位完整路徑與原始欄位名稱。"""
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
    for full_key, value in flat.items():
        if predicate(last_key(full_key)):
            return value
    return ""


def _key_has(key, words):
    normalized = clean_text(key).lower().replace(" ", "")
    return any(word.lower().replace(" ", "") in normalized for word in words)


def _not_status_key(key):
    return not any(word in clean_text(key) for word in ("是否", "有無", "狀態", "備註"))


def extract_detail_fields(detail):
    """從 API 公告 detail 擷取常用欄位；不從決標金額推算預算。"""
    if not isinstance(detail, dict):
        detail = {}
    flat = flatten_detail(detail)

    def pick(words):
        for full_key, value in flat.items():
            key = last_key(full_key)
            if _key_has(key, words) and _not_status_key(key):
                return value
        return ""

    person = pick(CONTACT_PERSON_KEYWORDS)
    phone = pick(PHONE_KEYWORDS)
    fax = pick(FAX_KEYWORDS)
    email = pick(EMAIL_KEYWORDS)
    contacts = []
    for label, value in (("聯絡人", person), ("電話", phone), ("傳真", fax), ("電子郵件", email)):
        if value and f"{label}: {value}" not in contacts:
            contacts.append(f"{label}: {value}")

    budget = pick(BUDGET_KEYWORDS)
    deadline = pick(DEADLINE_KEYWORDS)
    open_time = pick(OPEN_TIME_KEYWORDS)
    job_number = pick(JOB_NUMBER_KEYWORDS)

    return {
        "聯絡人": person or "未提供",
        "聯絡電話": phone or "未提供",
        "聯絡資訊": " | ".join(contacts) if contacts else EMPTY_CONTACT,
        "預算": budget or EMPTY_BUDGET,
        "投標期限": deadline or EMPTY_DEADLINE,
        "開標時間": open_time or EMPTY_OPEN_TIME,
        "detail_job_no": job_number,
        "flat": flat,
    }


def record_detail_json(record):
    """保留公告完整 JSON，避免不同公告類型的欄位被整理時遺失。"""
    import json
    try:
        return json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return "{}"


# =========================================================
# 3. API 呼叫與快取
# =========================================================
def request_json_response(url, params=None, timeout=REQUEST_TIMEOUT):
    """JSON API 請求：保留 HTTP 狀態與錯誤訊息，支援有限次退避重試。"""
    last_error = "API 連線失敗"
    for attempt in range(API_RETRY_COUNT + 1):
        try:
            response = requests.get(
                url,
                params=params,
                headers=HEADERS,
                timeout=timeout,
            )
            try:
                payload = response.json()
            except ValueError:
                payload = None

            if response.ok:
                if isinstance(payload, (dict, list)):
                    return payload, ""
                return None, "API 回應不是有效 JSON"

            message = ""
            if isinstance(payload, dict):
                message = clean_text(payload.get("message") or payload.get("error"))
            last_error = f"HTTP {response.status_code} {response.reason}" + (f"：{message}" if message else "")
            if response.status_code not in (429, 500, 502, 503, 504) or attempt >= API_RETRY_COUNT:
                return payload, last_error
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}：{clean_text(exc)}"
            if attempt >= API_RETRY_COUNT:
                return None, last_error
        time.sleep(API_RETRY_BACKOFF * (attempt + 1))
    return None, last_error


def request_json(url, params=None, timeout=REQUEST_TIMEOUT):
    payload, _ = request_json_response(url, params=params, timeout=timeout)
    return payload


@st.cache_data(ttl=1800, show_spinner=False)
def get_db_info():
    payload = request_json(f"{API_BASE}/getinfo", timeout=10)
    return payload if isinstance(payload, dict) else None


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


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_tender_records(unit_id, job_number):
    """只呼叫 OpenFun JSON /api/tender，取得單一標案完整公告歷程。"""
    unit_id = clean_text(unit_id)
    job_number = clean_text(job_number)
    if not unit_id or not job_number:
        return {"records": [], "error": "缺少機關代碼或標案案號"}

    endpoint = f"{API_BASE}/tender"
    params = {"unit_id": unit_id, "job_number": job_number}
    payload, error = request_json_response(endpoint, params=params)

    def unpack_records(obj):
        if isinstance(obj, list):
            return obj
        if isinstance(obj, dict):
            values = obj.get("records")
            if not isinstance(values, list):
                values = obj.get("notices")
            return values if isinstance(values, list) else []
        return []

    records = unpack_records(payload)
    # 案號可能因機關改制/歷史代碼掛在其他機關；依 API 回傳 matched_units 重查。
    if not records and isinstance(payload, dict):
        for matched in payload.get("matched_units", []) or []:
            if not isinstance(matched, dict):
                continue
            alternate_url = clean_text(matched.get("tender_api_url"))
            if alternate_url.startswith(API_BASE + "/tender"):
                alternate_payload, alternate_error = request_json_response(alternate_url)
                candidate = unpack_records(alternate_payload)
                if candidate:
                    records = candidate
                    error = ""
                    break
                if alternate_error:
                    error = alternate_error

    cleaned_records = []
    for item in records:
        if isinstance(item, dict):
            cleaned_records.append(dict(item))

    if not cleaned_records and isinstance(payload, dict):
        api_message = clean_text(payload.get("message") or payload.get("error"))
        if api_message:
            error = api_message
    return {"records": cleaned_records, "error": error}


@st.cache_data(ttl=300, show_spinner=False)
def fetch_search_page(endpoint, params):
    """搜尋公告清單；使用 API columns[] 取得摘要欄位，絕不抓取 HTML。"""
    # requests 以 tuple list 傳送重複的 columns[] query parameter。
    query_params = list(params.items()) if isinstance(params, dict) else list(params)
    query_params.extend(("columns[]", column) for column in SEARCH_COLUMNS)
    payload, error = request_json_response(f"{API_BASE}/{endpoint}", params=query_params)
    if isinstance(payload, dict):
        records = payload.get("records", [])
        if isinstance(records, list):
            return records, payload, error
    return [], payload if isinstance(payload, dict) else {}, error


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
    """只讀取 JSON API 的 source_url；不呼叫政府採購網頁面。"""
    detail = record.get("detail")
    candidates = [record.get("source_url")]
    if isinstance(detail, dict):
        candidates.append(detail.get("source_url"))
    for value in candidates:
        url = clean_text(value)
        if url.startswith("https://web.pcc.gov.tw/"):
            return url
    return ""


def merge_tender_fields(records):
    """以最新招標/更正招標公告優先，較早公告只補缺；保留原始 JSON。"""
    candidates = choose_tender_records(records)
    merged = {
        "聯絡人": "未提供",
        "聯絡電話": "未提供",
        "聯絡資訊": EMPTY_CONTACT,
        "預算": EMPTY_BUDGET,
        "投標期限": EMPTY_DEADLINE,
        "開標時間": EMPTY_OPEN_TIME,
        "採購網連結": "",
    }
    empty_values = {
        "聯絡人": "未提供", "聯絡電話": "未提供", "聯絡資訊": EMPTY_CONTACT,
        "預算": EMPTY_BUDGET, "投標期限": EMPTY_DEADLINE, "開標時間": EMPTY_OPEN_TIME,
    }
    for record in candidates:
        detail = record.get("detail")
        fields = extract_detail_fields(detail if isinstance(detail, dict) else {})
        for field, empty in empty_values.items():
            if merged[field] == empty and fields.get(field, empty) != empty:
                merged[field] = fields[field]
        # listbyunit 回傳的 budget_amount 是 API 已整理的預算欄位，可作明確預算值補缺。
        if merged["預算"] == EMPTY_BUDGET:
            amount = record.get("budget_amount")
            if amount not in (None, "", 0, "0"):
                try:
                    merged["預算"] = f"NT$ {int(amount):,}"
                except (TypeError, ValueError):
                    merged["預算"] = clean_text(amount)
        source_url = get_record_source_url(record)
        if source_url and not merged["採購網連結"]:
            merged["採購網連結"] = source_url
        if all(merged[field] != empty for field, empty in empty_values.items()):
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
        if len(record_date) == 8 and record_date.isdigit() else record_date
    )
    source_url = merged.get("採購網連結", "") or get_record_source_url(record)
    if not source_url.startswith("http"):
        source_url = build_viewer_url(record, unit_id, job_number)

    return {
        "選取": False,
        "案名": clean_text(brief.get("title") or record.get("title")),
        "標案案號": job_number,
        "招標機關": clean_text(record.get("unit_name")),
        "機關代碼": unit_id,
        "單位名稱": clean_text(record.get("dept_name") or ""),
        "原始日期": record_date,
        "原始類型": get_record_type(record),
        "類型": status,
        "聯絡人": merged["聯絡人"],
        "聯絡電話": merged["聯絡電話"],
        "聯絡資訊": merged["聯絡資訊"],
        "預算": merged["預算"],
        "公告時間": date_display,
        "投標期限": merged["投標期限"],
        "開標時間": merged["開標時間"],
        "公告連結": source_url,
        "API明細網址": clean_text(record.get("tender_api_url")),
        "完整JSON明細": record_detail_json(record),
        "抓取狀態": "等待 JSON 明細擷取",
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
    api_errors = []

    start_int = int(start_date.strftime("%Y%m%d"))
    end_int = int(end_date.strftime("%Y%m%d"))

    keyword = clean_text(keyword)
    job_no = clean_text(job_no).lower()

    if keyword:
        page = 1
        total_pages = 1

        while page <= int(max_pages):
            records, payload, api_error = fetch_search_page(
                "searchbytitle",
                {"query": keyword, "page": page},
            )
            if api_error:
                api_errors.append(f"searchbytitle 第 {page} 頁：{api_error}")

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
            records, _, api_error = fetch_search_page(
                "listbydate",
                {"date": current.strftime("%Y%m%d")},
            )
            if api_error:
                api_errors.append(f"listbydate {current.strftime('%Y%m%d')}：{api_error}")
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

    return pd.DataFrame(rows), len(raw_records), hit_page_limit, api_errors


# =========================================================
# 6. 自動取得完整明細
# =========================================================
def enrich_rows_with_detail(df, indices):
    """只透過 OpenFun JSON API 取得歷史明細；完全不連線官方 HTML 頁面。"""
    updated = df.copy()
    indices = list(indices)
    if not indices:
        return updated

    jobs = {}
    for index in indices:
        row = updated.loc[index]
        jobs[index] = (clean_text(row.get("機關代碼")), clean_text(row.get("標案案號")))

    progress = st.progress(0, text=f"正在透過 JSON API 取得 {len(indices)} 筆標案完整資料…")
    histories = {}
    errors = {}
    completed = 0
    with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as pool:
        futures = {
            pool.submit(fetch_tender_records, unit_id, job_no): index
            for index, (unit_id, job_no) in jobs.items()
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                result = future.result() or {}
                histories[index] = result.get("records", [])
                errors[index] = clean_text(result.get("error"))
            except Exception as exc:
                histories[index] = []
                errors[index] = f"{type(exc).__name__}: {clean_text(exc)}"
            completed += 1
            progress.progress(completed / len(indices), text=f"JSON API 明細讀取中（{completed}/{len(indices)}）…")

    for index in indices:
        history = histories.get(index, [])
        if history:
            merged = merge_tender_fields(history)
            latest_status = get_latest_status(history, clean_text(updated.at[index, "原始類型"]))
            updated.at[index, "類型"] = latest_status
            for field in ("聯絡人", "聯絡電話", "聯絡資訊", "預算", "投標期限", "開標時間"):
                empty = {
                    "聯絡人": "未提供", "聯絡電話": "未提供", "聯絡資訊": EMPTY_CONTACT,
                    "預算": EMPTY_BUDGET, "投標期限": EMPTY_DEADLINE, "開標時間": EMPTY_OPEN_TIME,
                }[field]
                if merged.get(field) != empty:
                    updated.at[index, field] = merged[field]
            url = merged.get("採購網連結", "")
            if url:
                updated.at[index, "公告連結"] = url

            # 將整個歷程以 JSON 原樣保存；不因欄位整理而丟失公告類型的特殊欄位。
            import json
            updated.at[index, "完整JSON明細"] = json.dumps(history, ensure_ascii=False, separators=(",", ":"), default=str)
            updated.at[index, "抓取狀態"] = "JSON API 已取得完整公告歷程"
        else:
            error = errors.get(index, "")
            updated.at[index, "抓取狀態"] = "JSON API 未回傳公告歷程" + (f"：{error}" if error else "")

    progress.empty()
    return updated


# =========================================================
# 7. Excel 匯出
# =========================================================
def to_excel_bytes(df):
    """匯出一般清單及完整 API JSON 歷程兩個工作表。"""
    import json
    output = BytesIO()
    export_df = df.drop(
        columns=["選取", "機關代碼", "原始日期", "原始類型", "API明細網址", "完整JSON明細"],
        errors="ignore",
    )
    detail_rows = []
    for _, row in df.iterrows():
        raw = clean_text(row.get("完整JSON明細"))
        try:
            history = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            history = []
        if isinstance(history, dict):
            history = [history]
        for notice in history if isinstance(history, list) else []:
            if not isinstance(notice, dict):
                continue
            brief = notice.get("brief") if isinstance(notice.get("brief"), dict) else {}
            raw_notice_json = json.dumps(notice, ensure_ascii=False, indent=2, default=str)
            # Excel 單一儲存格最多約 32,767 字元；分段保存，避免長公告被截斷。
            chunks = [raw_notice_json[i:i + 30000] for i in range(0, len(raw_notice_json), 30000)] or [""]
            detail_row = {
                "案名": clean_text(row.get("案名")),
                "標案案號": clean_text(row.get("標案案號")),
                "招標機關": clean_text(row.get("招標機關")),
                "公告日期": clean_text(notice.get("date")),
                "公告類型": clean_text(brief.get("type") or notice.get("type")),
                "公告檔名": clean_text(notice.get("filename")),
            }
            for chunk_index, chunk in enumerate(chunks, start=1):
                detail_row[f"完整公告 JSON（第 {chunk_index} 段）"] = chunk
            detail_rows.append(detail_row)

    detail_df = pd.DataFrame(detail_rows)
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="標案清單")
        detail_df.to_excel(writer, index=False, sheet_name="完整API明細")
        for sheet_name in writer.sheets:
            worksheet = writer.sheets[sheet_name]
            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions
            for column_cells in worksheet.columns:
                max_length = 0
                column_letter = column_cells[0].column_letter
                for cell in column_cells[:200]:
                    try:
                        max_length = max(max_length, min(len(str(cell.value or "")), 60))
                    except Exception:
                        pass
                worksheet.column_dimensions[column_letter].width = min(max(max_length + 2, 12), 55)
    return output.getvalue()


# =========================================================
# 8. 主畫面
# =========================================================
st.title("🏛️ 政府採購網標案搜尋與匯出系統")
st.caption("資料完全以 OpenFun JSON API 為主，透過 /api/tender 取得公告歷程；不逐筆連線政府採購網 HTML。")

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
            result_df, raw_count, hit_limit, api_errors = search_tenders(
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
            st.session_state["search_meta"] = (raw_count, hit_limit, api_errors)


# =========================================================
# 9. 搜尋結果與匯出（精簡列表）
# =========================================================
if "search_df" in st.session_state:
    df = st.session_state["search_df"].copy()
    raw_count, hit_limit, api_errors = st.session_state.get("search_meta", (0, False, []))

    st.divider()
    st.subheader(f"📋 搜尋結果：{len(df):,} 筆")

    metric1, metric2, metric3 = st.columns(3)
    metric1.metric("符合標案", f"{len(df):,} 筆")
    metric2.metric("初篩公告", f"{raw_count:,} 筆")
    ready_count = sum(
        1 for _, r in df.iterrows()
        if r.get("抓取狀態") == "JSON API 已取得完整公告歷程"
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

    if api_errors:
        st.warning("JSON API 搜尋時有部分請求失敗，可能導致結果不完整。請查看下方明細抓取診斷。")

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
            "投標期限", "開標時間", "公告時間", "聯絡人", "聯絡電話", "聯絡資訊", "抓取狀態", "公告連結",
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
            "聯絡人": st.column_config.TextColumn("聯絡人", width="medium"),
            "聯絡電話": st.column_config.TextColumn("聯絡電話", width="medium"),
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
                "資料來源：OpenFun JSON API（搜尋清單 + /api/tender 公告歷程）。本版本不會發送政府採購網 HTML 請求；API 未提供的欄位會標示未提供。完整公告原始 JSON 會放在 Excel 的「完整API明細」工作表。"
            )
            if api_errors:
                st.error("搜尋 API 錯誤：\n" + "\n".join(api_errors[:20]))
            if "抓取狀態" in df.columns:
                st.dataframe(
                    df[["案名", "標案案號", "抓取狀態"]],
                    use_container_width=True,
                    hide_index=True,
                )
