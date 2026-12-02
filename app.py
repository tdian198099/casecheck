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

TYPE_OPTIONS = ["招標公告", "更正公告", "公開徵求", "決標公告", "無法決標"]
TENDER_STAGE_KEYWORDS = ("招標", "更正")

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

def select_matching_record(records: list, target_date_raw: str = "", target_type: str = "") -> dict:
    """從多筆歷程公告中挑選最符合目標日期與類型的那一筆，若無則取最新一筆"""
    if not records:
        return {}
    for rec in reversed(records):
        r_date = str(rec.get("date", "")).strip()
        r_type = str(rec.get("brief", {}).get("type", "")).strip()
        if target_date_raw and r_date == target_date_raw:
            if not target_type or target_type == r_type:
                return rec
    for rec in reversed(records):
        r_date = str(rec.get("date", "")).strip()
        if target_date_raw and r_date == target_date_raw:
            return rec
    return records[-1] if isinstance(records[-1], dict) else {}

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
    """精準對應公告內的「預算金額」、「截止投標」、「開標時間」與聯絡資訊"""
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

        # 聯絡資訊
        if any(x in last_seg for x in ["聯絡人", "聯絡電話", "電子郵件", "承辦人", "傳真"]) and "是否" not in last_seg:
            entry = f"{last_seg}: {val}"
            if entry not in contact_items:
                contact_items.append(entry)

        # 預算金額（排除「預算金額是否公開」等布林欄位）
        if last_seg == "預算金額" and not budget:
            budget = val
        elif "預算金額" in last_seg and "是否" not in last_seg and not budget:
            budget = val
        elif any(x in last_seg for x in ["採購金額", "決標金額", "底價"]) and "是否" not in last_seg and not fallback_budget:
            fallback_budget = f"{last_seg}：{val}"

        # 投標期限（對應公告「截止投標」）
        if last_seg == "截止投標" and not deadline:
            deadline = val
        elif "截止投標" in last_seg and "是否" not in last_seg and not deadline:
            deadline = val

        # 開標時間（對應公告「開標時間」）
        if last_seg == "開標時間" and not open_time:
            open_time = val
        elif "開標時間" in last_seg and "是否" not in last_seg and not open_time:
            open_time = val

        if "標案案號" in last_seg and not extra_job_no:
            extra_job_no = val

        if last_seg == "url" and val.startswith("http") and not pcc_url:
            pcc_url = val

    final_budget = budget if budget else (fallback_budget if fallback_budget else "未公開 / 詳見公告")

    return {
        "聯絡資訊": " | ".join(contact_items) if contact_items else "詳見原公告",
        "預算": final_budget,
        "投標期限": deadline if deadline else "未提供",
        "開標時間": open_time if open_time else "未提供",
        "detail_job_no": extra_job_no,
        "採購網連結": pcc_url,
    }

def matches_selected_types(r_type: str, selected_types: list) -> bool:
    """檢查公告類型是否符合多選條件（未選任何類型時視為全部）"""
    if not selected_types:
        return True
    return any(t in r_type for t in selected_types)

def is_tender_or_amendment_stage(r_type: str) -> bool:
    """判斷該公告是否屬於招標或更正階段"""
    return any(kw in r_type for kw in TENDER_STAGE_KEYWORDS)

def search_tenders(
    keyword: str,
    job_no: str,
    selected_types: list,
    include_stage_history: bool,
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
    want_tender_or_amend = any(t in ("招標公告", "更正公告") for t in selected_types)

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

        type_matched = matches_selected_types(r_type, selected_types)
        stage_matched = False

        # 若勾選「日期區間內有異動且本身屬於招標／更正階段」，且當前單筆類型未直接命中，則查歷程確認
        if not type_matched and include_stage_history and want_tender_or_amend and r_unit_id and combined_job_no:
            hist_records = fetch_tender_records(r_unit_id, combined_job_no)
            if any(is_tender_or_amend_stage(str(h.get("brief", {}).get("type", ""))) for h in hist_records):
                stage_matched = True

        if not (type_matched or stage_matched):
            continue

        display_type = r_type if type_matched or not stage_matched else f"{r_type}（含招標/更正歷程）"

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
    """針對指定列呼叫 /api/tender 補齊該次公告的聯絡資訊、預算、投標期限與開標時間"""
    updated = df.copy()
    total = len(indices)
    progress = st.progress(0, text="正在補抓單筆標案明細...")

    for i, idx in enumerate(indices, start=1):
        row = updated.loc[idx]
        records = fetch_tender_records(
            str(row.get("機關代碼", "")),
            str(row.get("標案案號", ""))
        )
        matched_rec = select_matching_record(
            records,
            target_date_raw=str(row.get("原始日期", "")),
            target_type=str(row.get("原始類型", ""))
        )
        detail = matched_rec.get("detail", {}) if isinstance(matched_rec, dict) else {}
        if detail:
            extra = extract_detail_fields(detail)
            updated.at[idx, "聯絡資訊"] = extra["聯絡資訊"]
            updated.at[idx, "預算"] = extra["預算"]
            updated.at[idx, "投標期限"] = extra["投標期限"]
            updated.at[idx, "開標時間"] = extra["開標時間"]
            if extra["採購網連結"].startswith("http"):
                updated.at[idx, "公告連結"] = extra["採購網連結"]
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
    col1, col2, col3 = st.columns([2, 1.5, 2])
    with col1:
        kw_input = st.text_input("標案名稱關鍵字（部分字串）", placeholder="例如：資訊系統、清潔、工程...")
    with col2:
        job_input = st.text_input("標案案號（部分或完整）", placeholder="例如：115A001 或 PD15907L226")
    with col3:
        selected_types = st.multiselect(
            "公告類型（可多選；留空＝全部）",
            TYPE_OPTIONS,
            default=["招標公告", "更正公告"]
        )

    col4, col5, col6 = st.columns([1.5, 1.5, 1])
    with col4:
        start_d = st.date_input("公告起始日期", value=datetime.now() - timedelta(days=14))
    with col5:
        end_d = st.date_input("公告結束日期", value=datetime.now())
    with col6:
        max_pages = st.number_input("關鍵字最大翻頁數", min_value=5, max_value=100, value=25, step=5)

    include_stage_history = st.checkbox(
        "日期區間內有異動，且該案本身屬於「招標／更正」階段也一併納入（避免漏掉近期異動但原招標日較早的案件）",
        value=True
    )

    submitted = st.form_submit_button("🔍 開始搜尋採購網公告", type="primary", use_container_width=True)

if submitted:
    if start_d > end_d:
        st.error("❌ 起始日期不能晚於結束日期！")
    else:
        with st.spinner("正在向政府採購資料庫抓取資料，請稍候..."):
            df_result, raw_count, hit_limit = search_tenders(
                kw_input,
                job_input,
                selected_types,
                include_stage_history,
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
        st.info("查無符合條件的標案。建議：1) 放寬日期區間 2) 清空或調整公告類型多選 3) 確認上方「最新公告日期」是否已包含目標日期。")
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
