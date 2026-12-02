import streamlit as st
import requests
import pandas as pd
from datetime import datetime, timedelta
from io import BytesIO
import time

# ==========================================
# 1. 頁面基本設定與密碼驗證
# ==========================================
st.set_page_config(page_title="政府採購標案搜尋系統", page_icon="🏛️", layout="wide")

def check_password():
    """檢查使用者輸入的密碼是否與 Streamlit Secrets 中的設定相符"""
    if st.session_state.get("password_correct", False):
        return True

    st.title("🔒 系統登入")
    st.markdown("請輸入存取密碼以使用政府採購標案查詢系統。")
    
    password = st.text_input("密碼", type="password", key="password_input")
    if st.button("登入", type="primary"):
        # 從 Streamlit Secrets 讀取設定的密碼（若本機測試未設定則預設為 1234）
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
# 2. API 抓取與資料解析函式
# ==========================================
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json"
}

@st.cache_data(ttl=3600)
def get_db_info():
    """使用 /api/getinfo 取得資料庫最新狀態"""
    try:
        resp = requests.get("https://pcc-api.openfun.app/api/getinfo", headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None

def extract_detail_fields(detail: dict) -> dict:
    """從標案的 detail 字典中模糊匹配擷取聯絡資訊、預算、期限、開標時間與採購網原網址"""
    contact_parts = []
    budget = "未公開 / 詳見公告"
    deadline = "未提供"
    open_time = "未提供"
    pcc_url = ""

    for k, v in detail.items():
        if not isinstance(v, str):
            continue
        if any(x in k for x in ["聯絡人", "聯絡電話", "電子郵件"]):
            contact_parts.append(f"{k.split(':')[-1]}: {v}")
        elif "預算金額" in k and budget == "未公開 / 詳見公告":
            budget = v
        elif "截止投標" in k:
            deadline = v
        elif "開標時間" in k:
            open_time = v
        elif k == "url":
            pcc_url = v

    return {
        "聯絡資訊": " | ".join(contact_parts) if contact_parts else "詳見原公告",
        "預算": budget,
        "投標期限": deadline,
        "開標時間": open_time,
        "採購網連結": pcc_url
    }

def search_tenders(keyword: str, job_no: str, tender_type: str, start_date: datetime, end_date: datetime):
    """結合關鍵字與日期區間查詢標案"""
    results = []
    start_int = int(start_date.strftime("%Y%m%d"))
    end_int = int(end_date.strftime("%Y%m%d"))

    # 策略 A：若有輸入標案名稱關鍵字，直接用 searchbytitle 搜尋並過濾日期與案號
    if keyword.strip():
        page = 1
        while page <= 5:  # 最多抓前5頁避免觸發 API 頻率限制
            url = f"https://pcc-api.openfun.app/api/searchbytitle?query={requests.utils.quote(keyword.strip())}&page={page}"
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code != 200:
                break
            data = resp.json()
            records = data.get("records", [])
            if not records:
                break

            for rec in records:
                rec_date = int(rec.get("date", 0))
                if rec_date < start_int:
                    # 因為 API 預設依日期新到舊排序，若已早於起始日即可提前結束
                    page = 999
                    break
                if start_int <= rec_date <= end_int:
                    results.append(rec)

            if page >= data.get("total_pages", 1):
                break
            page += 1
            time.sleep(0.3)

    # 策略 B：若未輸入關鍵字（例如只查案號或特定日期區間），逐日抓取 listbydate
    else:
        delta = (end_date - start_date).days
        if delta > 14:
            st.warning("⚠️ 未輸入標案名稱關鍵字時，為避免請求過多遭 API 阻擋，日期區間上限為 14 天，系統已自動調整為結束日前 14 天。")
            start_date = end_date - timedelta(days=14)

        curr = start_date
        while curr <= end_date:
            d_str = curr.strftime("%Y%m%d")
            url = f"https://pcc-api.openfun.app/api/listbydate?date={d_str}"
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code == 200:
                results.extend(resp.json().get("records", []))
            curr += timedelta(days=1)
            time.sleep(0.3)

    # 整理並過濾：案號、公告類型
    parsed_rows = []
    for rec in results:
        brief = rec.get("brief", {})
        detail = rec.get("detail", {})
        r_title = brief.get("title", "")
        r_type = brief.get("type", "")
        r_job_no = rec.get("job_number", "")
        r_unit_id = rec.get("unit_id", "")
        r_unit_name = rec.get("unit_name", "")
        r_date_raw = str(rec.get("date", ""))
        r_date_fmt = f"{r_date_raw[:4]}-{r_date_raw[4:6]}-{r_date_raw[6:]}" if len(r_date_raw) == 8 else r_date_raw

        # 過濾案號
        if job_no.strip() and job_no.strip().lower() not in r_job_no.lower():
            continue

        # 過濾類型
        if tender_type != "全部":
            if tender_type not in r_type:
                continue

        extra = extract_detail_fields(detail)
        # 若 detail 內沒有直接附帶 url，則組合第三方檢視頁或採購網查詢網址
        fallback_url = f"https://openfunltd.github.io/pcc-viewer/tender.html?unit_id={r_unit_id}&job_number={r_job_no}"
        final_url = extra["採購網連結"] if extra["採購網連結"].startswith("http") else fallback_url

        parsed_rows.append({
            "選取": False,
            "案名": r_title,
            "標案案號": r_job_no,
            "招標機關": r_unit_name,
            "類型": r_type,
            "聯絡資訊": extra["聯絡資訊"],
            "預算": extra["預算"],
            "公告時間": r_date_fmt,
            "投標期限": extra["投標期限"],
            "開標時間": extra["開標時間"],
            "公告連結": final_url
        })

    return pd.DataFrame(parsed_rows)

def to_excel_bytes(df: pd.DataFrame) -> bytes:
    """將 DataFrame 轉為 Excel 檔案二進位資料"""
    output = BytesIO()
    export_df = df.drop(columns=["選取"], errors="ignore")
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="標案清單")
    return output.getvalue()

# ==========================================
# 3. 網頁主畫面與搜尋介面
# ==========================================
st.title("🏛️ 政府採購網標案搜尋與匯出系統")

# 顯示 API 資料庫狀態 (/api/getinfo)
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
        job_input = st.text_input("標案案號（部分或完整）", placeholder="例如：115A001")
    with col3:
        type_input = st.selectbox(
            "公告類型",
            ["全部", "招標公告", "公開徵求", "決標公告", "無法決標"]
        )

    col4, col5 = st.columns(2)
    with col4:
        start_d = st.date_input("公告起始日期", value=datetime.now() - timedelta(days=7))
    with col5:
        end_d = st.date_input("公告結束日期", value=datetime.now())

    submitted = st.form_submit_button("🔍 開始搜尋採購網公告", type="primary", use_container_width=True)

if submitted:
    if start_d > end_d:
        st.error("❌ 起始日期不能晚於結束日期！")
    else:
        with st.spinner("正在向政府採購資料庫抓取資料，請稍候..."):
            df_result = search_tenders(kw_input, job_input, type_input, start_d, end_d)
            st.session_state["search_df"] = df_result

# ==========================================
# 4. 搜尋結果列表與勾選匯出 Excel
# ==========================================
if "search_df" in st.session_state:
    df = st.session_state["search_df"]
    st.divider()
    st.subheader(f"📋 搜尋結果（共 {len(df)} 筆）")

    if df.empty:
        st.info("查無符合條件的標案，請嘗試放寬關鍵字或調整日期區間。")
    else:
        # 全選 / 取消全選按鈕
        col_btn1, col_btn2, _ = st.columns([1, 1, 6])
        if col_btn1.button("✅ 全選"):
            st.session_state["search_df"]["選取"] = True
            st.rerun()
        if col_btn2.button("⬜ 取消全選"):
            st.session_state["search_df"]["選取"] = False
            st.rerun()

        # 使用 data_editor 呈現可勾選、且案名可直接點擊超連結的表格
        edited_df = st.data_editor(
            df,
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

        # 篩選出使用者勾選的資料
        selected_rows = edited_df[edited_df["選取"] == True]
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
