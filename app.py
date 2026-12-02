import json
import os
import time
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
    page_title="聿得標案快搜系統",
    page_icon="🏛️",
    layout="wide",
)

API_BASE = "https://pcc-api.openfun.app/api"
VIEWER_BASE = "https://openfunltd.github.io/pcc-viewer/tender.html"

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

REQUEST_TIMEOUT = 18
REQUEST_PAUSE_SECONDS = 0.25
DETAIL_WORKERS = 2
API_RETRY_COUNT = 3
API_RETRY_BACKOFF = 3.0

STATUS_OK = "JSON API 已取得完整公告歷程"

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

TOKEN_SEARCH_COLUMNS = [
    "機關資料:聯絡人",
    "機關資料:聯絡電話",
    "已公告資料:預算金額",
    "投標段:截止投標",
    "開標段:開標時間",
    "機關資料:機關名稱",
    "採購資料:標案名稱",
]
GUEST_SEARCH_COLUMNS = TOKEN_SEARCH_COLUMNS[:3]


def clean_text(value):
    """將 API 欄位轉成乾淨字串；保留數字 0。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return ""
    text = " ".join(str(value).split()).strip()
    return "" if text.lower() in {"none", "null", "nan"} else text


def get_configured_token():
    """取得 OpenFun Token：優先使用 Session 覆寫，其次 st.secrets，再其次環境變數。"""
    if "override_openfun_token" in st.session_state:
        override = clean_text(st.session_state["override_openfun_token"])
        if override:
            return override
    try:
        secret_token = clean_text(st.secrets.get("OPENFUN_API_TOKEN", ""))
        if secret_token:
            return secret_token
    except Exception:
        pass
    return clean_text(os.getenv("OPENFUN_API_TOKEN", ""))


def build_headers(token=""):
    headers = dict(BASE_HEADERS)
    active_token = clean_text(token) or get_configured_token()
    if active_token:
        headers["Authorization"] = f"Bearer {active_token}"
    return headers


def get_active_columns(token=""):
    """依是否具備 Token 決定搜尋時附加的 columns[]（去重並遵守上限）。"""
    has_token = bool(clean_text(token) or get_configured_token())
    candidates = TOKEN_SEARCH_COLUMNS if has_token else GUEST_SEARCH_COLUMNS
    limit = 30 if has_token else 3
    unique_cols = []
    for col in candidates:
        c = clean_text(col)
        if c and c not in unique_cols:
            unique_cols.append(c)
        if len(unique_cols) >= limit:
            break
    return unique_cols


# =========================================================
# 1. 登入驗證
# =========================================================
def check_password():
    if st.session_state.get("password_correct", False):
        return True

    st.title("🔒 聿得標案快搜系統")

    with st.form("login_form"):
        password = st.text_input("存取密碼", type="password")
        submitted = st.form_submit_button("登入", type="primary")

        if submitted:
            try:
                correct_password = st.secrets.get("APP_PASSWORD", "1234")
            except Exception:
                correct_password = "1234"
            if password == correct_password:
                st.session_state["password_correct"] = True
                st.rerun()
            else:
                st.error("❌ 密碼錯誤")

    return False


if not check_password():
    st.stop()

st.markdown(
    """
    <style>
    .block-container {padding-top: 1.1rem; padding-bottom: 1.6rem; max-width: 1600px;}
    [data-testid="stMetric"] {background: rgba(120,120,120,.07); padding: 10px 12px; border-radius: 10px;}
    [data-testid="stVerticalBlockBorderWrapper"] {border-radius: 12px;}
    @media (max-width: 760px) {
      .block-container {padding-left: .8rem; padding-right: .8rem;}
      h1 {font-size: 1.5rem !important;}
      h2 {font-size: 1.2rem !important;}
      h3 {font-size: 1.05rem !important;}
      [data-testid="stHorizontalBlock"] {gap: .5rem;}
      [data-testid="stMetric"] {padding: 8px;}
      div[data-testid="stButton"] button, div[data-testid="stDownloadButton"] button {width: 100%;}
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# =========================================================
# 2. 共用工具與欄位解析
# =========================================================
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
    return clean_text(record.get("date"))


def record_matches_date(record, start_int, end_int):
    value = get_record_date(record)
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) < 8:
        return False
    try:
        record_date_int = int(digits[:8])
        datetime.strptime(digits[:8], "%Y%m%d")
    except (TypeError, ValueError):
        return False
    return int(start_int) <= record_date_int <= int(end_int)


def date_sort_key(record):
    value = get_record_date(record)
    digits = "".join(ch for ch in value if ch.isdigit())
    return digits or value


def sort_records_newest_first(records):
    return sorted(records, key=date_sort_key, reverse=True)


def is_no_award_type(record_type):
    text = clean_text(record_type)
    return "無法決標" in text or "未能決標" in text


def is_award_type(record_type):
    text = clean_text(record_type)
    return ("決標" in text or "決標公告" in text) and not is_no_award_type(text)


def is_tender_stage_type(record_type):
    text = clean_text(record_type)
    if not text:
        return False
    if is_no_award_type(text) or is_award_type(text):
        return False
    return any(word in text for word in ("招標", "更正", "徵求"))


def flatten_detail(obj, prefix="", output=None):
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


def _key_has(key, words):
    normalized = clean_text(key).lower().replace(" ", "")
    return any(word.lower().replace(" ", "") in normalized for word in words)


def _not_status_key(key):
    return not any(word in clean_text(key) for word in ("是否", "有無", "狀態", "備註"))


def extract_detail_fields(detail):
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
    try:
        return json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return "{}"


# =========================================================
# 3. OpenFun API 呼叫與快取（含 429 退避重試）
# =========================================================
def request_json_response(url, params=None, timeout=REQUEST_TIMEOUT, token=""):
    headers = build_headers(token)
    last_error = "API 連線失敗"

    for attempt in range(API_RETRY_COUNT + 1):
        try:
            response = requests.get(
                url,
                params=params,
                headers=headers,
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

            err_code = ""
            message = ""
            if isinstance(payload, dict):
                err_code = clean_text(payload.get("error_code"))
                message = clean_text(payload.get("message") or payload.get("error"))
            detail_msg = " / ".join(x for x in (err_code, message) if x)
            last_error = f"HTTP {response.status_code} {response.reason}" + (
                f"：{detail_msg}" if detail_msg else ""
            )

            if response.status_code not in (429, 500, 502, 503, 504) or attempt >= API_RETRY_COUNT:
                return payload, last_error

            wait_seconds = API_RETRY_BACKOFF * (2 ** attempt)
            retry_after = clean_text(response.headers.get("Retry-After"))
            if retry_after:
                try:
                    wait_seconds = max(float(retry_after), 1.0)
                except ValueError:
                    pass
            time.sleep(min(wait_seconds, 20.0))

        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}：{clean_text(exc)}"
            if attempt >= API_RETRY_COUNT:
                return None, last_error
            time.sleep(API_RETRY_BACKOFF * (attempt + 1))

    return None, last_error


@st.cache_data(ttl=1800, show_spinner=False)
def get_db_info(token_fingerprint=""):
    payload, _ = request_json_response(f"{API_BASE}/getinfo", timeout=10)
    return payload if isinstance(payload, dict) else None


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_tender_records(unit_id, job_number, token_fingerprint=""):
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

    cleaned_records = [dict(item) for item in records if isinstance(item, dict)]

    if not cleaned_records and isinstance(payload, dict):
        err_code = clean_text(payload.get("error_code"))
        api_message = clean_text(payload.get("message") or payload.get("error"))
        msg = " / ".join(x for x in (err_code, api_message) if x)
        if msg:
            error = msg

    return {"records": cleaned_records, "error": error}


def _fetch_tender_with_pace(unit_id, job_no, token_fp):
    time.sleep(REQUEST_PAUSE_SECONDS)
    return fetch_tender_records(unit_id, job_no, token_fp)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_search_page(endpoint, params, token_fingerprint=""):
    query_params = list(params.items()) if isinstance(params, dict) else list(params)
    for column in get_active_columns():
        query_params.append(("columns[]", column))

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
    latest = latest_record(records)
    if not latest:
        return clean_text(fallback_type)
    latest_type = get_record_type(latest)
    if is_no_award_type(latest_type):
        return "無法決標"
    return latest_type or clean_text(fallback_type)


def choose_tender_records(records):
    return [
        record
        for record in sort_records_newest_first(records)
        if is_tender_stage_type(get_record_type(record))
    ]


def get_record_source_url(record):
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
        "聯絡人": "未提供",
        "聯絡電話": "未提供",
        "聯絡資訊": EMPTY_CONTACT,
        "預算": EMPTY_BUDGET,
        "投標期限": EMPTY_DEADLINE,
        "開標時間": EMPTY_OPEN_TIME,
    }
    for record in candidates:
        detail = record.get("detail")
        fields = extract_detail_fields(detail if isinstance(detail, dict) else {})
        for field, empty in empty_values.items():
            if merged[field] == empty and fields.get(field, empty) != empty:
                merged[field] = fields[field]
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
        "抓取狀態": "等待擷取",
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


# =========================================================
# 5. 搜尋邏輯
# =========================================================
def search_tenders(keyword, job_no, tender_type, start_date, end_date, max_pages=25):
    raw_records = []
    hit_page_limit = False
    api_errors = []
    token_fp = get_configured_token()[-6:]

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
                token_fingerprint=token_fp,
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
            st.warning("⚠️ 未輸入關鍵字時單次最多查詢 21 天，已自動調整起始日。")
            actual_start = end_date - timedelta(days=21)

        current = actual_start
        while current <= end_date:
            records, _, api_error = fetch_search_page(
                "listbydate",
                {"date": current.strftime("%Y%m%d")},
                token_fingerprint=token_fp,
            )
            if api_error:
                api_errors.append(f"listbydate {current.strftime('%Y%m%d')}：{api_error}")
            raw_records.extend(records)
            current += timedelta(days=1)
            time.sleep(REQUEST_PAUSE_SECONDS)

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

    for key, notices in grouped_records.items():
        ordered_notices = sort_records_newest_first(notices)
        if not ordered_notices:
            continue

        latest_notice = ordered_notices[0]
        latest_type = get_record_type(latest_notice)

        if tender_type == "招標公告":
            if not any(is_tender_stage_type(get_record_type(item)) for item in ordered_notices):
                continue
        elif tender_type == "無法決標":
            if not is_no_award_type(latest_type):
                continue
        elif tender_type == "決標公告":
            if not is_award_type(latest_type):
                continue
        elif tender_type != "全部":
            if not any(matches_tender_type(get_record_type(item), tender_type) for item in ordered_notices):
                continue

        grouped[key] = build_enriched_row(latest_notice, [latest_notice])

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
# 6. 自動／手動補抓完整明細（/api/tender）
# =========================================================
def enrich_rows_with_detail(df, indices, clear_cache_for_targets=False):
    updated = df.copy()
    indices = [idx for idx in indices if idx in updated.index]
    if not indices:
        return updated

    token_fp = get_configured_token()[-6:]
    if clear_cache_for_targets:
        fetch_tender_records.clear()

    jobs = {
        index: (clean_text(updated.loc[index].get("機關代碼")), clean_text(updated.loc[index].get("標案案號")))
        for index in indices
    }

    progress = st.progress(0, text=f"正在取得 {len(indices)} 筆標案完整明細…")
    histories = {}
    errors = {}
    completed = 0

    with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as pool:
        futures = {
            pool.submit(_fetch_tender_with_pace, unit_id, job_no, token_fp): index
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
            progress.progress(completed / len(indices), text=f"明細讀取中（{completed}/{len(indices)}）…")

    for index in indices:
        history = histories.get(index, [])
        if history:
            merged = merge_tender_fields(history)
            latest_status = get_latest_status(history, clean_text(updated.at[index, "原始類型"]))
            updated.at[index, "類型"] = latest_status
            for field, empty in (
                ("聯絡人", "未提供"),
                ("聯絡電話", "未提供"),
                ("聯絡資訊", EMPTY_CONTACT),
                ("預算", EMPTY_BUDGET),
                ("投標期限", EMPTY_DEADLINE),
                ("開標時間", EMPTY_OPEN_TIME),
            ):
                if merged.get(field) != empty:
                    updated.at[index, field] = merged[field]
            url = merged.get("採購網連結", "")
            if url:
                updated.at[index, "公告連結"] = url

            updated.at[index, "完整JSON明細"] = json.dumps(
                history, ensure_ascii=False, separators=(",", ":"), default=str
            )
            updated.at[index, "抓取狀態"] = STATUS_OK
        else:
            error = errors.get(index, "")
            updated.at[index, "抓取狀態"] = "未取得公告歷程" + (f"：{error}" if error else "")

    progress.empty()
    return updated


# =========================================================
# 7. Excel 匯出
# =========================================================
def to_excel_bytes(df):
    output = BytesIO()
    export_df = df.drop(
        columns=["選取", "機關代碼", "原始日期", "原始類型", "API明細網址", "完整JSON明細", "抓取狀態"],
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
# 8. 主畫面與 Token 設定
# =========================================================
with st.sidebar:
    st.header("🔑 OpenFun Token")
    has_token_now = bool(get_configured_token())
    st.caption("狀態：" + ("✅ 已啟用" if has_token_now else "⚠️ 未設定"))
    token_input = st.text_input(
        "臨時覆寫 Token（選填）",
        value=st.session_state.get("override_openfun_token", ""),
        type="password",
    )
    if st.button("套用並清除快取", use_container_width=True):
        st.session_state["override_openfun_token"] = token_input.strip()
        st.cache_data.clear()
        st.rerun()

st.title("🏛️ 聿得標案快搜系統")

db_info = get_db_info(get_configured_token()[-6:])
if db_info:
    latest_data = clean_text(db_info.get("最新資料時間"))
    total_count = db_info.get("公告數", "")
    try:
        total_text = f"{int(total_count):,}"
    except (TypeError, ValueError):
        total_text = clean_text(total_count)

    st.caption(f"最新公告日期：**{latest_data or '未提供'}** ｜ 總公告數：**{total_text or '未提供'}** 筆")

with st.form("search_form"):
    col1, col2, col3 = st.columns([2, 1.5, 1.5])

    with col1:
        keyword_input = st.text_input(
            "標案名稱關鍵字",
            placeholder="例如：資訊系統、清潔、工程...",
        )

    with col2:
        job_input = st.text_input(
            "標案案號",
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
            "最大翻頁數",
            min_value=5,
            max_value=100,
            value=25,
            step=5,
        )

    submitted = st.form_submit_button(
        "🔍 開始搜尋",
        type="primary",
        use_container_width=True,
    )

if submitted:
    if start_date > end_date:
        st.error("❌ 起始日期不能晚於結束日期")
    else:
        with st.spinner("搜尋並擷取標案明細中…"):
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
            st.session_state["search_df"] = result_df
            st.session_state["search_meta"] = (raw_count, hit_limit, api_errors)
            st.session_state.pop("results_editor", None)


# =========================================================
# 9. 搜尋結果、失敗項目補抓與匯出
# =========================================================
if "search_df" in st.session_state:
    df = st.session_state["search_df"].copy()
    raw_count, hit_limit, api_errors = st.session_state.get("search_meta", (0, False, []))

    st.divider()
    st.subheader(f"📋 搜尋結果：{len(df):,} 筆")

    failed_mask = (
        df["抓取狀態"].ne(STATUS_OK)
        if ("抓取狀態" in df.columns and not df.empty)
        else pd.Series(dtype=bool)
    )
    failed_count = int(failed_mask.sum()) if not df.empty else 0

    metric1, metric2, metric3 = st.columns(3)
    metric1.metric("符合標案", f"{len(df):,} 筆")
    metric2.metric("初篩公告", f"{raw_count:,} 筆")
    metric3.metric("完整明細成功 / 待補抓", f"{len(df) - failed_count:,} / {failed_count:,} 筆")

    if api_errors:
        st.warning("⚠️ 部分搜尋分頁請求失敗，詳情見下方「明細抓取診斷」。")

    if hit_limit:
        st.warning("⚠️ 結果超過設定的最大翻頁數，可調高翻頁數或縮小日期區間。")

    if df.empty:
        st.info("查無符合條件的標案。")
    else:
        btn_col1, btn_col2, btn_col3, btn_col4 = st.columns([1, 1, 1.3, 1.5])
        if btn_col1.button("☑️ 全選", use_container_width=True):
            st.session_state["search_df"]["選取"] = True
            st.session_state.pop("results_editor", None)
            st.rerun()

        if btn_col2.button("取消全選", use_container_width=True):
            st.session_state["search_df"]["選取"] = False
            st.session_state.pop("results_editor", None)
            st.rerun()

        if btn_col3.button(
            f"⚠️ 勾選失敗項目（{failed_count}）",
            disabled=(failed_count == 0),
            use_container_width=True,
        ):
            st.session_state["search_df"]["選取"] = failed_mask
            st.session_state.pop("results_editor", None)
            st.rerun()

        retry_clicked = btn_col4.button(
            "🔄 重新補抓已勾選項目",
            type="secondary",
            use_container_width=True,
        )

        # 列表中不包含「抓取狀態」欄位
        preferred_columns = [
            "選取", "案名", "招標機關", "標案案號", "類型", "預算",
            "投標期限", "開標時間", "公告時間", "聯絡人", "聯絡電話", "聯絡資訊", "公告連結",
        ]
        display_columns = [c for c in preferred_columns if c in df.columns]
        display_df = df[display_columns].copy()

        column_config = {
            "選取": st.column_config.CheckboxColumn("選取", default=False, width="small"),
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
            "公告連結": st.column_config.LinkColumn("原始公告", display_text="開啟公告", width="small"),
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
        selected_mask = st.session_state["search_df"]["選取"].fillna(False).astype(bool)
        selected_rows = st.session_state["search_df"][selected_mask]

        if retry_clicked:
            if selected_rows.empty:
                st.warning("請先勾選要重新補抓的項目。")
            else:
                updated_df = enrich_rows_with_detail(
                    st.session_state["search_df"],
                    selected_rows.index.tolist(),
                    clear_cache_for_targets=True,
                )
                st.session_state["search_df"] = updated_df
                st.session_state.pop("results_editor", None)
                st.rerun()

        st.markdown(f"已選取 **{len(selected_rows):,}** 筆")

        if not selected_rows.empty:
            excel_data = to_excel_bytes(selected_rows)
            filename = f"聿得標案快搜匯出_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
            st.download_button(
                label=f"📥 匯出已選取的 {len(selected_rows):,} 筆案件為 Excel",
                data=excel_data,
                file_name=filename,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
                use_container_width=True,
            )

        if api_errors or failed_count > 0:
            with st.expander(f"🔧 明細抓取診斷（失敗 {failed_count} 筆）"):
                if api_errors:
                    st.error("搜尋 API 錯誤：\n" + "\n".join(api_errors[:20]))
                if failed_count > 0 and "抓取狀態" in df.columns:
                    st.dataframe(
                        df.loc[failed_mask, ["案名", "標案案號", "抓取狀態"]],
                        use_container_width=True,
                        hide_index=True,
                    )
