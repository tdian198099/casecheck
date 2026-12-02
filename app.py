import streamlit as st
import requests
import pandas as pd
from datetime import datetime, timedelta
from io import BytesIO
import time

st.set_page_config(page_title="政府採購標案搜尋系統", page_icon="🏛️", layout="wide")

# ==========================================
# 1. 登入驗證（支援直接按 Enter 送出）
# ==========================================
def check_password():
    if st.session_state.get("password_correct", False):
        return True

    st.title("🔒 系統登入")
    st.markdown("請輸入存取密碼以使用政府採購標案查詢系統。")

    with st.form("login_form"):
        password = st.text_input("密碼", type="password")
        submitted = st.form_submit_button("登入", type="primary")
        if submitted:
            correct_password = st.secrets.get("APP_PASSWORD", "1234")
            if password == correct_password:
                st.session_state["password_correct"] = True
                st.rerun()
            else:
                st.error("❌ 密碼錯誤，請重新輸入。")
    return False

if not check_password():
    st.stop()

# ==========================================
# 2. API 抓取與精準欄位解析
# ==========================================
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json"
}

TENDER_STAGE_KEYWORDS = ("招標", "更正")

EMPTY_CONTACT = "詳見原公告"
EMPTY_BUDGET = "未公開 / 詳見公告"
EMPTY_DEADLINE = "未提供"
EMPTY_OPEN_TIME = "未提供"

@st.cache_data(ttl=1800)
def get_db_info():
    try:
        resp = requests.get("https://pcc-api.openfun.app/api/getinfo", headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_tender_records(unit_id: str, job_number: str) -> list:
    """呼叫單筆標案 API，回傳該標案所有公告紀錄清單"""
    if not unit_id or not job_number:
        return []
    url = (
        f"https://pcc-api.openfun.app/api/tender"
        f"?unit_id={requests.utils.quote(unit_id)}&job_number={requests.utils.quote(job_number)}"
    )
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                records = data.get("records", [])
                if isinstance(records, list) and records:
                    return records
                if isinstance(data.get("detail"), dict):
                    return [data]
    except Exception:
        pass
    return []

def _flatten_detail(obj, prefix="", out=None):
    """將可能含巢狀的 detail 攤平成 {完整路徑: 值} 字典"""
    if out is None:
        out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            new_key = f"{prefix}:{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                _flatten_detail(v, new_key, out)
            elif v is not None and str(v).strip() != "":
                out[new_key] = str(v).strip()
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            new_key = f"{prefix}[{idx}]" if prefix else f"[{idx}]"
            if isinstance(item, (dict, list)):
                _flatten_detail(item, new_key, out)
            elif item is not None and str(item).strip() != "":
                out[new_key] = str(item).strip()
    return out

def extract_detail_fields(detail: dict) -> dict:
    """精準擷取聯絡資訊、預算金額、截止投標、開標時間與連結"""
    flat = _flatten_detail(detail)

    contact_items = []
    budget = ""
    fallback_budget = ""
    deadline = ""
    open_time = ""
    extra_job_no = ""
    pcc_url = ""

    for full_key, val in flat.items():
        last_seg = full_key.split(":")[-1].split("[")[0].strip()

        # 聯絡資訊（涵蓋聯絡人、承辦人、聯絡電話、電子郵件、傳真等）
        if any(x in last_seg for x in ["聯絡人", "聯絡電話", "電子郵件", "承辦人", "承辦", "電話", "信箱", "傳真"]) and "是否" not in last_seg:
            entry = f"{last_seg}: {val}"
            if entry not in contact_items:
                contact_items.append(entry)

        # 預算金額（排除「預算金額是否公開」等布林欄位）
        if last_seg == "預算金額" and not budget:
            budget = val
        elif "預算金額" in last_seg and "是否" not in last_seg and not budget:
            budget = val
        elif any(x in last_seg for x in ["採購金額", "決標金額", "底價", "預算"]) and "是否" not in last_seg and not fallback_budget:
            fallback_budget = f"{last_seg}：{val}"

        # 投標期限（對應公告「截止投標」或相關截標欄位）
        if last_seg == "截止投標" and not deadline:
            deadline = val
        elif any(x in last_seg for x in ["截止投標", "截止收件", "截標"]) and "是否" not in last_seg and not deadline:
            deadline = val

        # 開標時間（對應公告「開標時間」或「開標日期」）
        if last_seg == "開標時間" and not open_time:
            open_time = val
        elif any(x in last_seg for x in ["開標時間", "開標日期"]) and "是否" not in last_seg and not open_time:
            open_time = val

        if "標案案號" in last_seg and not extra_job_no:
            extra_job_no = val

        if last_seg == "url" and val.startswith("http") and not pcc_url:
            pcc_url = val

    final_budget = budget if budget else (fallback_budget if fallback_budget else EMPTY_BUDGET)

    return {
        "聯絡資訊": " | ".join(contact_items) if contact_items else EMPTY_CONTACT,
        "預算": final_budget,
        "投標期限": deadline if deadline else EMPTY_DEADLINE,
        "開標時間": open_time if open_time else EMPTY_OPEN_TIME,
        "detail_job_no": extra_job_no,
        "採購網連結": pcc_url,
    }

def build_enriched_fields_from_records(records: list, target_date_raw: str = "", target_type: str = "") -> dict:
    """
    從歷程紀錄中取得目標公告，並在「聯絡資訊、預算、投標期限、開標時間」缺漏時，
    從最後一次招標／開標或較新紀錄往回補齊，同時保留「無法決標」等顯示類型。
    """
    if not records:
        return {}

    # 找出目標紀錄（優先比對日期與類型，其次比對日期，最後取最新一筆）
    primary_rec = None
    for rec in reversed(records):
        r_date = str(rec.get("date", "")).strip()
        r_type = str(rec.get("brief", {}).get("type", "")).strip()
        if target_date_raw and r_date == target_date_raw and (not target_type or target_type == r_type):
            primary_rec = rec
            break
    if primary_rec is None and target_date_raw:
        for rec in reversed(records):
            if str(rec.get("date", "")).strip() == target_date_raw:
                primary_rec = rec
                break
    if primary_rec is None:
        primary_rec = records[-1]

    primary_type = str(primary_rec.get("brief", {}).get("type", "")).strip()
    display_type = "無法決標" if "無法決標" in primary_type else (primary_type or target_type)

    primary_extracted = extract_detail_fields(primary_rec.get("detail", {}) if isinstance(primary_rec.get("detail"), dict) else {})

    # 依序從目標紀錄往回、再看所有紀錄中屬於招標/開標階段的紀錄，補齊缺漏欄位
    ordered_candidates = []
    primary_idx = records.index(primary_rec) if primary_rec in records else len(records) - 1
    for i in range(primary_idx, -1, -1):
        ordered_candidates.append(records[i])
    for i in range(len(records) - 1, primary_idx, -1):
        ordered_candidates.append(records[i])

    merged = {
        "聯絡資訊": primary_extracted["聯絡資訊"],
        "預算": primary_extracted["預算"],
        "投標期限": primary_extracted["投標期限"],
        "開標時間": primary_extracted["開標時間"],
        "採購網連結": primary_extracted["採購網連結"],
        "類型": display_type,
    }

    for cand in ordered_candidates:
        c_detail = cand.get("detail", {}) if isinstance(cand.get("detail"), dict) else {}
        c_ext = extract_detail_fields(c_detail)

        if merged["聯絡資訊"] == EMPTY_CONTACT and c_ext["聯絡資訊"] != EMPTY_CONTACT:
            merged["聯絡資訊"] = c_ext["聯絡資訊"]
        if merged["預算"] == EMPTY_BUDGET and c_ext["預算"] != EMPTY_BUDGET:
            merged["預算"] = c_ext["預算"]
        if merged["投標期限"] == EMPTY_DEADLINE and c_ext["投標期限"] != EMPTY_DEADLINE:
            merged["投標期限"] = c_ext["投標期限"]
        if merged["開標時間"] == EMPTY_OPEN_TIME and c_ext["開標時間"] != EMPTY_OPEN_TIME:
            merged["開標時間"] = c_ext["開標時間"]

        # 若主要紀錄沒有有效連結，補上該次紀錄連結
        if not merged["採購網連結"] and c_ext["採購網連結"].startswith("http"):
            merged["採購網連結"] = c_ext["採購網連結"]

        if (
            merged["聯絡資訊"] != EMPTY_CONTACT
            and merged["預算"] != EMPTY_BUDGET
            and merged["投標期限"] != EMPTY_DEADLINE
            and merged["開標時間"] != EMPTY_OPEN_TIME
        ):
            break

    return merged

def matches_tender_type(r_type: str, tender_type: str) -> bool:
    """選擇「招標公告」時自動包含招標公告與更正公告"""
    if tender_type == "全部":
        return True
    if tender_type == "招標公告":
        return any(kw in r_type for kw in TENDER_STAGE_KEYWORDS)
    return tender_type in r_type

def search_tenders(
    keyword: str,
    job_no: str,
    tender_type: str,
    start_date: datetime,
    end_date: datetime,
    max_pages: int = 25
):
    raw_records = []
    hit_page_limit = False
    start_int = int(start_date.strftime("%Y%m%d"))
    end_int = int(end_date.strftime("%Y%m%d"))

    if keyword.strip():
        page = 1
        while page <= max_pages:
            url = f"https://pcc-api.openfun.app/api/searchbytitle?query={requests.utils.quote(keyword.strip())}&page={page}"
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code != 200:
                break
            data = resp.json()
            records = data.get("records", [])
            if not records:
                break

            for rec in records:
                rec_date_str = str(rec.get("date", "")).strip()
                if rec_date_str.isdigit():
                    rec_date = int(rec_date_str)
                    if start_int <= rec_date <= end_int:
                        raw_records.append(rec)
                else:
                    raw_records.append(rec)

            total_pages = data.get("total_pages", 1)
            if page >= total_pages:
                break
            if page == max_pages and total_pages > max_pages:
                hit_page_limit = True
            page += 1
            time.sleep(0.25)
    else:
        delta = (end_date - start_date).days
        if delta > 21:
            st.warning("⚠️ 未輸入標案名稱關鍵字時，單次最多查詢 21 天，已自動從結束日往前推算 21 天。")
            start_date = end_date - timedelta(days=21)

        curr = start_date
        while curr <= end_date:
            d_str = curr.strftime("%Y%m%d")
            url = f"https://pcc-api.openfun.app/api/listbydate?date={d_str}"
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code == 200:
                raw_records.extend(resp.json().get("records", []))
            curr += timedelta(days=1)
            time.sleep(0.25)

    parsed_rows = []
    seen_keys = set()
    target_job = job_no.strip().lower()

    for rec in raw_records:
        brief = rec.get("brief", {})
        detail = rec.get("detail", {})
        r_title = brief.get("title", "")
        r_type = str(brief.get("type", "")).strip()
        r_job_no = str(rec.get("job_number", "")).strip()
        r_unit_id = str(rec.get("unit_id", "")).strip()
        r_unit_name = str(rec.get("unit_name", "")).strip()
        r_date_raw = str(rec.get("date", "")).strip()
        r_date_fmt = f"{r_date_raw[:4]}-{r_date_raw[4:6]}-{r_date_raw[6:]}" if len(r_date_raw) == 8 else r_date_raw

        extra = extract_detail_fields(detail)
        combined_job_no = r_job_no or extra["detail_job_no"]

        if target_job:
            match_main = target_job in r_job_no.lower()
            match_extra = target_job in extra["detail_job_no"].lower()
            if not (match_main or match_extra):
                continue

        type_matched = matches_tender_type(r_type, tender_type)

        # 選「招標公告」時，若單筆公告類型本身不是招標/更正，自動檢查該案歷程是否屬招標/更正階段
        if not type_matched and tender_type == "招標公告" and r_unit_id and combined_job_no:
            hist_records = fetch_tender_records(r_unit_id, combined_job_no)
            if any(any(kw in str(h.get("brief", {}).get("type", "")) for kw in TENDER_STAGE_KEYWORDS) for h in hist_records):
                type_matched = True

        if not type_matched:
            continue

        display_type = "無法決標" if "無法決標" in r_type else r_type

        dedup_key = (r_unit_id, combined_job_no, r_date_raw, r_title, display_type)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        fallback_url = f"https://openfunltd.github.io/pcc-viewer/tender.html?unit_id={r_unit_id}&job_number={combined_job_no}"
        final_url = extra["採購網連結"] if extra["採購網連結"].startswith("http") else fallback_url

        parsed_rows.append({
            "選取": False,
            "案名": r_title,
            "標案案號": combined_job_no,
            "招標機關": r_unit_name,
            "機關代碼": r_unit_id,
            "原始日期": r_date_raw,
            "原始類型": r_type,
            "類型": display_type,
            "聯絡資訊": extra["聯絡資訊"],
            "預算": extra["預算"],
            "公告時間": r_date_fmt,
            "投標期限": extra["投標期限"],
            "開標時間": extra["開標時間"],
            "公告連結": final_url
        })

    return pd.DataFrame(parsed_rows), len(raw_records), hit_page_limit

def enrich_rows_with_detail(df: pd.DataFrame, indices) -> pd.DataFrame:
    """針對指定列補齊聯絡資訊、預算、投標期限與開標時間，並維持最終公告類型顯示"""
    updated = df.copy()
    total = len(indices)
    progress = st.progress(0, text="正在補抓單筆標案明細...")

    for i, idx in enumerate(indices, start=1):
        row = updated.loc[idx]
        records = fetch_tender_records(
            str(row.get("機關代碼", "")),
            str(row.get("標案案號", ""))
        )
        merged = build_enriched_fields_from_records(
            records,
            target_date_raw=str(row.get("原始日期", "")),
            target_type=str(row.get("原始類型", ""))
        )
        if merged:
            updated.at[idx, "聯絡資訊"] = merged["聯絡資訊"]
            updated.at[idx, "預算"] = merged["預算"]
            updated.at[idx, "投標期限"] = merged["投標期限"]
            updated.at[idx, "開標時間"] = merged["開標時間"]
            if merged.get("類型"):
                updated.at[idx, "類型"] = merged["類型"]
            if merged.get("採購網連結", "").startswith("http"):
                updated.at[idx, "公告連結"] = merged["採購網連結"]
        progress.progress(i / total, text=f"正在補抓單筆標案明細（{i}/{total}）...")
        time.sleep(0.25)

    progress.empty()
    return updated

def to_excel_bytes(df: pd.DataFrame) -> bytes:
    output = BytesIO()
    export_df = df.drop(columns=["選取", "機關代碼", "原始日期", "原始類型"], errors="ignore")
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="標案清單")
    return output.getvalue()

# ==========================================
# 3. 網頁主畫面與搜尋介面
# ==========================================
st.title("🏛️ 政府採購網標案搜尋與匯出系統")

db_info = get_db_info()
if db_info:
    latest = str(db_info.get("最新資料時間", ""))
    total = db_info.get("公告數", "")
    st.caption(f"📡 資料來源：pcc-api.openfun.app ｜ 資料庫最新公告日期：**{latest}** ｜ 總收錄筆數：**{total:,}** 筆")

with st.form("search_form"):
    col1, col2, col3 = st.columns([2, 1.5, 1.5])
    with col1:
        kw_input = st.text_input("標案名稱關鍵字（部分字串）", placeholder="例如：資訊系統、清潔、工程...")
    with col2:
        job_input = st.text_input("標案案號（部分或完整）", placeholder="例如：115-051 或 HB16025P009")
    with col3:
        type_input = st.selectbox(
            "公告類型",
            ["全部", "招標公告", "公開徵求", "決標公告", "無法決標"],
            index=1
        )

    col4, col5, col6 = st.columns([1.5, 1.5, 1])
    with col4:
        start_d = st.date_input("公告起始日期", value=datetime.now() - timedelta(days=14))
    with col5:
        end_d = st.date_input("公告結束日期", value=datetime.now())
    with col6:
        max_pages = st.number_input("關鍵字最大翻頁數", min_value=5, max_value=100, value=25, step=5)

    submitted = st.form_submit_button("🔍 開始搜尋採購網公告", type="primary", use_container_width=True)

if submitted:
    if start_d > end_d:
        st.error("❌ 起始日期不能晚於結束日期！")
    else:
        with st.spinner("正在向政府採購資料庫抓取資料，請稍候..."):
            df_result, raw_count, hit_limit = search_tenders(
                kw_input,
                job_input,
                type_input,
                start_d,
                end_d,
                max_pages=int(max_pages)
            )
            st.session_state["search_df"] = df_result
            st.session_state["search_meta"] = (raw_count, hit_limit)

# ==========================================
# 4. 搜尋結果列表、補抓明細與勾選匯出 Excel
# ==========================================
if "search_df" in st.session_state:
    df = st.session_state["search_df"]
    raw_count, hit_limit = st.session_state.get("search_meta", (0, False))
    st.divider()
    st.subheader(f"📋 搜尋結果（符合條件 {len(df)} 筆／日期內初篩 {raw_count} 筆）")

    if hit_limit:
        st.warning("⚠️ 該關鍵字總頁數超過目前設定的「最大翻頁數」，若仍漏件可調高翻頁數或縮小日期區間。")

    if df.empty:
        st.info("查無符合條件的標案。建議：1) 放寬日期區間 2) 改選「全部」測試 3) 確認上方「最新公告日期」是否已包含目標日期。")
    else:
        col_btn1, col_btn2, _, _ = st.columns([1, 1.2, 2.3, 3.5])
        if col_btn1.button("✅ 全選"):
            st.session_state["search_df"]["選取"] = True
            st.rerun()
        if col_btn2.button("⬜ 取消全選"):
            st.session_state["search_df"]["選取"] = False
            st.rerun()

        hidden_cols = {"機關代碼", "原始日期", "原始類型"}
        display_cols = [c for c in df.columns if c not in hidden_cols]
        edited_df = st.data_editor(
            df[display_cols],
            column_config={
                "選取": st.column_config.CheckboxColumn("勾選", default=False, width="small"),
                "公告連結": st.column_config.LinkColumn(
                    "政府採購網連結",
                    display_text="🔗 開啟公告頁",
                    width="small"
                ),
                "案名": st.column_config.TextColumn("標案名稱", width="large"),
                "聯絡資訊": st.column_config.TextColumn("聯絡資訊", width="medium"),
            },
            disabled=["案名", "標案案號", "招標機關", "類型", "聯絡資訊", "預算", "公告時間", "投標期限", "開標時間", "公告連結"],
            hide_index=True,
            use_container_width=True
        )

        st.session_state["search_df"]["選取"] = edited_df["選取"].values
        selected_indices = edited_df.index[edited_df["選取"] == True].tolist()

        col_act1, col_act2 = st.columns([2, 2])
        with col_act1:
            if selected_indices and st.button(f"🔎 補抓已勾選 {len(selected_indices)} 筆完整明細", use_container_width=True):
                st.session_state["search_df"] = enrich_rows_with_detail(st.session_state["search_df"], selected_indices)
                st.rerun()
        with col_act2:
            top_n = min(len(df), 20)
            if top_n > 0 and st.button(f"⚡ 補抓前 {top_n} 筆完整明細", use_container_width=True):
                st.session_state["search_df"] = enrich_rows_with_detail(st.session_state["search_df"], list(range(top_n)))
                st.rerun()

        selected_rows = st.session_state["search_df"][st.session_state["search_df"]["選取"] == True]
        st.markdown(f"目前已勾選 **{len(selected_rows)}** 筆案件。")

        if len(selected_rows) > 0:
            excel_data = to_excel_bytes(selected_rows)
            file_name = f"政府採購標案匯出_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
            st.download_button(
                label=f"📥 匯出已勾選的 {len(selected_rows)} 筆案件為 Excel (.xlsx)",
                data=excel_data,
                file_name=file_name,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary"
            )

            with st.expander("🛠️ 除錯檢視：查看第一筆勾選案件的 /api/tender 原始資料"):
                first_row = selected_rows.iloc[0]
                raw_url = (
                    f"https://pcc-api.openfun.app/api/tender"
                    f"?unit_id={requests.utils.quote(str(first_row.get('機關代碼', '')))}"
                    f"&job_number={requests.utils.quote(str(first_row.get('標案案號', '')))}"
                )
                st.caption(f"API 網址：{raw_url}")
                try:
                    r = requests.get(raw_url, headers=HEADERS, timeout=12)
                    st.json(r.json())
                except Exception as e:
                    st.error(f"讀取原始 JSON 失敗：{e}")
