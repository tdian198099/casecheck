from datetime import date, datetime
from io import BytesIO
import pandas as pd
import requests
from bs4 import BeautifulSoup
import streamlit as st

st.set_page_config(page_title="政府採購網公告查詢", layout="wide")


def check_password() -> bool:
    """從 Streamlit Secrets 讀取 ACCESS_PASSWORD 進行驗證"""
    expected_password = st.secrets.get("ACCESS_PASSWORD", "pcc2026")

    if st.session_state.get("authenticated"):
        return True

    st.title("系統密碼驗證")
    st.caption("請輸入存取密碼以使用政府採購網公告查詢功能。")

    with st.form("login_form"):
        pwd = st.text_input("存取密碼", type="password")
        submitted = st.form_submit_button("進入系統")
        if submitted:
            if pwd == expected_password:
                st.session_state["authenticated"] = True
                st.rerun()
            else:
                st.error("密碼錯誤，請重新輸入。")

    return False


def get_mock_data() -> list[dict]:
    """測試用假資料，方便快速驗證篩選、連結與 Excel 匯出"""
    return [
        {
            "勾選": False,
            "標案案號": "115-001",
            "案名": "115年度資訊系統委外維護與資安強化案",
            "類型": "招標公告",
            "聯絡資訊": "資訊室 王小姐 / 07-1234567#101",
            "預算": "12,500,000 元",
            "公告時間": "2026-12-01 09:00",
            "投標期限": "2026-12-15 17:00",
            "開標時間": "2026-12-16 10:00",
            "公告網址": "https://web.pcc.gov.tw/",
        },
        {
            "勾選": False,
            "標案案號": "115-002",
            "案名": "智慧路燈節能改善工程委託規劃設計案",
            "類型": "公開徵求",
            "聯絡資訊": "工務處 陳先生 / 07-7654321#205",
            "預算": "3,800,000 元",
            "公告時間": "2026-12-02 10:30",
            "投標期限": "2026-12-12 17:00",
            "開標時間": "無",
            "公告網址": "https://web.pcc.gov.tw/",
        },
        {
            "勾選": False,
            "標案案號": "115-003",
            "案名": "辦公OA設備及電腦周邊採購案",
            "類型": "決標公告",
            "聯絡資訊": "行政處 林專員 / 07-5558899#302",
            "預算": "1,950,000 元",
            "公告時間": "2026-11-28 14:00",
            "投標期限": "已截止",
            "開標時間": "2026-11-25 14:30",
            "公告網址": "https://web.pcc.gov.tw/",
        },
    ]


def fetch_pcc_tenders(
    keyword: str,
    title_part: str,
    tender_no: str,
    tender_type: str,
    start_date: date | None,
    end_date: date | None,
    use_mock: bool,
) -> list[dict]:
    """抓取政府採購網公告（需依實際查詢端點與 HTML 結構微調）"""
    if use_mock:
        rows = get_mock_data()
    else:
        url = "https://web.pcc.gov.tw/prkms/tender/common/bulletion/indexBulletion"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        }
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")
        rows = []
        for tr in soup.select("table tr")[1:]:
            cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(cols) < 4:
                continue
            link_tag = tr.find_all("td")[1].find("a") if len(tr.find_all("td")) > 1 else None
            href = link_tag.get("href", "https://web.pcc.gov.tw/") if link_tag else "https://web.pcc.gov.tw/"
            full_url = href if href.startswith("http") else f"https://web.pcc.gov.tw{href}"

            rows.append(
                {
                    "勾選": False,
                    "標案案號": cols[0],
                    "案名": cols[1],
                    "類型": "招標公告" if tender_type == "全部" else tender_type,
                    "聯絡資訊": "詳見公告頁面",
                    "預算": "詳見公告頁面",
                    "公告時間": cols[2] if len(cols) > 2 else "-",
                    "投標期限": cols[3] if len(cols) > 3 else "-",
                    "開標時間": "-",
                    "公告網址": full_url,
                }
            )

    filtered = []
    for item in rows:
        if keyword and keyword not in item["案名"] and keyword not in item["聯絡資訊"]:
            continue
        if title_part and title_part not in item["案名"]:
            continue
        if tender_no and tender_no not in item["標案案號"]:
            continue
        if tender_type != "全部" and item["類型"] != tender_type:
            continue

        ann_date_str = item["公告時間"][:10]
        try:
            ann_date = datetime.strptime(ann_date_str, "%Y-%m-%d").date()
            if start_date and ann_date < start_date:
                continue
            if end_date and ann_date > end_date:
                continue
        except ValueError:
            pass

        filtered.append(item)

    return filtered


def to_excel_bytes(selected_rows: list[dict]) -> bytes:
    """將勾選的資料轉成 Excel 位元組"""
    export_cols = [
        "標案案號",
        "案名",
        "類型",
        "聯絡資訊",
        "預算",
        "公告時間",
        "投標期限",
        "開標時間",
        "公告網址",
    ]
    df_export = pd.DataFrame(selected_rows)[export_cols]
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df_export.to_excel(writer, index=False, sheet_name="採購公告")
    return output.getvalue()


if not check_password():
    st.stop()

st.title("政府採購網公告查詢系統")
st.caption("支援條件篩選、點擊連結前往公告頁面、勾選並匯出 Excel")

with st.sidebar:
    st.header("抓取設定")
    use_mock = st.checkbox("使用測試假資料（建議先勾選測試）", value=True)
    if st.button("登出系統"):
        st.session_state["authenticated"] = False
        st.rerun()

with st.form("search_form"):
    col1, col2, col3 = st.columns(3)
    with col1:
        keyword = st.text_input("關鍵字", placeholder="例如：資安、系統、工程")
    with col2:
        title_part = st.text_input("標案名稱部分字串", placeholder="例如：委外維護")
    with col3:
        tender_no = st.text_input("標案案號", placeholder="例如：115-001")

    col4, col5, col6 = st.columns(3)
    with col4:
        tender_type = st.selectbox(
            "公告類型",
            ["全部", "招標公告", "公開徵求", "決標公告", "無法決標"],
        )
    with col5:
        start_date = st.date_input("公告日期（起）", value=None)
    with col6:
        end_date = st.date_input("公告日期（迄）", value=None)

    search_submitted = st.form_submit_button("抓取並搜尋公告", type="primary")

if search_submitted:
    try:
        with st.spinner("正在抓取並篩選公告..."):
            results = fetch_pcc_tenders(
                keyword=keyword.strip(),
                title_part=title_part.strip(),
                tender_no=tender_no.strip(),
                tender_type=tender_type,
                start_date=start_date,
                end_date=end_date,
                use_mock=use_mock,
            )
        st.session_state["search_results"] = results
    except Exception as e:
        st.error(f"抓取失敗：{e}")

results = st.session_state.get("search_results", [])

if results:
    st.subheader(f"查詢結果（共 {len(results)} 筆）")
    st.info("提示：勾選左側「勾選」欄位後，下方會出現「下載 Excel」按鈕；「公告網址」可複製或點擊開啟。")

    df = pd.DataFrame(results)
    edited_df = st.data_editor(
        df,
        hide_index=True,
        use_container_width=True,
        disabled=[
            "標案案號",
            "案名",
            "類型",
            "聯絡資訊",
            "預算",
            "公告時間",
            "投標期限",
            "開標時間",
            "公告網址",
        ],
        column_config={
            "勾選": st.column_config.CheckboxColumn("勾選", default=False),
            "公告網址": st.column_config.LinkColumn("公告網址", display_text="前往公告"),
        },
    )

    selected_rows = edited_df[edited_df["勾選"] == True].to_dict("records")
    if selected_rows:
        excel_data = to_excel_bytes(selected_rows)
        file_name = f"政府採購網公告_{date.today().isoformat()}.xlsx"
        st.download_button(
            label=f"匯出勾選項目為 Excel（{len(selected_rows)} 筆）",
            data=excel_data,
            file_name=file_name,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
        )
    else:
        st.caption("尚未勾選任何案件。")
else:
    st.info("請設定查詢條件後點擊「抓取並搜尋公告」。")