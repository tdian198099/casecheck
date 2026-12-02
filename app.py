import time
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

