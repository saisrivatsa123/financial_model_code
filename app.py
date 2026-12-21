import os
import pandas as pd
import streamlit as st
import core
import service
import database as db
import learning
from finance_chat_widget import render_finance_chat


st.set_page_config(page_title="Bank Alerts Analyzer", page_icon="💳", layout="wide")


# ---------------------------------------------------------------- optional password gate



def editable_table(df, sheet_name):

    if df.empty:
        st.info("No records available.")
        for item in st.session_state.get(f"reprocess_results_{sheet_name}", []):
            st.json(item)
        if st.button("Discard Results", key=f"clear_empty_results_{sheet_name}"):
            st.session_state.pop(f"reprocess_results_{sheet_name}", None)
            st.session_state.pop(f"reprocess_summary_{sheet_name}", None)
            st.rerun()
        return

    # ================================================
    # PRIMARY KEY CONFIGURATION
    # ================================================

    primary_key = (
        "id"
        if sheet_name == "transactions"
        else "message_id"
    )

    if primary_key not in df.columns:

        st.warning(
            f"Primary key '{primary_key}' "
            f"is missing from {sheet_name}."
        )

        st.dataframe(
            df,
            hide_index=True,
            width='stretch'
        )

        return

    df = df.copy().reset_index(drop=True)
    import hashlib
    row_signature = hashlib.sha256(repr(df[primary_key].tolist()).encode()).hexdigest()[:16]

    # ================================================
    # SESSION STATE
    # ================================================

    edit_key = f"edit_mode_{sheet_name}"
    version_key = f"editor_version_{sheet_name}"
    results_key = f"reprocess_results_{sheet_name}"
    summary_key = f"reprocess_summary_{sheet_name}"
    run_key = f"reprocess_run_{sheet_name}"

    if edit_key not in st.session_state:
        st.session_state[edit_key] = False

    if version_key not in st.session_state:
        st.session_state[version_key] = 0

    # ================================================
    # EDITABLE COLUMNS
    # ================================================

    if sheet_name == "transactions":

        editable_columns = [
            "date",
            "type",
            "amount",
            "bank",
            "account",
            "merchant",
            "category",
            "reference",
            "currency",
            "transaction_mode"
        ]

    else:

        editable_columns = ["reason","message"]
    editable_columns = [col for col in editable_columns if col in df.columns]

    # Configure data types
    if "amount" in df.columns:

        df["amount"] = pd.to_numeric(
            df["amount"],
            errors="coerce"
        )

    if "date" in df.columns:

        df["date"] = pd.to_datetime(df["date"],errors="coerce")

    for col in editable_columns:
        if col not in ["amount", "date"]:
            df[col] = df[col].astype("string")

    # ================================================
    # EDIT AND CANCEL BUTTONS
    # ================================================

    col_edit, col_cancel = st.columns(2)

    with col_edit:
        if st.button("✏️ Edit Records",key=f"edit_{sheet_name}",disabled=st.session_state[edit_key]):
            st.session_state[edit_key] = True
            st.rerun()

    with col_cancel:

        if st.button("Cancel Editing", key=f"cancel_{sheet_name}", disabled=not st.session_state[edit_key]):
            st.session_state[edit_key] = False
            st.session_state[version_key] += 1
            st.rerun()

    edit_mode = st.session_state[edit_key]

    if edit_mode:
        st.info("Editing enabled. Modify cells and click Save Changes.")

    # ================================================
    # SELECT CHECKBOX
    # ================================================

    df.insert(0, "Select", False)

    disabled_columns = [col for col in df.columns if col != "Select" and (not edit_mode or col not in editable_columns)]

    # ================================================
    # COLUMN CONFIGURATION
    # ================================================

    column_config = {

        "id": None,
        "message_id": None,
        "transaction_key": None,

        "Select": st.column_config.CheckboxColumn(
            "Select",
            default=False
        )
    }

    if sheet_name == "transactions":

        column_config.update({
            "amount": st.column_config.NumberColumn(
                "Amount (₹)",
                min_value=0.0,
                format="%.2f"
            ),

            "type": st.column_config.SelectboxColumn(
                "Transaction Type",
                options=["debit", "credit"],
                required=True
            ),

            "merchant": st.column_config.TextColumn(
                "Merchant"
            ),

            "category": st.column_config.TextColumn(
                "Category"
            ),

            "date": st.column_config.DatetimeColumn(
                "Transaction Date",
                format="DD-MM-YYYY HH:mm:ss"
            )
        })

    else:

        column_config.update({
            "reason": st.column_config.TextColumn(
                "Reason",
                width="large"
            ),
            "message": st.column_config.TextColumn(
                "Message",
                width="large"
            )
        })

    # ================================================
    # DATA EDITOR
    # ================================================

    edited_df = st.data_editor(
        df,
        key=(
            f"editor_{sheet_name}_"
            f"{st.session_state[version_key]}_{row_signature}"
        ),
        width='stretch',
        hide_index=True,
        num_rows="fixed",
        disabled=disabled_columns,
        column_config=column_config
    )

    selected_rows = edited_df[
        edited_df["Select"] == True
    ]

    selected_count = len(selected_rows)

    if selected_count:

        st.caption(
            f"{selected_count} record(s) selected"
        )

    # ================================================
    # SAVE INTO DATABASE CHECKBOX
    # NEEDS REVIEW ONLY
    # ================================================

    save_to_db = False

    if sheet_name == "needs_review":

        save_to_db = st.checkbox(
            "Save into Database",
            value=False,
            key=f"reprocess_save_{sheet_name}",
            disabled=edit_mode,
            help=(
                "When enabled, reprocessed results "
                "will be saved to Prisma Postgres. "
                "Otherwise, results are preview only."
            )
        )

    # ================================================
    # ACTION BUTTON LAYOUT
    # ================================================

    col_save, col_reprocess = st.columns(2)

    # ================================================
    # SAVE CHANGES
    # ================================================

    if col_save.button(

        "💾 Save Changes",

        key=f"save_{sheet_name}",

        disabled=not edit_mode
    ):

        updated_count = 0

        try:

            for index, row in edited_df.iterrows():

                changes = {}

                for column in editable_columns:

                    old_value = df.loc[index, column]
                    new_value = row[column]

                    if (
                        pd.isna(old_value)
                        and pd.isna(new_value)
                    ):
                        continue

                    if (
                        pd.isna(old_value)
                        or pd.isna(new_value)
                        or old_value != new_value
                    ):

                        if pd.isna(new_value):

                            value = None

                        elif isinstance(
                            new_value,
                            pd.Timestamp
                        ):

                            value = new_value.to_pydatetime()

                        elif hasattr(new_value, "item"):

                            value = new_value.item()

                        else:

                            value = new_value

                        changes[column] = value

                if changes:

                    record_id = (

                        int(row[primary_key])

                        if sheet_name == "transactions"

                        else str(row[primary_key])
                    )

                    updated = db.update_record(
                        sheet_name,
                        record_id,
                        changes
                    )

                    if updated:
                        updated_count += 1
                        if sheet_name == "transactions" and "category" in changes:
                            try:
                                learning.learn_from_record(row.to_dict(), changes["category"])
                            except Exception:
                                st.warning("Transaction saved, but category feedback could not be stored.")

        except Exception as e:

            st.error(f"Unable to save all changes: {e}")

            st.warning(
                "Some earlier records may have been saved. "
                "Reload data before retrying."
            )

            st.cache_data.clear()

            return

        if updated_count:

            st.session_state[edit_key] = False
            st.session_state.pop(results_key, None)
            st.session_state.pop(summary_key, None)

            st.session_state[version_key] += 1

            st.cache_data.clear()

            st.session_state["table_notification"] = (
                f"{updated_count} record(s) "
                "updated successfully."
            )

            st.rerun()

        else:

            st.info("No changes detected.")

    # ================================================
    # REPROCESS SELECTED RECORDS
    # NEEDS REVIEW ONLY
    # ================================================

    if sheet_name in ("transactions", "needs_review"):

        if col_reprocess.button(

            f"🔄 Reprocess ({selected_count})",

            key=f"reprocess_{sheet_name}",

            disabled=(
                selected_rows.empty
                or edit_mode
            )
        ):

            results = []

            success_count = 0
            review_count = 0
            error_count = 0
            saved_count = 0

            progress_bar = st.progress(0)

            status_text = st.empty()

            total_records = len(selected_rows)

            # Process each selected record
            for position, (_, record) in enumerate(
                selected_rows.iterrows(),
                start=1
            ):

                record_id = (
                    int(record[primary_key])
                    if sheet_name == "transactions"
                    else str(record[primary_key])
                )

                message_id = record.get("message_id")

                if pd.isna(message_id):
                    message_id = None
                else:
                    message_id = str(message_id)

                status_text.info(
                    f"Reprocessing record "
                    f"{position} of {total_records}..."
                )

                try:

                    # Get original message
                    message = record.get("message")

                    if (
                        pd.isna(message)
                        or not str(message).strip()
                    ):

                        raise ValueError(
                            "Original message is missing"
                        )

                    message = str(message)

                    # Preserve existing email metadata
                    metadata = {

                        "message_id": message_id,

                        "received_at": record.get(
                            "received_at"
                        ),

                        "sender": record.get(
                            "sender"
                        ),

                        "subject": record.get(
                            "subject"
                        )
                    }

                    metadata = {

                        key: (
                            None
                            if pd.isna(value)
                            else str(value)
                        )

                        for key, value in metadata.items()
                    }

                    # --------------------------------
                    # RUN EXISTING LLM PIPELINE
                    # --------------------------------

                    result = service.row_from_text(
                        message,
                        metadata
                    )

                    if result is None:

                        result = {

                            **metadata,

                            "message_type": "needs_review",

                            "reason": (
                                "No valid transaction extracted"
                            ),

                            "message": message
                        }

                    if not isinstance(result, dict):

                        raise ValueError(
                            "Unexpected reprocessing result"
                        )

                    result = dict(result)

                    result["message_id"] = message_id
                    result["message"] = message

                    for key, value in metadata.items():

                        result.setdefault(key, value)

                    result_type = result.get(
                        "message_type"
                    )

                    if result_type not in (
                        "transaction",
                        "balance_alert",
                        "needs_review"
                    ):

                        raise ValueError(
                            f"Unsupported result type: "
                            f"{result_type}"
                        )

                    # --------------------------------
                    # SAVE INTO Prisma Postgres
                    # --------------------------------

                    saved_to_database = False

                    if save_to_db:

                        if sheet_name == "transactions":

                            # Update existing transaction
                            save_result = db.save_reprocessed_transaction(
                                record_id,
                                result
                            )

                        else:

                            # Promote Needs Review record
                            save_result = db.save_reprocessed_record(
                                message_id,
                                result
                            )

                        if not save_result.get("saved"):

                            raise RuntimeError(

                                save_result.get(
                                    "reason",
                                    "Unable to save record"
                                )
                            )

                        saved_to_database = True

                        saved_count += 1

                    # --------------------------------
                    # UPDATE PROCESSING COUNTS
                    # --------------------------------

                    if result_type in (
                        "transaction",
                        "balance_alert"
                    ):

                        success_count += 1

                    else:

                        review_count += 1

                    results.append({
                        "record_id": record_id,
                        "message_id": message_id,
                        "status": result_type,
                        "saved_to_database": saved_to_database,
                        "existing": {
                            column: (
                                None
                                if pd.isna(record.get(column))
                                else str(record.get(column))
                            )
                            for column in editable_columns
                        },

                        "result": result
                    })

                except Exception as e:

                    error_count += 1
                    results.append({
                        "message_id": message_id,
                        "status": "error",
                        "saved_to_database": False,
                        "error": str(e)
                    })

                finally:

                    progress_bar.progress(position / total_records)

            progress_bar.empty()
            status_text.empty()

            # ----------------------------------------
            # STORE RESULTS IN SESSION STATE
            # ----------------------------------------

            st.session_state[run_key] = st.session_state.get(run_key, 0) + 1
            st.session_state.pop(f"overwrite_errors_{sheet_name}", None)
            st.session_state[results_key] = results

            st.session_state[summary_key] = {
                "total": total_records,
                "successful": success_count,
                "needs_review": review_count,
                "errors": error_count,
                "saved": saved_count,
                "saved_to_database": save_to_db
            }

            # Reload data if any records were saved
            if saved_count:
                st.cache_data.clear()
                st.session_state[version_key] += 1
            st.rerun()

    # ================================================
    # REPROCESSING RESULTS
    # ================================================

    # ================================================
    # REPROCESSING RESULTS
    # ================================================

    if summary_key in st.session_state:

        summary = st.session_state[summary_key]

        results = st.session_state.get(
            results_key, []
        )

        st.subheader("Reprocessed Results")

        c1, c2, c3, c4 = st.columns(4)

        c1.metric(
            "Processed",
            summary["total"]
        )

        c2.metric(
            "Successful",
            summary["successful"]
        )

        c3.metric(
            "Needs Review",
            summary["needs_review"]
        )

        c4.metric(
            "Errors",
            summary["errors"]
        )

        overwrite_records = []

        field_mapping = {
            "date": "transaction_date",
            "type": "transaction_type",
            "bank": "bank_name",
            "account": "account_number",
            "reference": "reference_number",
            "amount": "amount",
            "merchant": "merchant",
            "category": "category",
            "currency": "currency",
            "transaction_mode": "transaction_mode"
        }

        for index, item in enumerate(results):

            result = item.get("result", {})

            record_id = item.get("record_id")

            result_status = item.get("status")

            existing = item.get("existing", {})

            title = (
                    existing.get("merchant")
                    or result.get("merchant")
                    or f"Record {index + 1}"
            )

            with st.expander(
                    f"Record {index + 1}: {title}",
                    expanded=True
            ):

                # ----------------------------------------
                # FAILED REPROCESSING
                # ----------------------------------------

                if result_status == "error":
                    st.error(
                        item.get("error", "Unknown error")
                    )

                    continue

                if result_status == "needs_review":

                    st.warning(
                        "Message still requires review."
                    )

                else:

                    st.success(
                        "Message extracted successfully."
                    )

                # ----------------------------------------
                # TRANSACTIONS: COMPARE OLD AND NEW VALUES
                # ----------------------------------------

                if sheet_name == "transactions":

                    comparison = []

                    for app_column, model_column in (
                            field_mapping.items()
                    ):

                        old_value = existing.get(
                            app_column
                        )

                        new_value = result.get(
                            app_column
                        )

                        if new_value is None or new_value == "":
                            new_value = result.get(
                                model_column
                            )

                        # Existing value will be retained
                        # if extraction returns no value
                        effective_value = (
                            old_value
                            if new_value is None or new_value == ""
                            else new_value
                        )

                        changed = (
                                str(old_value) != str(effective_value)
                        )

                        comparison.append({

                            "Field": app_column,

                            "Existing Value": (
                                ""
                                if old_value is None
                                else str(old_value)
                            ),

                            "Reprocessed Value": (
                                ""
                                if effective_value is None
                                else str(effective_value)
                            ),

                            "Status": (
                                "Changed"
                                if changed
                                else "Unchanged"
                            )
                        })

                    comparison_df = pd.DataFrame(
                        comparison
                    )

                    def highlight_changes(row):

                        color = (
                            "background-color: rgba(34,197,94,0.15)"
                            if row["Status"] == "Changed"
                            else ""
                        )

                        return [color] * len(row)

                    st.dataframe(

                        comparison_df.style.apply(
                            highlight_changes,
                            axis=1
                        ),

                        hide_index=True,

                        width='stretch'
                    )

                    # ------------------------------------
                    # OVERWRITE CHECKBOX
                    # ------------------------------------

                    already_saved = item.get(
                        "saved_to_database",
                        False
                    )

                    if already_saved:

                        st.success(
                            "Transaction already updated."
                        )

                    else:

                        overwrite = st.checkbox(

                            "Overwrite Existing Transaction",

                            value=False,

                            key=(
                                f"overwrite_{sheet_name}_"
                                f"{record_id}_"
                                f"{st.session_state.get(run_key, 0)}"
                            ),

                            disabled=(
                                    result_status != "transaction"
                                    or record_id is None
                                    or edit_mode
                            )
                        )

                        if (
                                overwrite
                                and result_status == "transaction"
                                and not edit_mode
                        ):
                            overwrite_records.append(item)

                # ----------------------------------------
                # NEEDS REVIEW: SAVE STATUS
                # ----------------------------------------

                else:

                    if item.get("saved_to_database"):

                        st.success(
                            "Result saved into Prisma Postgres."
                        )

                    else:

                        st.info(
                            "Preview only. No database changes."
                        )

                # ----------------------------------------
                # RAW JSON RESULT
                # ----------------------------------------

                st.caption("Extracted JSON")

                st.json(result)

        # ================================================
        # APPLY SELECTED OVERWRITES
        # ================================================

        if sheet_name == "transactions":

            st.caption(
                f"{len(overwrite_records)} transaction(s) "
                "selected for overwrite."
            )

            if st.button(

                    "💾 Apply Selected Updates",

                    key=f"apply_overwrite_{sheet_name}",

                    disabled=(
                            not overwrite_records
                            or edit_mode
                    )
            ):

                updated_count = 0

                errors = []

                for item in overwrite_records:

                    try:

                        save_result = (
                            db.save_reprocessed_transaction(

                                item["record_id"],

                                item["result"]
                            )
                        )

                        if save_result.get("saved"):

                            updated_count += 1

                            item["saved_to_database"] = True

                        else:

                            errors.append({

                                "record_id": item["record_id"],

                                "reason": save_result.get(
                                    "reason",
                                    "Unable to update"
                                )
                            })

                    except Exception as e:

                        errors.append({

                            "record_id": item["record_id"],

                            "reason": str(e)
                        })

                # Preserve result status
                st.session_state[results_key] = results

                st.session_state[
                    f"overwrite_errors_{sheet_name}"
                ] = errors

                if updated_count:
                    st.cache_data.clear()

                    st.session_state[version_key] += 1

                    st.session_state["table_notification"] = (
                        f"{updated_count} transaction(s) "
                        "overwritten successfully."
                    )

                st.rerun()

            # Display overwrite errors after rerun
            for error in st.session_state.get(
                    f"overwrite_errors_{sheet_name}",
                    []
            ):
                st.error(
                    f'Record {error["record_id"]}: '
                    f'{error["reason"]}'
                )

        # ================================================
        # DISCARD RESULTS
        # ================================================

        if st.button("Discard Results",key=f"clear_reprocess_results_{sheet_name}"):
            st.session_state.pop(summary_key,None)
            st.session_state.pop(results_key,None)
            st.session_state.pop(f"overwrite_errors_{sheet_name}",None)
            st.session_state[version_key] += 1
            st.rerun()

    # ================================================
    # DELETE SELECTED RECORDS
    # ================================================

    st.divider()
    confirm_key = (f"confirm_delete_{sheet_name} {st.session_state[version_key]}")

    confirm_delete = st.checkbox("Confirm deletion",key=confirm_key,disabled=edit_mode)
    if st.button(f"🗑️ Delete Selected ({selected_count})", key=f"delete_{sheet_name}",
        disabled=(selected_rows.empty or not confirm_delete or edit_mode)):
        record_ids = selected_rows[primary_key].astype(int if sheet_name == "transactions" else str).tolist()

        try:
            deleted_count = db.delete_records(sheet_name,record_ids)
        except Exception as e:
            st.error(f"Unable to delete selected records: {e}")
            return

        st.session_state[version_key] += 1
        st.session_state.pop(results_key, None)
        st.session_state.pop(summary_key, None)
        st.cache_data.clear()
        st.session_state["table_notification"] = (
            f"{deleted_count} record(s) "
            "deleted successfully."
        )
        st.rerun()

def gate():
    pw = os.environ.get("APP_PASSWORD", "")
    if not pw or st.session_state.get("authed"):
        return
    entered = st.text_input("Password", type="password")
    if entered and entered == pw:
        st.session_state["authed"] = True
        st.rerun()
    st.stop()


gate()
if "table_notification" in st.session_state:
    st.success(
        st.session_state.pop("table_notification")
    )

@st.cache_resource
def get_poller():
    db.init_db()
    try:
        learning.init_memory()
    except Exception:
        st.warning("Learning memory unavailable; normal extraction continues.")
    return service.Poller(interval_minutes=1)


poller = get_poller()


@st.cache_data(ttl=5)
def load():
    return db.load_frames()



# ---------------------------------------------------------------- sidebar
st.sidebar.title("Mailbox")
st.sidebar.subheader("Automatic Email Monitoring")

poller.enabled = st.sidebar.toggle(
    "Auto-fetch new emails",
    value=True,
    key="auto_fetch_emails"
)

poller.interval = st.sidebar.number_input(
    "Check inbox every (minutes)",
    min_value=1,
    max_value=120,
    value=1,
    key="email_poll_interval"
) * 60

if poller.enabled:
    st.sidebar.success("Automatic email monitoring is ON")
else:
    st.sidebar.warning("Automatic email monitoring is PAUSED")

if st.sidebar.button("Fetch emails now", width='stretch'):
    with st.spinner("Reading mailbox and running the model (the first run loads the model)..."):
        res = poller.run_once()
    if res is not None:
        st.sidebar.success(f"Fetched {res['fetched']}, saved {res['saved']}, skipped {res['skipped']}")
        for e in res["errors"]:
            st.sidebar.warning(e)

if poller.state["error"]:
    st.sidebar.error(poller.state["error"])
st.sidebar.caption(f"Last run: {poller.state['last_run'] or 'never'}")
st.sidebar.caption(f"Model: {core.model_status()}")
if st.sidebar.button("Reload data", width='stretch'):
    st.cache_data.clear()
    st.rerun()

# Export current database data to an Excel workbook on demand.
if st.sidebar.button("Prepare Excel export"):
    from io import BytesIO
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for name, frame in db.load_frames().items():
            frame.to_excel(writer, sheet_name=name, index=False)
    st.sidebar.download_button(
        "Download transactions as Excel",
        data=output.getvalue(),
        file_name="bank_messages_export.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

# ---------------------------------------------------------------- data
frames = load()
tx = frames["transactions"].copy()
bal = frames["balances"].copy()
rev = frames["needs_review"].copy()

tx["amount"] = pd.to_numeric(tx["amount"], errors="coerce")
tx["date"] = pd.to_datetime(tx["date"], errors="coerce")
bal["balance"] = pd.to_numeric(bal["balance"], errors="coerce")
bal["date"] = pd.to_datetime(bal["date"], errors="coerce")

st.title("💳 Bank Alerts Analyzer")
tab_dash, tab_tx, tab_bal, tab_rev, tab_try = st.tabs(
    ["Dashboard", "Transactions", "Balances", "Needs review", "Try a message"])

# ---------------------------------------------------------------- dashboard
with tab_dash:
    if tx.empty:
        st.info("No transactions yet. Click “Fetch emails now”, or try a message in the last tab.")
    else:
        c1, c2, c3 = st.columns(3)
        banks = sorted(tx["bank"].dropna().unique())
        sel = c1.multiselect("Bank", banks, default=banks)
        dmin, dmax = tx["date"].min(), tx["date"].max()
        rng = c2.date_input("Date range", (dmin.date(), dmax.date())) if pd.notna(dmin) else ()
        f = tx[tx["bank"].isin(sel) | tx["bank"].isna()]
        if len(rng) == 2:
            f = f[(f["date"] >= pd.Timestamp(rng[0])) & (f["date"] <= pd.Timestamp(rng[1]))]

        debit = f.loc[f["type"] == "debit", "amount"].sum()
        credit = f.loc[f["type"] == "credit", "amount"].sum()
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Total spent", f"{debit:,.2f}")
        m2.metric("Total received", f"{credit:,.2f}")
        m3.metric("Net", f"{credit - debit:,.2f}")
        m4.metric("Transactions", len(f))

        left, right = st.columns(2)
        spend = f[f["type"] == "debit"].copy()
        spend["category"] = spend["category"].fillna("uncategorized")
        left.subheader("Spend by category")
        if not spend.empty:
            left.bar_chart(spend.groupby("category")["amount"].sum().sort_values(ascending=False))
        right.subheader("Monthly debit vs credit")
        monthly = f.dropna(subset=["date"]).assign(month=lambda d: d["date"].dt.to_period("M").astype(str))
        if not monthly.empty:
            right.bar_chart(monthly.pivot_table(index="month", columns="type", values="amount",
                                                aggfunc="sum", fill_value=0))
        st.subheader("Top merchants")
        if not spend.empty and spend["merchant"].notna().any():
            st.bar_chart(spend.groupby("merchant")["amount"].sum().sort_values(ascending=False).head(10))

# ---------------------------------------------------------------- tables
with tab_tx:
    editable_table(
        tx.sort_values("date", ascending=False),
        "transactions"
    )

with tab_bal:
    if bal.empty:
        st.info("No balance alerts yet.")
    else:
        b = bal.dropna(subset=["date", "balance"])
        if not b.empty:
            b["acct"] = b["bank"].fillna("") + " " + b["account"].astype(str)
            st.line_chart(b.pivot_table(index="date", columns="acct", values="balance", aggfunc="last"))
        st.dataframe(bal.sort_values("date", ascending=False), width='stretch', hide_index=True)

with tab_rev:
    st.caption(
        "Messages the checks rejected. "
        "Edit, delete or reprocess selected records."
    )

    editable_table(rev, "needs_review")

# ---------------------------------------------------------------- manual test
with tab_try:
    text = st.text_area("Paste an SMS or email text", height=120)
    save = st.checkbox("Also save the result to database")
    if st.button("Extract") and text.strip():
        with st.spinner("Running the model..."):
            row = service.row_from_text(text, {"received_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M"),
                                               "sender": "manual", "subject": "manual",
                                               "message_id": f"manual-{pd.Timestamp.now().value}"})
        if row is None:
            st.warning("Not a transaction or balance alert (OTP, promotion, ...). Nothing extracted.")
        else:
            st.json(row)
            if save:
                result = db.save_rows([row])
                st.cache_data.clear()
                st.success(f"Saved: {result}")

render_finance_chat()