import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from io import BytesIO
from html.parser import HTMLParser
from html import unescape
from urllib.parse import parse_qs, urlparse

import pandas as pd
import requests
import streamlit as st

# ============================================================
# Government Procurement Tender Finder - simplified rewrite
# ============================================================
st.set_page_config(page_title="政府採購標案搜尋", page_icon="🏛️", layout="wide")

API = "https://pcc-api.openfun.app/api"
PCC_DETAIL = "https://web.pcc.gov.tw/tps/QueryTender/query/searchTenderDetail"
TIMEOUT = 12
WORKERS = 8
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

EMPTY = {
    "聯絡資訊": "未取得",
    "預算": "未取得／未公開",
    "投標期限": "未取得",
    "開標時間": "未取得",
}


def text(value):
    if value is None or isinstance(value, (dict, list)):
        return ""
    s = re.sub(r"\s+", " ", str(value)).strip()
    return "" if s.lower() in {"none", "null", "nan"} else s


@st.cache_data(ttl=300, show_spinner=False)
def get_json(url, params=None):
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError):
        return None


def records_from_payload(data):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("records", "notices", "data"):
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
    return []


def record_type(r):
    b = r.get("brief") if isinstance(r.get("brief"), dict) else {}
    return text(b.get("type") or r.get("type"))


def record_title(r):
    b = r.get("brief") if isinstance(r.get("brief"), dict) else {}
    return text(b.get("title") or r.get("title"))


def record_date(r):
    return text(r.get("date"))


def flatten(obj, out=None):
    if out is None:
        out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                flatten(v, out)
            else:
                val = text(v)
                if val:
                    out[str(k)] = val
    elif isinstance(obj, list):
        for item in obj:
            flatten(item, out)
    return out


def pick(flat, labels):
    # Exact/substring matching on the original government field labels.
    for label, value in flat.items():
        key = label.replace(" ", "")
        if any(alias in key for alias in labels) and "是否" not in key:
            if value:
                return value
    return ""


def parse_api_detail(records):
    # Newest tender-stage notice first; then older notices only fill missing fields.
    ordered = sorted(records, key=lambda x: re.sub(r"\D", "", record_date(x)), reverse=True)
    merged = dict(EMPTY)
    contacts = []
    source = ""
    for r in ordered:
        kind = record_type(r)
        if "決標" in kind or "無法決標" in kind:
            continue
        detail = r.get("detail") if isinstance(r.get("detail"), dict) else {}
        flat = flatten(detail)
        if merged["預算"] == EMPTY["預算"]:
            v = pick(flat, ("預算金額", "採購預算"))
            if v and "決標" not in v:
                merged["預算"] = v
        if merged["投標期限"] == EMPTY["投標期限"]:
            merged["投標期限"] = pick(flat, ("截止投標", "截止收件", "投標截止", "投標期限")) or merged["投標期限"]
        if merged["開標時間"] == EMPTY["開標時間"]:
            merged["開標時間"] = pick(flat, ("開標時間", "開標日期")) or merged["開標時間"]
        if not source:
            d = r.get("detail") if isinstance(r.get("detail"), dict) else {}
            for u in (r.get("source_url"), d.get("source_url"), d.get("url")):
                if text(u).startswith("https://web.pcc.gov.tw/"):
                    source = text(u)
                    break
        for k, v in flat.items():
            key = k.replace(" ", "")
            if any(x in key.lower() for x in ("聯絡人", "聯絡電話", "電話", "傳真", "電子郵件", "電子信箱", "email")) and "是否" not in key:
                item = f"{k}：{v}"
                if item not in contacts:
                    contacts.append(item)
    if contacts:
        merged["聯絡資訊"] = "；".join(contacts)
    return merged, source


@st.cache_data(ttl=3600, show_spinner=False)
def parse_official_page(url):
    """Parse the PCC detail page's table rows and visible text labels."""
    fields = dict(EMPTY)
    contacts = []
    try:
        r = requests.get(url, headers={**HEADERS, "Referer": "https://web.pcc.gov.tw/"}, timeout=TIMEOUT)
        r.raise_for_status()
        r.encoding = r.apparent_encoding or "utf-8"
        html = r.text
    except requests.RequestException as e:
        return fields, f"官方頁面連線失敗：{type(e).__name__}"

    class PCCHTMLParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.rows, self.row, self.cell = [], None, None
            self.lines = []

        def handle_starttag(self, tag, attrs):
            tag = tag.lower()
            if tag == "tr":
                self.row = []
            elif tag in ("td", "th") and self.row is not None:
                self.cell = []
            elif tag in ("br", "p", "div", "li"):
                self.lines.append("\n")

        def handle_data(self, data):
            value = unescape(data).strip()
            if not value:
                return
            self.lines.append(value + " ")
            if self.cell is not None:
                self.cell.append(value)

        def handle_endtag(self, tag):
            tag = tag.lower()
            if tag in ("td", "th") and self.cell is not None and self.row is not None:
                self.row.append(text(" ".join(self.cell)))
                self.cell = None
            elif tag == "tr" and self.row is not None:
                cells = [x for x in self.row if x]
                if len(cells) >= 2:
                    self.rows.append(cells)
                self.row = None
            elif tag in ("p", "div", "li", "tr"):
                self.lines.append("\n")

    parser = PCCHTMLParser()
    parser.feed(html)
    pairs = []
    for cells in parser.rows:
        if len(cells) == 2:
            pairs.append((cells[0].rstrip("：:"), cells[1]))
        else:
            for i in range(0, len(cells) - 1, 2):
                pairs.append((cells[i].rstrip("：:"), cells[i + 1]))
    visible = "".join(parser.lines)

    def from_pairs(aliases):
        for k, v in pairs:
            key = k.replace(" ", "")
            if any(a in key for a in aliases) and "是否" not in key and v:
                return v
        return ""

    def from_text(aliases):
        # PCC pages may render label/value in separate table cells or as [label]value.
        lines = [text(x).strip(" ：:") for x in visible.splitlines() if text(x)]
        for i, line in enumerate(lines):
            normalized = line.replace(" ", "")
            for alias in aliases:
                if normalized.startswith(alias):
                    value = line[len(alias):].strip(" ：:")
                    if not value and i + 1 < len(lines):
                        value = lines[i + 1]
                    if value and not value.startswith("["):
                        return value
                if normalized.startswith(f"[{alias}]"):
                    value = line.split("]", 1)[-1].strip(" ：:")
                    if not value and i + 1 < len(lines):
                        value = lines[i + 1]
                    if value:
                        return value
        return ""

    specs = {
        "預算": ("預算金額", "採購預算"),
        "投標期限": ("截止投標", "截止收件", "投標截止時間", "投標期限"),
        "開標時間": ("開標時間", "開標日期"),
    }
    for field, aliases in specs.items():
        fields[field] = from_pairs(aliases) or from_text(aliases) or fields[field]

    contact_aliases = ("聯絡人", "聯絡電話", "電話", "傳真", "電子郵件信箱", "電子郵件", "電子信箱")
    for k, v in pairs:
        key = k.replace(" ", "")
        if any(a in key for a in contact_aliases) and "是否" not in key and v:
            contacts.append(f"{k}：{v}")
    if not contacts:
        for alias in contact_aliases:
            value = from_text((alias,))
            if value:
                contacts.append(f"{alias}：{value}")
    if contacts:
        fields["聯絡資訊"] = "；".join(dict.fromkeys(contacts))
    return fields, ""


def extract_pk(url):
    try:
        return (parse_qs(urlparse(text(url)).query).get("pkPmsMain") or [""])[0]
    except Exception:
        return ""


def get_case_detail(unit_id, job_no):
    data = get_json(f"{API}/tender", {"unit_id": unit_id, "job_number": job_no})
    return records_from_payload(data)


def search_records(keyword, start, end, max_pages, max_days):
    found = []
    if keyword:
        for page in range(1, max_pages + 1):
            data = get_json(f"{API}/searchbytitle", {"query": keyword, "page": page})
            batch = records_from_payload(data)
            if not batch:
                break
            found.extend(batch)
            total_pages = 1
            if isinstance(data, dict):
                try:
                    total_pages = int(data.get("total_pages", 1))
                except (TypeError, ValueError):
                    pass
            if page >= total_pages:
                break
    else:
        days = (end - start).days + 1
        if days > max_days:
            start = end - timedelta(days=max_days - 1)
        current = start
        while current <= end:
            data = get_json(f"{API}/listbydate", {"date": current.strftime("%Y%m%d")})
            found.extend(records_from_payload(data))
            current += timedelta(days=1)
    start_s, end_s = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    unique = {}
    for r in found:
        digits = re.sub(r"\D", "", record_date(r))[:8]
        if digits and start_s <= digits <= end_s:
            key = (text(r.get("unit_id")), text(r.get("job_number")), digits, record_type(r))
            unique[key] = r
    return list(unique.values())


def enrich_one(row):
    unit, job = text(row.get("機關代碼")), text(row.get("標案案號"))
    history = get_case_detail(unit, job) if unit and job else []
    fields, official_url = parse_api_detail(history)
    url = official_url or text(row.get("公告連結"))
    # API details often contain the official link. Fetch official HTML only if API misses a field.
    if any(fields[k] == EMPTY[k] for k in EMPTY) and extract_pk(url):
        official_fields, error = parse_official_page(url)
        for k in EMPTY:
            if fields[k] == EMPTY[k] and official_fields[k] != EMPTY[k]:
                fields[k] = official_fields[k]
        if error:
            fields["抓取狀態"] = error
    fields.setdefault("抓取狀態", "完成" if history or url else "API未提供明細")
    latest = max(history, key=lambda x: re.sub(r"\D", "", record_date(x)), default=None)
    if latest:
        row["類型"] = record_type(latest) or row.get("類型", "")
    row.update(fields)
    if url:
        row["公告連結"] = url
    return row


def to_excel(df):
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.drop(columns=["機關代碼", "原始日期"], errors="ignore").to_excel(writer, index=False, sheet_name="標案清單")
        ws = writer.sheets["標案清單"]
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for col in ws.columns:
            letter = col[0].column_letter
            ws.column_dimensions[letter].width = min(max(max(len(str(c.value or "")) for c in col) + 2, 12), 55)
    return output.getvalue()


# ------------------------------- UI -------------------------------
st.title("🏛️ 政府採購標案搜尋與匯出")
st.caption("簡化版：API 搜尋清單 → 平行取得公告歷程 → 缺漏欄位才讀官方公告頁。")

with st.sidebar:
    st.subheader("查詢設定")
    keyword = st.text_input("標案名稱關鍵字")
    job_filter = st.text_input("標案案號（選填）")
    kind = st.selectbox("公告類型", ["招標公告", "全部", "決標公告", "無法決標"])
    start_date = st.date_input("公告起日", date.today() - timedelta(days=14))
    end_date = st.date_input("公告迄日", date.today())
    max_pages = st.number_input("關鍵字最多頁數", 1, 100, 10)
    max_days = st.number_input("無關鍵字最多查詢天數", 1, 60, 21)
    search = st.button("搜尋並自動抓取完整資料", type="primary", use_container_width=True)

st.markdown("#### 也可直接貼上官方公告網址（每行一筆）")
manual_urls = st.text_area(
    "官方網址",
    value="\n".join([
        "https://web.pcc.gov.tw/tps/QueryTender/query/searchTenderDetail?pkPmsMain=NzE0MDQ4ODk",
        "https://web.pcc.gov.tw/tps/QueryTender/query/searchTenderDetail?pkPmsMain=NzE0MDM5MDc",
        "https://web.pcc.gov.tw/tps/QueryTender/query/searchTenderDetail?pkPmsMain=NzE0MDMzNDg",
        "https://web.pcc.gov.tw/tps/QueryTender/query/searchTenderDetail?pkPmsMain=NzE0MDA4MjE",
    ]),
    height=120,
)
manual_btn = st.button("抓取貼上的官方公告", use_container_width=True)

if search:
    if start_date > end_date:
        st.error("起始日期不可晚於結束日期")
    else:
        with st.spinner("搜尋公告清單中…"):
            raw = search_records(text(keyword), start_date, end_date, int(max_pages), int(max_days))
        # Deduplicate by procurement unit + job number; retain latest notice in the date window.
        grouped = {}
        for r in raw:
            unit, job = text(r.get("unit_id")), text(r.get("job_number"))
            if job_filter and job_filter.lower() not in job.lower():
                continue
            t = record_type(r)
            if kind == "招標公告" and not ("招標" in t or "更正" in t) :
                continue
            if kind == "決標公告" and ("決標" not in t or "無法決標" in t):
                continue
            if kind == "無法決標" and "無法決標" not in t:
                continue
            key = (unit, job) if unit and job else (unit, job, record_date(r), t)
            grouped.setdefault(key, []).append(r)
        rows = []
        for key, items in grouped.items():
            r = max(items, key=lambda x: re.sub(r"\D", "", record_date(x)))
            brief = r.get("brief") if isinstance(r.get("brief"), dict) else {}
            rows.append({
                "案名": record_title(r), "標案案號": text(r.get("job_number")),
                "招標機關": text(r.get("unit_name")), "機關代碼": text(r.get("unit_id")),
                "公告日期": record_date(r), "類型": record_type(r),
                "聯絡資訊": EMPTY["聯絡資訊"], "預算": EMPTY["預算"],
                "投標期限": EMPTY["投標期限"], "開標時間": EMPTY["開標時間"],
                "公告連結": text(r.get("source_url") or (r.get("detail") or {}).get("url") if isinstance(r.get("detail"), dict) else r.get("source_url")),
                "抓取狀態": "等待抓取",
            })
        st.session_state["tender_rows"] = rows
        if not rows:
            st.warning("沒有符合條件的公告。")
        else:
            progress = st.progress(0, text=f"自動抓取完整明細：0/{len(rows)}")
            results = [None] * len(rows)
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                futures = {pool.submit(enrich_one, dict(row)): i for i, row in enumerate(rows)}
                done = 0
                for future in as_completed(futures):
                    i = futures[future]
                    try:
                        results[i] = future.result()
                    except Exception as e:
                        results[i] = {**rows[i], "抓取狀態": f"抓取錯誤：{type(e).__name__}"}
                    done += 1
                    progress.progress(done / len(rows), text=f"自動抓取完整明細：{done}/{len(rows)}")
            progress.empty()
            st.session_state["tender_rows"] = results

if manual_btn:
    urls = [x.strip() for x in manual_urls.splitlines() if x.strip()]
    rows = []
    for url in urls:
        if not url.startswith("https://web.pcc.gov.tw/") or not extract_pk(url):
            rows.append({"案名": "", "公告連結": url, **EMPTY, "抓取狀態": "網址格式不符"})
            continue
        fields, error = parse_official_page(url)
        rows.append({"案名": "", "公告連結": url, **fields, "抓取狀態": error or "完成（官方頁面）"})
    st.session_state["tender_rows"] = rows

if "tender_rows" in st.session_state:
    result_df = pd.DataFrame(st.session_state["tender_rows"])
    st.divider()
    st.subheader(f"搜尋結果：{len(result_df)} 筆")
    st.dataframe(result_df, use_container_width=True, hide_index=True, column_config={"公告連結": st.column_config.LinkColumn("公告連結")})
    st.download_button("下載 Excel", data=to_excel(result_df), file_name=f"政府採購標案_{datetime.now():%Y%m%d_%H%M}.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
