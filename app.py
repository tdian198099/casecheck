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
    """彈性擷取聯絡資訊、預算金額、截止投標、開標時間與連結"""
    flat = _flatten_detail(detail)

    contact_items = []
    budget = ""
    fallback_budget = ""
    deadline = ""
    open_time = ""
    extra_job_no = ""
    pcc_url = ""

    for full_key, val in flat.items():
        # 取得最後一段欄位名稱，例如 "採購資料:預算金額" -> "預算金額"
        last_seg = full_key.split(":")[-1].split("[")[0].strip()

        # 聯絡資訊
        if any(x in last_seg for x in ["聯絡人", "聯絡電話", "電子郵件", "承辦人", "傳真"]) and "是否" not in last_seg:
            entry = f"{last_seg}: {val}"
            if entry not in contact_items:
                contact_items.append(entry)

        # 預算金額（排除「預算金額是否公開」等布林欄位）
        if "預算金額" in last_seg and "是否" not in last_seg and not budget:
            budget = val
        elif any(x in last_seg for x in ["採購金額", "決標金額", "底價"]) and "是否" not in last_seg and not fallback_budget:
            fallback_budget = f"{last_seg}：{val}"

        # 投標期限（對應公告「截止投標」）
        if "截止投標" in last_seg and "是否" not in last_seg and not deadline:
            deadline = val

        # 開標時間（對應公告「開標時間」）
        if "開標時間" in last_seg and "是否" not in last_seg and not open_time:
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
