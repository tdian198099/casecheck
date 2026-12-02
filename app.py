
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

        action1, action2 = st.columns([2, 2])

        with action1:
            if selected_indices and st.button(
                f"🔎 補抓已勾選 {len(selected_indices)} 筆完整明細",
                use_container_width=True,
            ):
                st.session_state["search_df"] = enrich_rows_with_detail(
                    st.session_state["search_df"],
                    selected_indices,
                )
                st.rerun()

        with action2:
            top_n = min(len(df), 20)
            if top_n and st.button(
                f"⚡ 補抓前 {top_n} 筆完整明細",
                use_container_width=True,
            ):
                st.session_state["search_df"] = enrich_rows_with_detail(
                    st.session_state["search_df"],
                    list(range(top_n)),
                )
                st.rerun()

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
