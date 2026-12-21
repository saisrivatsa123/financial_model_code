"""PostgreSQL persistence for bank alerts."""
import hashlib
import json
import os
from datetime import date, datetime
from decimal import Decimal

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from dotenv import load_dotenv

load_dotenv()

KINDS = {
    'transaction': 'transactions',
    'balance_alert': 'balances',
    'needs_review': 'needs_review',
}
TRANSACTION_COLUMN_MAP = {
    'date': 'transaction_date',
    'type': 'transaction_type',
    'bank': 'bank_name',
    'account': 'account_number',
    'reference': 'reference_number',
    'amount': 'amount',
    'merchant': 'merchant',
    'category': 'category',
    'currency': 'currency',
    'transaction_mode': 'transaction_mode',
}
EDITABLE_COLUMNS = {
    'transactions': set(TRANSACTION_COLUMN_MAP),
    'needs_review': {'reason', 'message'},
}



def get_connection():
    return psycopg.connect(os.environ['DATABASE_URL'],connect_timeout=15)


def save_reprocessed_record(message_id, row):

    kind = row.get("message_type")

    if kind not in (
        "transaction",
        "balance_alert",
        "needs_review"
    ):
        raise ValueError("Invalid reprocessed message type")

    row = dict(row)
    row["message_id"] = str(message_id)

    with get_connection() as conn:
        with conn.cursor() as cur:

            # Verify that the record still exists in Needs Review
            cur.execute("""
                SELECT payload
                FROM bank_messages
                WHERE message_id = %s
                  AND message_type = 'needs_review'
                FOR UPDATE
            """, (str(message_id),))

            existing = cur.fetchone()

            if existing is None:
                return {
                    "saved": False,
                    "reason": "Review record no longer exists"
                }

            # Preserve existing email metadata
            old_payload = existing[0] or {}

            for field in [
                "received_at",
                "sender",
                "subject",
                "message"
            ]:
                if field in old_payload:
                    row[field] = old_payload[field]

            # ----------------------------------------
            # TRANSACTION
            # ----------------------------------------

            if kind == "transaction":

                cur.execute("""
                    INSERT INTO transactions (
                        transaction_key,
                        message_id,
                        bank_name,
                        account_number,
                        transaction_type,
                        amount,
                        currency,
                        transaction_date,
                        transaction_mode,
                        merchant,
                        reference_number,
                        category,
                        raw_data
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s
                    )
                    ON CONFLICT (transaction_key)
                    DO NOTHING
                    RETURNING id
                """, (
                    transaction_key(row),
                    str(message_id),
                    row.get("bank") or row.get("bank_name"),
                    row.get("account") or row.get("account_number"),
                    row.get("type") or row.get("transaction_type"),
                    row.get("amount"),
                    row.get("currency") or "INR",
                    _timestamp(
                        row.get("date")
                        or row.get("transaction_date")
                    ),
                    row.get("transaction_mode"),
                    row.get("merchant"),
                    row.get("reference")
                    or row.get("reference_number"),
                    row.get("category"),
                    Jsonb(row)
                ))

                inserted = cur.fetchone()

                if inserted is None:
                    return {
                        "saved": False,
                        "reason": "Duplicate transaction already exists"
                    }

            # ----------------------------------------
            # UPDATE EXISTING BANK MESSAGE
            # ----------------------------------------

            cur.execute("""
                UPDATE bank_messages
                SET
                    message_type = %s,
                    payload = %s
                WHERE message_id = %s
                  AND message_type = 'needs_review'
            """, (
                kind,
                Jsonb(row),
                str(message_id)
            ))

            return {
                "saved": True,
                "message_type": kind,
                "message_id": str(message_id)
            }


def init_db():
    with get_connection() as conn:
        with conn.cursor() as cur:

            # Financial transactions
            cur.execute("""
                CREATE TABLE IF NOT EXISTS transactions (
                    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    transaction_key TEXT NOT NULL UNIQUE,
                    message_id TEXT,
                    bank_name TEXT,
                    account_number TEXT,
                    transaction_type TEXT,
                    amount NUMERIC(18,2),
                    currency TEXT DEFAULT 'INR',
                    transaction_date TIMESTAMP,
                    transaction_mode TEXT,
                    merchant TEXT,
                    reference_number TEXT,
                    category TEXT,
                    raw_data JSONB,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # Bank messages and email processing
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bank_messages (
                    message_id TEXT PRIMARY KEY,
                    message_type TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            # AI learning and user feedback
            cur.execute("""
                CREATE TABLE IF NOT EXISTS learning_memory (
                    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    message_hash TEXT NOT NULL UNIQUE,
                    original_message TEXT NOT NULL,
                    predicted_output JSONB NOT NULL DEFAULT '{}'::jsonb,
                    corrected_output JSONB NOT NULL,
                    feedback_source TEXT NOT NULL DEFAULT 'manual_edit',
                    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            # Transaction date index
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_transactions_date
                ON transactions(transaction_date DESC)
            """)

def _str(value):
    return str(value).strip().lower() if value is not None else ''


def transaction_key(row):
    bank = _str(row.get('bank') or row.get('bank_name'))
    account = _str(row.get('account') or row.get('account_number'))
    reference = _str(row.get('reference') or row.get('reference_number'))
    direction = _str(row.get('type') or row.get('transaction_type'))
    if reference:
        identity = ['reference', bank, account, reference, direction]
    else:
        mid = _str(row.get('message_id'))
        if mid:
            identity = ['message', mid]
        else:
            identity = ['manual', bank, account,
                        _str(row.get('date') or row.get('transaction_date')),
                        _str(row.get('amount')), direction, _str(row.get('merchant'))]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


# def _timestamp(value):
#     if value is None or str(value).strip() == '':
#         return None
#     if isinstance(value, datetime):
#         return value
#     return str(value)


def _timestamp(value):

    from datetime import datetime, date

    if value is None:
        return None

    if isinstance(value, (datetime, date)):
        return value

    value = str(value).strip()

    if value.lower() in ("", "none", "null", "nan", "nat"):
        return None

    # Handle ISO dates and timestamps
    try:
        return datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )
    except ValueError:
        pass

    # Handle Indian bank date formats
    formats = [
        "%d-%m-%Y",
        "%d-%m-%y",
        "%d/%m/%Y",
        "%d/%m/%y",
        "%d-%b-%Y",
        "%d-%b-%y",
        "%d/%b/%Y",
        "%d/%b/%y",
        "%d %b %Y",
        "%d %B %Y",
        "%Y/%m/%d",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d-%m-%y %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%y %H:%M",
    ]

    for fmt in formats:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue

    raise ValueError(
        f"Unsupported transaction date format: {value}"
    )



def _json_safe(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def save_learning_feedback(
    message,
    corrected_output,
    predicted_output=None,
    feedback_source="manual_edit",
    is_verified=False
):

    if not message or not corrected_output:
        return False

    message_hash = hashlib.sha256(
        message.strip().encode("utf-8")
    ).hexdigest()

    with get_connection() as conn:
        with conn.cursor() as cur:

            cur.execute("""
                INSERT INTO learning_memory (
                    message_hash,
                    original_message,
                    predicted_output,
                    corrected_output,
                    feedback_source,
                    is_verified
                )
                VALUES (%s, %s, %s, %s, %s, %s)

                ON CONFLICT (message_hash)
                DO UPDATE SET
                    predicted_output =
                        EXCLUDED.predicted_output,

                    corrected_output =
                        EXCLUDED.corrected_output,

                    feedback_source =
                        EXCLUDED.feedback_source,

                    is_verified =
                        EXCLUDED.is_verified,

                    updated_at = NOW()

            """, (
                message_hash,
                message,
                Jsonb(predicted_output or {}),
                Jsonb(corrected_output),
                feedback_source,
                is_verified
            ))

    return True


def save_rows(rows):
    """Atomically save rows and processed message IDs."""
    counts = {'transactions': 0, 'balances': 0, 'needs_review': 0}
    if not rows:
        return counts
    with get_connection() as conn:
        with conn.cursor() as cur:
            for row in rows:
                kind = row.get('message_type')
                if kind not in KINDS:
                    continue
                mid = str(row.get('message_id') or '').strip()
                if mid:
                    cur.execute('''INSERT INTO bank_messages (message_id, message_type, payload)
                        VALUES (%s,%s,%s) ON CONFLICT (message_id) DO NOTHING
                        RETURNING message_id''', (mid, kind, Jsonb(row)))
                    if cur.fetchone() is None:
                        continue
                elif kind != 'transaction':
                    raise ValueError('Non-transaction rows require message_id')
                if kind == 'transaction':
                    cur.execute('''INSERT INTO transactions (
                        transaction_key, message_id, bank_name, account_number,
                        transaction_type, amount, currency, transaction_date,
                        transaction_mode, merchant, reference_number, category, raw_data
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (transaction_key) DO NOTHING RETURNING id''', (
                        transaction_key(row), mid or None, row.get('bank') or row.get('bank_name'),
                        row.get('account') or row.get('account_number'),
                        row.get('type') or row.get('transaction_type'),
                        row.get('amount'), row.get('currency') or 'INR',
                        _timestamp(row.get('date') or row.get('transaction_date')),
                        row.get('transaction_mode'), row.get('merchant'),
                        row.get('reference') or row.get('reference_number'),
                        row.get('category'), Jsonb(row)))
                    if cur.fetchone() is not None:
                        counts['transactions'] += 1
                else:
                    counts[KINDS[kind]] += 1
    return counts


def known_message_ids():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT message_id FROM bank_messages')
            return {r[0] for r in cur.fetchall()}


def load_frames():
    """Return UI DataFrames with real database identifiers and current values."""
    import pandas as pd
    import core
    frames = {name: [] for name in core.SHEETS}
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('''SELECT id, transaction_key, message_id,
                bank_name AS bank, account_number AS account,
                transaction_type AS type, amount, currency,
                transaction_date AS date, transaction_mode, merchant,
                reference_number AS reference, category, raw_data
                FROM transactions
                WHERE COALESCE(raw_data ->> '_deleted', 'false') <> 'true'
                ORDER BY created_at DESC''')
            names = [c.name for c in cur.description]
            for record in cur.fetchall():
                current = dict(zip(names, record))
                row = dict(current.pop('raw_data') or {})
                if current['amount'] is not None:
                    current['amount'] = float(current['amount'])
                row.update(current)
                frames['transactions'].append(row)
            cur.execute('''SELECT message_id, message_type, payload
                FROM bank_messages
                WHERE message_type IN ('balance_alert', 'needs_review')
                ORDER BY created_at DESC''')
            for mid, kind, payload in cur.fetchall():
                row = dict(payload or {})
                row.update(message_id=mid, message_type=kind)
                frames[KINDS[kind]].append(row)
    result = {}
    for name, (_, cols) in core.SHEETS.items():
        columns = list(cols)
        if name == 'transactions':
            columns = ['id', 'transaction_key', *columns, 'currency', 'transaction_mode']
        elif name == 'needs_review':
            columns = ['message_id', *columns]
        result[name] = pd.DataFrame(frames[name]).reindex(columns=list(dict.fromkeys(columns)))
    return result


def update_record(table_name, record_id, updated_data):
    """Update a transaction by id or a review record by message_id."""
    if table_name not in EDITABLE_COLUMNS:
        raise ValueError('Invalid table name')
    changes = {k: v for k, v in updated_data.items() if k in EDITABLE_COLUMNS[table_name]}
    if not changes:
        return False
    if table_name == 'transactions':
        if 'type' in changes and changes['type'] not in ('debit', 'credit'):
            raise ValueError('Transaction type must be debit or credit')
        if 'amount' in changes:
            amount = Decimal(str(changes['amount']))
            if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal('0.01')):
                raise ValueError('Amount must be nonnegative with at most two decimal places')
            changes['amount'] = amount
    with get_connection() as conn:
        with conn.cursor() as cur:
            if table_name == 'needs_review':
                cur.execute('''UPDATE bank_messages SET payload = payload || %s
                    WHERE message_id = %s AND message_type = 'needs_review' ''',
                    (Jsonb({k: _json_safe(v) for k, v in changes.items()}), str(record_id)))
                return cur.rowcount > 0
            cur.execute('''SELECT raw_data, message_id, bank_name AS bank,
                account_number AS account, reference_number AS reference,
                transaction_type AS type, transaction_date AS date, amount,
                merchant, category, currency, transaction_mode
                FROM transactions WHERE id = %s
                AND COALESCE(raw_data ->> '_deleted', 'false') <> 'true'
                FOR UPDATE''', (int(record_id),))
            record = cur.fetchone()
            if record is None:
                return False
            current = dict(zip([c.name for c in cur.description], record))
            payload = dict(current.pop('raw_data') or {})
            current.update(changes)
            for k, v in current.items():
                payload[k] = _json_safe(v)
                if k in TRANSACTION_COLUMN_MAP:
                    payload[TRANSACTION_COLUMN_MAP[k]] = _json_safe(v)
            mapped = {TRANSACTION_COLUMN_MAP[k]: v for k, v in changes.items()}
            # Keep the original ingestion key stable: editing is not a new transaction.
            mapped['raw_data'] = Jsonb(payload)
            assignments = sql.SQL(', ').join(sql.SQL('{} = %s').format(sql.Identifier(k)) for k in mapped)
            cur.execute(sql.SQL('UPDATE transactions SET {} WHERE id = %s').format(assignments),
                        [*mapped.values(), int(record_id)])
            return cur.rowcount > 0


def delete_records(table_name, record_ids):
    """Hide records while preserving processed IDs and original deduplication keys."""
    if table_name not in EDITABLE_COLUMNS:
        raise ValueError('Invalid table name')
    if not record_ids:
        return 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            if table_name == 'transactions':
                cur.execute('''UPDATE transactions
                    SET raw_data = COALESCE(raw_data, '{}'::jsonb) || '{"_deleted": true}'::jsonb
                    WHERE id = ANY(%s::bigint[])
                    AND COALESCE(raw_data ->> '_deleted', 'false') <> 'true' ''',
                    ([int(i) for i in record_ids],))
            else:
                cur.execute('''UPDATE bank_messages SET message_type = 'deleted'
                    WHERE message_id = ANY(%s::text[]) AND message_type = 'needs_review' ''',
                    ([str(i) for i in record_ids],))
            return cur.rowcount


def insert_transaction(row):
    if row.get('message_type', 'transaction') != 'transaction':
        raise ValueError('Expected transaction row')
    return save_rows([{**row, 'message_type': 'transaction'}])['transactions'] > 0


def save_reprocessed_transaction(record_id, row):

    if not isinstance(row, dict):
        raise ValueError("Invalid reprocessed result")

    if row.get("message_type") != "transaction":

        return {
            "saved": False,
            "reason": (
                "Reprocessed message is not a valid transaction. "
                "Existing transaction retained."
            )
        }

    # Map extracted fields to application columns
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

    updated_data = {}

    for app_column, model_column in field_mapping.items():

        value = row.get(app_column)

        if value is None or value == "":
            value = row.get(model_column)

        if value is not None and value != "":
            updated_data[app_column] = value

    # Validate transaction type
    direction = updated_data.get("type")

    if direction not in ("debit", "credit"):

        return {
            "saved": False,
            "reason": "Invalid transaction type"
        }

    # Validate amount
    try:

        amount = Decimal(str(updated_data.get("amount")))

        if not amount.is_finite() or amount <= 0:
            raise ValueError("Invalid amount")

        updated_data["amount"] = amount

    except Exception:

        return {
            "saved": False,
            "reason": "Invalid transaction amount"
        }

    # Update existing transaction instead of inserting
    updated = update_record(
        "transactions",
        int(record_id),
        updated_data
    )

    return {
        "saved": bool(updated),
        "message_type": "transaction",
        "record_id": int(record_id),
        "reason": (
            "Transaction updated successfully"
            if updated
            else "Transaction could not be updated"
        )
    }