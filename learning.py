"""Persistent, user-approved merchant category memory for PostgreSQL."""
import hashlib
import logging
import unicodedata

log = logging.getLogger(__name__)


def merchant_key(merchant, direction):
    if not isinstance(merchant, str) or direction not in ('debit', 'credit'):
        return None
    name = ' '.join(unicodedata.normalize('NFKC', merchant).casefold().split())
    if not name or name in {'unknown', 'none', 'null', 'hdfc bank', 'bank'}:
        return None
    return hashlib.sha256(f'{direction}:{name}'.encode()).hexdigest()


def init_memory():
    from database import get_connection
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute('''CREATE TABLE IF NOT EXISTS merchant_learning (
            merchant_key TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            feedback_count INTEGER NOT NULL DEFAULT 1,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )''')


def learn_category(merchant, direction, category):
    """Call only following an explicit human category correction/approval."""
    key = merchant_key(merchant, direction)
    if not key:
        return False
    from database import get_connection
    with get_connection() as conn, conn.cursor() as cur:
        if category is None or not str(category).strip():
            cur.execute('DELETE FROM merchant_learning WHERE merchant_key = %s', (key,))
            return cur.rowcount > 0
        cur.execute('''INSERT INTO merchant_learning (merchant_key, category)
            VALUES (%s, %s) ON CONFLICT (merchant_key) DO UPDATE SET
            category = EXCLUDED.category,
            feedback_count = merchant_learning.feedback_count + 1,
            updated_at = NOW()''', (key, str(category).strip()))
    return True


def lookup_category(merchant, direction):
    key = merchant_key(merchant, direction)
    if not key:
        return None
    try:
        from database import get_connection
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute('SELECT category FROM merchant_learning WHERE merchant_key = %s', (key,))
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        log.warning('Category memory unavailable; using normal classification.')
        return None


def learn_from_record(record, category):
    """Only learn if the merchant is independently identified in the message."""
    from core import extract_merchant
    message = record.get('message')
    merchant = record.get('merchant')
    direction = record.get('type')
    if not isinstance(message, str) or not isinstance(merchant, str):
        return False
    verified = extract_merchant(message)
    key = merchant_key(merchant, direction)
    if not key or key != merchant_key(verified, direction):
        return False
    return learn_category(merchant, direction, category)
