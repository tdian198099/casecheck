import time
from datetime import date, datetime, timedelta
from io import BytesIO
from urllib.parse import urlencode, urlparse, parse_qs
from html import unescape
import re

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

REQUEST_TIMEOUT = 20
REQUEST_PAUSE_SECONDS = 0.15

EMPTY_CONTACT = "詳見原公告"
EMPTY_BUDGET = "未公開 / 詳見公告"
EMPTY_DEADLINE = "未提供"
EMPTY_OPEN_TIME = "未提供"

CONTACT_KEYWORDS = (
    "聯絡人", "聯絡電話", "聯絡電話號碼", "承辦人", "承辦單位",
    "電話", "傳真", "電子郵件", "電子信箱", "信箱", "e-mail", "email",
)
BUDGET_KEYWORDS = ("預算金額", "預算金額級距", "採購預算")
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
        word in k for word in ("決標", "底價", "是否", "級距代碼")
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


# =========================================================
# 2.5 官方採購網舊版明細頁備援解析
# =========================================================
def extract_pcc_pk(url):
    """從官方採購網明細網址取出 pkPmsMain。"""
    try:
        values = parse_qs(urlparse(clean_text(url)).query)
        return clean_text((values.get("pkPmsMain") or [""])[0])
    except Exception:
        return ""


def fetch_official_pcc_detail(url):
    """讀取舊版政府採購網明細頁，將表格中的欄位轉成標準欄位。

    官方頁面若需驗證、被網站阻擋或改版，會回傳空結果，不影響 API 搜尋列。
    """
    result = {
        "聯絡資訊": EMPTY_CONTACT,
        "預算": EMPTY_BUDGET,
        "投標期限": EMPTY_DEADLINE,
        "開標時間": EMPTY_OPEN_TIME,
        "案名": "", "標案案號": "", "招標機關": "",
    }
    if not clean_text(url).startswith("https://web.pcc.gov.tw/"):
        return result
    try:
        response = requests.get(
            url, headers={**HEADERS, "Referer": "https://web.pcc.gov.tw/"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        response.encoding = response.apparent_encoding or "utf-8"
        html = response.text
    except requests.RequestException:
        return result

    # 優先以 HTML 表格的相鄰儲存格組成 label/value；兼容 td/th 及巢狀標籤。
    pairs = []
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for table in soup.find_all("table"):
            for tr in table.find_all("tr"):
                cells = [" ".join(c.stripped_strings) for c in tr.find_all(["th", "td"], recursive=False)]
                cells = [clean_text(x).rstrip("：:") for x in cells]
                for i in range(0, len(cells) - 1, 2):
                    if cells[i] and cells[i + 1]:
                        pairs.append((cells[i], cells[i + 1]))
                for i in range(len(cells) - 1):
                    if cells[i] and cells[i + 1]:
                        pairs.append((cells[i], cells[i + 1]))
        page_text = "\n".join(soup.stripped_strings)
    except Exception:
        page_text = unescape(re.sub(r"<[^>]+>", " ", html))

    # 頁面全文亦作備援，支援「欄位名稱：欄位內容」及換行格式。
    text_blob = clean_text(page_text).replace("：", ":")
    labels = [
        ("案名", ("標案名稱", "採購案名稱", "標的名稱")),
        ("標案案號", ("標案案號", "採購案號", "案號")),
        ("招標機關", ("機關名稱", "招標機關")),
        ("預算", ("預算金額", "採購預算")),
        ("投標期限", ("截止投標", "截止收件", "投標截止時間", "投標期限")),
        ("開標時間", ("開標時間", "開標日期")),
    ]
    for label, aliases in labels:
        found = ""
        for key, value in pairs:
            if any(alias in key for alias in aliases) and value:
                found = value
                break
        if not found:
            for alias in aliases:
                m = re.search(re.escape(alias) + r"\s*[:：]?\s*([^\n]{1,160})", page_text)
                if m:
                    found = clean_text(m.group(1))
                    break
        if found:
            result[label] = found

    contact_items = []
    for key, value in pairs:
        if is_contact_key(key) and "是否" not in key and value:
            item = f"{key}: {value}"
            if item not in contact_items:
                contact_items.append(item)
    if contact_items:
        result["聯絡資訊"] = " | ".join(contact_items)
    else:
        # 常見舊版欄位可能在整頁文字而非表格標籤內
        for label in ("聯絡人", "聯絡電話", "傳真", "電子郵件信箱"):
            m = re.search(re.escape(label) + r"\s*[:：]?\s*([^\n]{1,100})", page_text)
            if m:
                contact_items.append(f"{label}: {clean_text(m.group(1))}")
        if contact_items:
            result["聯絡資訊"] = " | ".join(contact_items)
    return result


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

    # 速度優先：搜尋階段只整理搜尋 API 已回傳的公告，不逐筆呼叫 /api/tender。
    # 完整聯絡人、預算、投標期限、開標時間，改由使用者選取後再補抓。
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
# 6. 補抓明細
# =========================================================
def enrich_rows_with_detail(df, indices):
    updated = df.copy()
    indices = list(indices)
    total = len(indices)

    if total == 0:
        return updated

    progress = st.progress(0, text="正在補抓單筆標案明細...")

    for count, index in enumerate(indices, start=1):
        row = updated.loc[index]
        unit_id = clean_text(row.get("機關代碼"))
        job_number = clean_text(row.get("標案案號"))

        history = fetch_tender_records(unit_id, job_number)
        if history:
            merged = merge_tender_fields(history)
            latest_status = get_latest_status(
                history,
                clean_text(row.get("原始類型")),
            )

            updated.at[index, "聯絡資訊"] = merged["聯絡資訊"]
            updated.at[index, "預算"] = merged["預算"]
            updated.at[index, "投標期限"] = merged["投標期限"]
            updated.at[index, "開標時間"] = merged["開標時間"]
            updated.at[index, "類型"] = latest_status

            if merged.get("採購網連結", "").startswith("http"):
                updated.at[index, "公告連結"] = merged["採購網連結"]

        # OpenFun 歷程缺欄位時，嘗試讀取官方舊版明細頁（含 pkPmsMain）。
        official_url = clean_text(updated.at[index, "公告連結"])
        pk_value = extract_pcc_pk(official_url)
        if pk_value:
            official = fetch_official_pcc_detail(official_url)
            for field in ("聯絡資訊", "預算", "投標期限", "開標時間"):
                empty_value = {
                    "聯絡資訊": EMPTY_CONTACT,
                    "預算": EMPTY_BUDGET,
                    "投標期限": EMPTY_DEADLINE,
                    "開標時間": EMPTY_OPEN_TIME,
                }[field]
                if clean_text(updated.at[index, field]) in ("", empty_value) and official[field] != empty_value:
                    updated.at[index, field] = official[field]

        progress.progress(
            count / total,
            text=f"正在補抓單筆標案明細（{count}/{total}）...",
        )
        time.sleep(REQUEST_PAUSE_SECONDS)

    progress.empty()
    return updated


# =========================================================
# 7. Excel 匯出
# =========================================================
def to_excel_bytes(df):
    output = BytesIO()
    export_df = df.drop(
        columns=["選取", "機關代碼", "原始日期", "原始類型"],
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
st.caption("搜尋後自動逐筆取得 OpenFun API 公告歷程；欄位不足時再嘗試官方採購網明細頁。")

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

    official_detail_url = st.text_input(
        "官方採購網明細網址（選填；可貼上 searchTenderDetail?pkPmsMain=...）",
        placeholder="https://web.pcc.gov.tw/tps/QueryTender/query/searchTenderDetail?pkPmsMain=...",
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
        with st.spinner("正在搜尋公告並自動逐筆取得完整明細，案件較多時需要一些時間..."):
            result_df, raw_count, hit_limit = search_tenders(
                keyword_input,
                job_input,
                type_input,
                start_date,
                end_date,
                max_pages=int(max_pages),
            )

            # 使用者貼入官方明細網址時，額外讀取該筆頁面，避免它不在目前日期搜尋結果內。
            direct_url = clean_text(official_detail_url)
            if direct_url and extract_pcc_pk(direct_url):
                direct_fields = fetch_official_pcc_detail(direct_url)
                if any(direct_fields[k] not in (EMPTY_CONTACT, EMPTY_BUDGET, EMPTY_DEADLINE, EMPTY_OPEN_TIME) for k in ("聯絡資訊", "預算", "投標期限", "開標時間")):
                    extra = {
                        "選取": False,
                        "案名": direct_fields["案名"] or "（由官方明細網址讀取）",
                        "標案案號": direct_fields["標案案號"],
                        "招標機關": direct_fields["招標機關"],
                        "機關代碼": "", "原始日期": "", "原始類型": "官方明細頁",
                        "類型": "官方明細頁", "聯絡資訊": direct_fields["聯絡資訊"],
                        "預算": direct_fields["預算"], "公告時間": "",
                        "投標期限": direct_fields["投標期限"],
                        "開標時間": direct_fields["開標時間"], "公告連結": direct_url,
                    }
                    result_df = pd.concat([result_df, pd.DataFrame([extra])], ignore_index=True)

            # 搜尋完成即自動補齊所有結果，不再要求勾選或手動按補抓。
            if not result_df.empty:
                result_df = enrich_rows_with_detail(result_df, result_df.index.tolist())

            st.session_state["search_df"] = result_df
            st.session_state["search_meta"] = (raw_count, hit_limit)


# =========================================================
# 9. 搜尋結果、補抓、匯出
# =========================================================
if "search_df" in st.session_state:
    df = st.session_state["search_df"]
    raw_count, hit_limit = st.session_state.get(
        "search_meta",
        (0, False),
    )

    st.divider()
    st.subheader(
        f"📋 搜尋結果（符合條件 {len(df)} 筆／初篩公告 {raw_count} 筆）"
    )
    st.caption("✅ 搜尋完成後已自動逐筆取得完整公告歷程；若官方頁面限制存取，欄位會保留未提供狀態，不會刪除標案。")

    if hit_limit:
        st.warning(
            "⚠️ 關鍵字搜尋結果超過目前設定的最大翻頁數；"
            "若有漏件，可調高翻頁數或縮小日期區間。"
        )

    if df.empty:
        st.info(
            "查無符合條件的標案。建議放寬日期區間、改選「全部」測試，"
            "或確認資料庫是否已收錄目標公告。"
        )

    else:
        col_all, col_none, _, _ = st.columns([1, 1.2, 2.3, 3.5])

        if col_all.button("✅ 全選"):
            st.session_state["search_df"]["選取"] = True
            st.rerun()

        if col_none.button("⬜ 取消全選"):
            st.session_state["search_df"]["選取"] = False
            st.rerun()

        hidden_columns = {"機關代碼", "原始日期", "原始類型"}
        display_columns = [
            column for column in df.columns
            if column not in hidden_columns
        ]

        edited_df = st.data_editor(
            df[display_columns],
            column_config={
                "選取": st.column_config.CheckboxColumn(
                    "勾選",
                    default=False,
                    width="small",
                ),
                "公告連結": st.column_config.LinkColumn(
                    "公告檢視頁",
                    display_text="🔗 開啟公告頁",
                    width="small",
                ),
                "案名": st.column_config.TextColumn(
                    "標案名稱",
                    width="large",
                ),
                "聯絡資訊": st.column_config.TextColumn(
                    "聯絡資訊",
                    width="large",
                ),
            },
            disabled=[
                "案名",
                "標案案號",
                "招標機關",
                "類型",
                "聯絡資訊",
                "預算",
                "公告時間",
                "投標期限",
                "開標時間",
                "公告連結",
            ],
            hide_index=True,
            use_container_width=True,
        )

        st.session_state["search_df"]["選取"] = edited_df["選取"].values
        selected_indices = edited_df.index[
            edited_df["選取"] == True
        ].tolist()

        selected_rows = st.session_state["search_df"][
            st.session_state["search_df"]["選取"] == True
        ]

        st.markdown(f"目前已勾選 **{len(selected_rows)}** 筆案件。")

        if not selected_rows.empty:
            excel_data = to_excel_bytes(selected_rows)
            filename = (
                f"政府採購標案匯出_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
            )

            st.download_button(
                label=(
                    f"📥 匯出已勾選的 {len(selected_rows)} 筆案件為 Excel (.xlsx)"
                ),
                data=excel_data,
                file_name=filename,
                mime=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
                type="primary",
            )

            with st.expander(
                "🛠️ 除錯檢視：第一筆勾選案件的 /api/tender 原始資料"
            ):
                first_row = selected_rows.iloc[0]
                raw_url = f"{API_BASE}/tender"

                st.caption(
                    f"API：{raw_url} ｜ "
                    f"unit_id={first_row.get('機關代碼', '')} ｜ "
                    f"job_number={first_row.get('標案案號', '')}"
                )

                payload = request_json(
                    raw_url,
                    params={
                        "unit_id": clean_text(first_row.get("機關代碼")),
                        "job_number": clean_text(first_row.get("標案案號")),
                    },
                )

                if payload is None:
                    st.error("讀取 API 原始 JSON 失敗。")
                else:
                    st.json(payload)

                    records = (
                        payload.get("records", [])
                        if isinstance(payload, dict)
                        else []
                    )

                    if records:
                        latest = latest_record(records)
                        st.markdown("**最新公告 detail 攤平欄位：**")
                        st.json(
                            flatten_detail(
                                latest.get("detail", {})
                                if isinstance(latest, dict)
                                else {}
                            )
                        )

                        st.markdown("**依本程式判斷的公告歷程：**")
                        history_table = []
                        for item in sort_records_newest_first(records):
                            history_table.append({
                                "日期": get_record_date(item),
                                "類型": get_record_type(item),
                                "案名": get_record_title(item),
                                "是否招標流程": is_tender_stage_type(
                                    get_record_type(item)
                                ),
                            })
                        st.dataframe(
                            pd.DataFrame(history_table),
                            use_container_width=True,
                            hide_index=True,
                        )
