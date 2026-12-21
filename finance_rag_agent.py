"""Local Ask My Transactions prototype. Python 3.11+.
Run in Jupyter (import functions) or as a CLI. No paid API required.
"""
from __future__ import annotations

import argparse
import calendar
import json
import math
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict, replace, field
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape

import numpy as np
import pandas as pd

IST = ZoneInfo('Asia/Kolkata')
ZERO = Decimal('0')
CENT = Decimal('0.01')
FIELDS = ('id', 'transaction_date', 'merchant', 'category', 'amount',
          'transaction_type', 'bank_name', 'currency', 'transaction_mode')
ALIASES = {
    'food': ('food', 'dining', 'restaurant', 'restaurants', 'eating outside', 'eating out', 'food delivery', 'cafe', 'coffee'),
    'fuel': ('fuel', 'petrol', 'diesel', 'gas station', 'filling station'),
    'shopping': ('shopping', 'retail'),
    'travel': ('travel', 'travelling', 'transport', 'commute', 'cab', 'taxi'),
    'groceries': ('groceries', 'grocery', 'supermarket'),
    'utilities': ('utilities', 'electricity', 'utility bills'),
    'salary': ('salary', 'payroll'),
    'emi': ('emi', 'loan instalment', 'loan installment'),
    'entertainment': ('entertainment', 'movies'),
    'healthcare': ('healthcare', 'medical', 'pharmacy'),
    'transfer': ('transfer', 'transfers', 'internal transfer'),
}


def today_ist():
    return datetime.now(IST).date()


def money(value):
    return f"INR {Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP):,.2f}"


def norm(text):
    return ' '.join(re.findall(r'[\w]+', str(text or '').lower()))


def contains(text, phrase):
    return bool(phrase) and f' {norm(phrase)} ' in f' {norm(text)} '


def date_value(value):
    if isinstance(value, datetime):
        return (value.astimezone(IST) if value.tzinfo else value).date()
    if isinstance(value, date):
        return value
    s = str(value)
    try:
        return date.fromisoformat(s)
    except ValueError:
        return date_value(datetime.fromisoformat(s.replace('Z', '+00:00')))


def month_start(d):
    return d.replace(day=1)


def shift_month(d, n):
    index = d.year * 12 + d.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


def sample_transactions(anchor=None):
    """Synthetic data relative to today; not the user's real bank records."""
    anchor = anchor or today_ist()
    current = month_start(anchor)
    previous = shift_month(current, -1)
    entries = [
        (current, 'Kapoors Cafe', 'food', '1185.00', 'debit', 'HDFC', 'UPI'),
        (anchor, 'Padmavathi Filling Station', 'fuel', '1156.20', 'debit', 'HDFC', 'card'),
        (anchor, 'Swiggy', 'food', '450.00', 'debit', 'ICICI', 'UPI'),
        (current, 'Amazon', 'shopping', '2500.00', 'debit', 'ICICI', 'card'),
        (anchor, 'Uber', 'travel', '350.00', 'debit', 'HDFC', 'UPI'),
        (current, 'Employer', 'salary', '101000.00', 'credit', 'HDFC', 'NEFT'),
        (current, 'Loan EMI', 'emi', '15000.00', 'debit', 'HDFC', 'ACH'),
        (current, 'Supermarket', 'groceries', '750.00', 'debit', 'ICICI', 'UPI'),
        (previous, 'Swiggy', 'food', '800.00', 'debit', 'ICICI', 'UPI'),
        (previous + timedelta(days=5), 'Fuel Station', 'fuel', '1600.00', 'debit', 'HDFC', 'card'),
        (previous + timedelta(days=10), 'Amazon', 'shopping', '3000.00', 'debit', 'ICICI', 'card'),
        (previous, 'Employer', 'salary', '100000.00', 'credit', 'HDFC', 'NEFT'),
    ]
    return [dict(zip(FIELDS, (i, d, m, c, a, t, b, 'INR', mode)))
            for i, (d, m, c, a, t, b, mode) in enumerate(entries, 1)]


def load_postgres(dsn):
    """Read-only snapshot; use a SELECT-only PostgreSQL role and SSL DSN."""
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=10) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute('SET LOCAL statement_timeout = 30000')
            # Adjust public.transactions/columns only if your schema differs.
            cur.execute('''SELECT id, transaction_date, merchant, category, amount,
                           transaction_type, bank_name, currency, transaction_mode
                           FROM public.transactions''')
            return cur.fetchall()


@dataclass
class Plan:
    intent: str = 'unknown'
    start: date | None = None
    end: date | None = None  # exclusive
    kind: str = 'all'
    category: str | None = None
    merchant: str | None = None
    bank: str | None = None
    mode: str | None = None
    group: str | None = None
    chart: str | None = None
    pdf: bool = False
    image: bool = False
    limit: int = 10
    top_groups: int | None = None
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    search_text: str = ''
    error: str | None = None
    charts: tuple[str, ...] = ()  # all requested types, in question order
    chart_layout: str = 'auto'  # auto / row / column
    chart_group_auto: bool = False
    include: dict = field(default_factory=dict)
    exclude: dict = field(default_factory=dict)
    min_inclusive: bool = False
    max_inclusive: bool = False
    periods: tuple = ()
    average_period: str | None = None
    bottom_groups: bool = False
    rank_transactions: str | None = None
    tasks: tuple = ()  # independent chart execution plans, exposed in Streamlit trace


class Snapshot:
    """SQL exact filters over a complete INR snapshot, with Decimal arithmetic later."""
    def __init__(self, records, label='SAMPLE DATA'):
        self.label = label
        self.loaded_at = datetime.now(IST).isoformat(timespec='seconds')
        self.excluded = Counter()
        # Session-owned connection; UI serializes access with a lock across reruns.
        self.conn = sqlite3.connect(':memory:', check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('''CREATE TABLE tx(id INTEGER PRIMARY KEY, transaction_date TEXT,
            merchant TEXT, category TEXT, amount TEXT, transaction_type TEXT,
            bank_name TEXT, currency TEXT, transaction_mode TEXT)''')
        for record in records:
            try:
                currency = str(record.get('currency') or '').upper().strip()
                if currency not in ('INR', 'RS', 'RS.', '₹'):
                    self.excluded['non-INR or missing currency'] += 1
                    continue
                amount = Decimal(str(record['amount']))
                if not amount.is_finite() or amount < 0:
                    raise ValueError('amount must be nonnegative')
                kind = norm(record['transaction_type'])
                if kind not in ('debit', 'credit'):
                    raise ValueError('unknown transaction type')
                if record.get('id') is None:
                    raise ValueError('missing id')
                row = (int(record['id']), date_value(record['transaction_date']).isoformat(),
                       str(record.get('merchant') or 'Unknown'), str(record.get('category') or 'uncategorized'),
                       str(amount), kind, str(record.get('bank_name') or 'Unknown'), 'INR',
                       str(record.get('transaction_mode') or 'Unknown'))
                self.conn.execute('INSERT INTO tx VALUES (?,?,?,?,?,?,?,?,?)', row)
            except (KeyError, ValueError, TypeError, ArithmeticError, sqlite3.IntegrityError):
                self.excluded['invalid or duplicate record'] += 1
        self.conn.commit()
        self.rows = [dict(r) for r in self.conn.execute('SELECT * FROM tx')]
        self.values = {key: sorted({r[key] for r in self.rows}, key=len, reverse=True)
                       for key in ('category', 'merchant', 'bank_name', 'transaction_mode')}

    def select(self, plan):
        clauses, params = [], []
        for col, op, value in [('transaction_date', '>=', plan.start), ('transaction_date', '<', plan.end),
                               ('transaction_type', '=', None if plan.kind == 'all' else plan.kind),
                               ('category', '=', plan.category), ('merchant', '=', plan.merchant),
                               ('bank_name', '=', plan.bank), ('transaction_mode', '=', plan.mode)]:
            if value is not None:
                clauses.append(f'{col} {op} ?')  # fixed column and operator, never model-generated
                params.append(value.isoformat() if isinstance(value, date) else value)
        for field_name in ('category','merchant','bank_name','transaction_mode'):
            for mapping, operator in ((plan.include,'IN'),(plan.exclude,'NOT IN')):
                values=mapping.get(field_name,())
                if values:
                    clauses.append(f'{field_name} {operator} ('+','.join('?' for _ in values)+')')
                    params.extend(values)
        sql = 'SELECT * FROM tx' + (' WHERE ' + ' AND '.join(clauses) if clauses else '')
        rows = [dict(r) for r in self.conn.execute(sql + ' ORDER BY transaction_date DESC, id DESC', params)]
        # Keep money as Decimal; do not CAST to SQLite REAL.
        return [r for r in rows if (plan.minimum is None or (Decimal(r['amount']) >= plan.minimum if plan.min_inclusive else Decimal(r['amount']) > plan.minimum))
                and (plan.maximum is None or (Decimal(r['amount']) <= plan.maximum if plan.max_inclusive else Decimal(r['amount']) < plan.maximum))
                and (not plan.periods or any(a.isoformat()<=r['transaction_date']<b.isoformat() for a,b in plan.periods))]


def resolve_value(q, values, aliases=False):
    for value in values:
        if contains(q, value):
            return value
    if aliases:
        for value in values:
            for canonical, terms in ALIASES.items():
                if norm(value) in {norm(canonical), *map(norm, terms)} and any(contains(q, t) for t in terms):
                    return value
    return None


# --- Generalized, composable question planner (no model-generated SQL) ---
_NUMBERS = {'a':1,'an':1,'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,'eight':8,'nine':9,'ten':10,'eleven':11,'twelve':12,'fourteen':14,'fifteen':15,'twenty':20,'thirty':30}
_NUM = r'(?:\d+|'+'|'.join(_NUMBERS)+r')'
_MONTHS = {name.lower(): i for i in range(1,13) for name in (calendar.month_name[i],calendar.month_abbr[i])}
_MONTH = r'(?:'+'|'.join(sorted(_MONTHS,key=len,reverse=True))+r')'
_WEEKDAYS = {name.lower():i for i,name in enumerate(calendar.day_name)}
_WEEKDAY = r'(?:'+'|'.join(_WEEKDAYS)+r')'
_DAY = timedelta(days=1)


def number(s):
    return int(s) if s.isdigit() else _NUMBERS[s.lower()]


def _calendar_day(day, month, year, now):
    y = int(year) if year else now.year
    d = date(y, _MONTHS[month], int(day))
    if not year and d > now: d = d.replace(year=y-1)
    return d


def date_mentions(text, now):
    """Return nonoverlapping (start offset, end offset, lower, exclusive upper).
    Most-specific expressions are consumed before their component words.
    Calendar periods use IST; last N days includes today, last N months uses
    calendar months including the current partial month.
    """
    out = []
    def add(pattern, fn):
        for m in re.finditer(pattern,text,re.I):
            if any(m.start()<b and m.end()>a for a,b,_,_ in out): continue
            try: lo,hi=fn(m)
            except (ValueError,OverflowError) as e: raise ValueError(f'Invalid date expression: {m[0]}') from e
            out.append((m.start(),m.end(),lo,hi))
    def day(d): return d,d+_DAY
    def ago(m):
        n=number(m[1]); unit=m[2]
        if n>1200: raise ValueError('Date range too large')
        if unit.startswith('day'): return day(now-timedelta(days=n))
        if unit.startswith('week'): return day(now-timedelta(weeks=n))
        start=shift_month(now,-n*(12 if unit.startswith('year') else 1))
        return start,shift_month(start,12 if unit.startswith('year') else 1)
    def rolling(m):
        n=number(m[1]); u=m[2]
        if not 1<=n<=1200: raise ValueError('Date range too large')
        if u.startswith(('day','week')): return now-timedelta(days=n*(7 if u.startswith('week') else 1)-1),now+_DAY
        return shift_month(now,1-n*(12 if u.startswith('year') else 1)),now+_DAY
    def ordinal_week(m):
        i={'first':1,'second':2,'third':3,'fourth':4,'last':-1}[m[1]]
        month=_MONTHS[m[2]]; year=int(m[3]) if m[3] else now.year-(month>now.month)
        start=date(year,month,1); end=shift_month(start,1)
        if i==-1: return max(start,end-timedelta(days=7)),end
        lo=start+timedelta(days=(i-1)*7); return lo,min(end,lo+timedelta(days=7))
    def fiscal(m):
        y=now.year-(now.month<4); w=m[1] or ''
        if w in ('last','previous'): y-=1
        if m[2]: y=int(m[2])
        lo=date(y,4,1); hi=date(y+1,4,1)
        return lo,min(hi,now+_DAY) if lo<=now<hi else hi
    def quarter(m):
        lo=date(now.year,((now.month-1)//3)*3+1,1)
        if m[1] in ('last','previous'): lo=shift_month(lo,-3)
        hi=shift_month(lo,3); return lo,min(hi,now+_DAY) if lo<=now<hi else hi
    def named_month(m):
        mo=_MONTHS[m[1]]; y=int(m[2]) if m[2] else now.year-(mo>now.month)
        lo=date(y,mo,1); return lo,shift_month(lo,1)
    def weekday(m):
        wd=_WEEKDAYS[m[2]]; delta=(now.weekday()-wd)%7
        if m[1]=='last' and delta==0: delta=7
        if m[1]=='this': return day(now-timedelta(days=now.weekday())+timedelta(days=wd))
        return day(now-timedelta(days=delta))
    def weekend(m):
        base=now-timedelta(days=now.weekday()); lo=base+timedelta(days=5)
        if m[1] in ('last','previous') or (not m[1] and now<lo): lo-=timedelta(days=7)
        return lo,lo+timedelta(days=2)
    add(r'\b(?:the\s+)?day\s+before\s+yesterday\b',lambda m:day(now-2*_DAY))
    add(r'\b('+_NUM+r')\s+(days?|weeks?|months?|years?)\s+ago\b',ago)
    add(r'\b(?:last|past|previous|over the last|over the past)\s+('+_NUM+r')\s+(days?|weeks?|months?|years?)\b',rolling)
    add(r'\b(?:last|past|previous)\s+fortnight\b',lambda m:(now-13*_DAY,now+_DAY))
    add(r'\b(first|second|third|fourth|last)\s+week\s+of\s+('+_MONTH+r')(?:\s+(20\d{2}))?\b',ordinal_week)
    add(r'\b(?:(this|current|last|previous)\s+)?(?:financial|fiscal)\s+year(?:\s+(20\d{2})(?:[-/]\d{2,4})?)?\b',fiscal)
    add(r'\b(this|current|last|previous)\s+quarter\b',quarter)
    add(r'\bq([1-4])\s+(20\d{2})\b',lambda m:(date(int(m[2]),(int(m[1])-1)*3+1,1),shift_month(date(int(m[2]),(int(m[1])-1)*3+1,1),3)))
    add(r'\b(20\d{2}-\d{2}-\d{2})\b',lambda m:day(date.fromisoformat(m[1])))
    add(r'\b('+_MONTH+r')\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(20\d{2}))?\b',lambda m:day(_calendar_day(m[2],m[1],m[3],now)))
    add(r'\b(\d{1,2})(?:st|nd|rd|th)?\s+('+_MONTH+r')(?:,?\s+(20\d{2}))?\b',lambda m:day(_calendar_day(m[1],m[2],m[3],now)))
    add(r'\b(?:(last|this|previous)\s+)?('+_WEEKDAY+r')\b',weekday)
    add(r'\b(?:(last|this|previous)\s+)?weekend\b',weekend)
    add(r'\b(today|yesterday|tomorrow)\b',lambda m:day(now+{'today':0,'yesterday':-1,'tomorrow':1}[m[1]]*_DAY))
    add(r'\b(?:last|previous)\s+week\b',lambda m:(now-timedelta(days=now.weekday()+7),now-timedelta(days=now.weekday())))
    add(r'\b(?:this|current)\s+week\b',lambda m:(now-timedelta(days=now.weekday()),now+_DAY))
    add(r'\b(?:last|previous)\s+month\b',lambda m:(shift_month(now,-1),month_start(now)))
    add(r'\b(?:this|current)\s+month\b',lambda m:(month_start(now),now+_DAY))
    add(r'\b(?:last|previous)\s+year\b',lambda m:(date(now.year-1,1,1),date(now.year,1,1)))
    add(r'\b(?:this|current)\s+year\b',lambda m:(date(now.year,1,1),now+_DAY))
    add(r'\b('+_MONTH+r')(?:\s+(20\d{2}))?\b(?!\s+(?:i|we|you)\b)',named_month)
    add(r'\b(20\d{2})\b',lambda m:(date(int(m[1]),1,1),date(int(m[1])+1,1,1)))
    return sorted(out)


def parse_date_scope(q, now, store=None):
    # Transaction-relative anchor is resolved from actual credits, never guessed.
    salary=re.search(r'\b(before|after|since|between)\s+(?:my\s+)?(?:last|latest|most recent)\s+(?:(?:two|2)\s+)?salary\s+(?:credits?|payments?|deposits?)\b',q)
    if salary:
        if store is None: raise ValueError('Salary-relative dates require transaction data.')
        dates=sorted({date.fromisoformat(r['transaction_date']) for r in store.rows if r['transaction_type']=='credit' and contains(r['category'],'salary') and r['transaction_date']<=now.isoformat()})
        needed=2 if salary[1]=='between' else 1
        if len(dates)<needed: raise ValueError('Not enough recorded salary-credit dates to establish that period.')
        a,b=(None,dates[-1]) if salary[1]=='before' else (dates[-1]+_DAY,None) if salary[1]=='after' else (dates[-1],None) if salary[1]=='since' else (dates[-2],dates[-1]+_DAY)
        return a,b,[(salary.start(),salary.end())],()
    # Remove currency amounts before date detection (e.g. INR 2026).
    masked=re.sub(r'(?:₹|\binr\s*|\brs\.?\s*)\d[\d,.]*',lambda m:' '*len(m[0]),q)
    masked=re.sub(r'\b(?:above|below|over|under|at least|at most|more than|less than|greater than|between)\s+\d[\d,.]*(?=\s*(?:and\s+\d|rupees|$)|\s+(?:transactions|expenses|payments))',lambda m:' '*len(m[0]),masked)
    for m in re.finditer(r'\bbetween\s+(?:₹|rs\.?|inr)?\s*\d[\d,.]*\s+and\s+(?:₹|rs\.?|inr)?\s*\d[\d,.]*(?![\d-])',q):
        masked=_mask(masked,[m.span()])
    found=date_mentions(masked,now)
    if not found:
        if re.search(r'\bmonthly (?:expenses?|spending|report|summary)\b',q): return month_start(now),now+_DAY,[],()
        return None,None,[],()
    spans=[(a,b) for a,b,_,_ in found]
    compare=bool(re.search(r'\b(?:compare|versus|vs\.?|compared to|increase|decrease|growth|change)\b',q))
    if compare and len(found)==2:
        periods=tuple((x[2],x[3]) for x in found)
        if periods[0][0]<periods[1][1] and periods[1][0]<periods[0][1]: raise ValueError('Comparison periods overlap; please choose two distinct periods.')
        return min(x[0] for x in periods),max(x[1] for x in periods),spans,periods
    if len(found)==2:
        a,b,lo,hi=found[0]; c,d,lo2,hi2=found[1]
        if re.fullmatch(r'\s*(?:to|through|until|and|–|—)\s*',q[b:c]) and (re.search(r'\b(?:from|between)\s*$',q[:a]) or re.search(r'\b(?:to|through|until)\b',q[b:c])):
            if hi2<=lo: raise ValueError('End date is before the start date.')
            prefix=re.search(r'\b(?:from|between)\s*$',q[:a]); return lo,hi2,[(prefix.start() if prefix else a,d)],()
        raise ValueError('Please specify one date range, or explicitly compare two periods.')
    if len(found)>2: raise ValueError('Please specify one date range or two comparison periods.')
    a,b,lo,hi=found[0]
    before=re.search(r'\b(before|after|since|until|through|up to)\s+(?:(?:the|only|just)\s+)*$',q[:a])
    if before:
        word=before[1]; spans=[(before.start(),b)]
        if word=='before': return None,lo,spans,()
        if word=='after': return hi,None,spans,()
        if word=='since': return lo,None,spans,()
        return None,hi,spans,()
    return lo,hi,spans,()


def normalize_relative_days(q,now):
    # Compatibility helper for callers of the previous relative-day parser.
    pattern=r'\b(?:the\s+)?day\s+before\s+yesterday\b|\b'+_NUM+r'\s+days?\s+ago\b'
    def convert(match):
        dates=date_mentions(match[0].lower(),now)
        return dates[0][2].isoformat() if dates else match[0]
    return re.sub(pattern,convert,q,flags=re.I)


def parse_period(q,now):
    a,b,_,_=parse_date_scope(q.lower(),now)
    return a,b


def _mask(text,spans):
    chars=list(text)
    for a,b in spans: chars[a:b]=' '*(b-a)
    return ''.join(chars)


def _entity_matches(q,values,aliases=False):
    """Longest, nonoverlapping exact aliases; do not infer a financial filter from a fuzzy match alone."""
    hits=[]
    for value in values:
        terms={norm(value)}
        if aliases:
            for canonical, names in ALIASES.items():
                if norm(value) in {canonical,*map(norm,names)}: terms.update(map(norm,names))
        for term in terms:
            if not term or term in ('unknown','uncategorized'): continue
            for m in re.finditer(r'(?<!\w)'+r'[^\w]+'.join(map(re.escape,term.split()))+r'(?!\w)',q):
                hits.append((m.start(),m.end(),value))
    chosen=[]
    for h in sorted(hits,key=lambda x:(-(x[1]-x[0]),x[0])):
        if not any(h[0]<j[1] and h[1]>j[0] for j in chosen): chosen.append(h)
    return sorted(chosen)


def route(question,store,previous=None,now=None):
    now=now or today_ist(); q=question.lower().strip().replace('’',"'"); p=Plan()
    if not q: return replace(p,error='Please enter a transaction question.')
    if re.search(r'\b(?:usd|eur|gbp|dollars|euros|forecast|predict|investment advice|balance|refund|reimbursement)\b',q):
        return replace(p,error='This agent analyzes recorded INR transactions; balances, refund reconciliation, forecasts and investment advice need separate data/tools.')
    if re.search(r'\b(?:candlestick|ohlc|choropleth|sankey|3d|radar chart|funnel chart|bubble chart|correlation)\b',q): return replace(p,error='That analysis requires additional data fields or a separate visualization tool.')
    try: p.start,p.end,date_spans,p.periods=parse_date_scope(q,now,store)
    except ValueError as e: return replace(p,error=str(e))
    residual=_mask(q,date_spans)
    # Monetary ranges and inclusive/exclusive bounds use Decimal, not floats.
    amount=r'(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d+)?)\s*(?:rupees)?'
    range_match=re.search(r'\bbetween\s+'+amount+r'\s+and\s+'+amount,residual)
    if range_match:
        p.minimum,p.maximum=(Decimal(v.replace(',','')) for v in range_match.groups()); p.min_inclusive=p.max_inclusive=True
        residual=_mask(residual,[range_match.span()])
    for pattern,key,inclusive in [(r'at least|greater than or equal to|minimum of','minimum',True),(r'at most|less than or equal to|maximum of','maximum',True),(r'above|over|greater than|more than','minimum',False),(r'below|under|less than','maximum',False)]:
        m=re.search(r'\b(?:'+pattern+r')\s*'+amount,residual)
        if m:
            setattr(p,key,Decimal(m[1].replace(',',''))); setattr(p,'min_inclusive' if key=='minimum' else 'max_inclusive',inclusive); residual=_mask(residual,[m.span()])
    if p.minimum is not None and p.maximum is not None and p.minimum>p.maximum: return replace(p,error='Minimum amount exceeds maximum amount.')
    p.pdf=bool(re.search(r'\b(?:pdf|report)\b',q)); p.image=bool(re.search(r'\b(?:png|image|infographic|picture)\b',q))
    p.charts=detect_charts(q); p.chart=p.charts[0] if p.charts else None
    if len(p.charts)>6: return replace(p,error='Please request at most six chart types.')
    if re.search(r'\b(?:side[ -]by[ -]side|next to each other|horizontally|same row)\b',q): p.chart_layout='row'
    elif re.search(r'\b(?:vertically|vertical layout|one below the other|single column)\b',q): p.chart_layout='column'
    groups={'category':r'category[ -]wise|by categor(?:y|ies)|per category|category breakdown|categories|top \d+ categories', 'merchant':r'merchant[ -]wise|by merchants?|per merchant|top (?:\d+ )?merchants|by payee', 'bank_name':r'bank[ -]wise|by banks?|per bank|across banks|(?:compare|comparing) (?:my |the )?banks|top (?:\d+ )?banks', 'transaction_mode':r'mode[ -]wise|by (?:payment |transaction )?mode|by payment method', 'transaction_type':r'by transaction type|by debit and credit', 'day':r'day[ -]wise|daily|by day|per day', 'month':r'month[ -]wise|monthly trend|by month|per month|trend|over time', 'week':r'week[ -]wise|weekly|by week|per week', 'weekday':r'by weekday|day of the week|by day of week'}
    group_hits=[k for k,v in groups.items() if re.search(r'\b(?:'+v+r')\b',q)]
    p.group=group_hits[0] if group_hits else None; group_explicit=bool(p.group)
    if len(group_hits)>1 and len(p.charts)<2: return replace(p,error='Multiple grouping dimensions requested. Ask for one grouping per chart.')
    if len(group_hits)>1 and len(p.charts)>=2: return replace(p,error='Different chart groupings require separate questions in this version; shared-scope charts are supported.')
    if re.search(r'\b(?:compare|comparing|comparison|versus|vs\.?|compared to|growth|increase|decrease|change)\b',q):
        if p.periods: p.intent='compare'
        elif p.group in ('bank_name','merchant','category','transaction_mode') or re.search(r'\b(?:banks|merchants|categories)\b',q):
            p.intent='total'; p.group=p.group or ('bank_name' if 'bank' in q else 'merchant' if 'merchant' in q else 'category')
        elif any(len(_entity_matches(residual,store.values[k],k=='category'))>=2 for k in ('bank_name','merchant','category','transaction_mode')):
            p.intent='total'; p.group=next(k for k in ('bank_name','merchant','category','transaction_mode') if len(_entity_matches(residual,store.values[k],k=='category'))>=2)
        elif re.search(r'\b(?:last|previous) month\b',q):
            p.intent='compare'; p.periods=((shift_month(now,-1),month_start(now)),(month_start(now),now+_DAY)); p.start,p.end=p.periods[0][0],p.periods[1][1]
        else: return replace(p,error='Specify two time periods or a grouping such as by bank to compare.')
    elif re.search(r'\b(?:savings rate|net savings|net cash flow|cashflow|cash flow|income and expenses|income and expenditure|credits? and debits?|debits? and credits?|money (?:came|coming) in and (?:went|going) out)\b',q): p.intent='cashflow'
    elif re.search(r'\b(?:percentage|percent|proportion|share)\b',q): p.intent='percentage'
    elif re.search(r'\b(?:cumulative|running total)\b',q): p.intent='cumulative'; p.group=p.group or 'day'
    elif re.search(r'\b(?:standard deviation|std dev|volatility|vary|variation)\b',q): p.intent='stddev'
    elif re.search(r'\bmedian\b',q): p.intent='median'
    elif re.search(r'\b(?:highest|largest|maximum|biggest|most expensive|costliest)\b',residual): p.intent='maximum'
    elif re.search(r'\b(?:lowest|smallest|minimum|cheapest)\b',residual): p.intent='minimum'
    elif re.search(r'\b(?:average|mean|typical)\b',q): p.intent='average'
    elif re.search(r'\b(?:how many|count|number of|frequency)\b',q): p.intent='count'
    elif re.search(r'\b(?:similar|related to|semantic|search)\b',q): p.intent='search'
    elif p.group or re.search(r'\b(?:how much|total|sum|spent|spend|spending|expenses?|expenditure|income|received|credited|debited|analysis|analyse|analyze|summary|outgoings?|outlay|paid|costs?)\b',q): p.intent='total'
    elif re.search(r'\b(?:show|list|recent|latest|transactions?|above|below|find|display|give|payments?|purchases?)\b',q): p.intent='list'
    if re.search(r'\b(?:debits?|debited|spent|spend|spending|expenses?|expenditure|paid|outflow|outgoings?|purchases?|payments?)\b',q): p.kind='debit'
    if re.search(r'\b(?:credits?|credited|income|received|inflow|earned|salary)\b',residual) and not re.search(r'\bcredit card\b',q):
        if p.kind=='debit' and p.intent!='cashflow': return replace(p,error='Specify debit or credit, or ask for income and expenses together.')
        p.kind='credit'
    if p.intent=='cashflow' or (re.search(r'\ball transactions\b',q) and not re.search(r'\b(?:debit|credit) transactions\b',q)): p.kind='all'
    if re.search(r'\bcredit card\b',q): return replace(p,error='Card accounts cannot be distinguished reliably from this snapshot. Try a bank and transaction mode.')
    if re.search(r'\b(?:average|mean)\s+(?:daily|weekly|monthly)\b',q): p.average_period={'daily':'day','weekly':'week','monthly':'month'}[re.search(r'\b(?:average|mean)\s+(daily|weekly|monthly)\b',q)[1]]
    # Resolve entities from the residual text, not from date words or amount ranges.
    exclusion=re.search(r'\b(?:excluding|except(?: for)?|without|not including|other than)\b',residual)
    exclude_at=exclusion.end() if exclusion else len(q)+1
    if exclusion and re.search(r'\b(?:including|but include)\b',residual[exclude_at:]): return replace(p,error='Mixed inclusion/exclusion clauses need separate questions.')
    entity_spans=[]
    for col,key in [('merchant','merchant'),('bank_name','bank'),('transaction_mode','mode'),('category','category')]:
        # Avoid interpreting a merchant name as a category inside that merchant name.
        source=_mask(residual,entity_spans) if col=='category' else residual
        hits=_entity_matches(source,store.values[col],col=='category')
        if col=='bank_name':
            for short in ('hdfc','icici','sbi','axis','kotak','idfc'):
                matches=[v for v in store.values[col] if contains(v,short)]
                for m in re.finditer(r'\b'+short+r'\b',source):
                    if not any(m.start()<b and m.end()>a for a,b,_ in hits):
                        if len(matches)==1: hits.append((m.start(),m.end(),matches[0]))
                        elif p.intent!='search': return replace(p,error=f'Bank {short.upper()} is unknown or ambiguous; use a stored bank name.')
        included=tuple(dict.fromkeys(v for a,b,v in hits if a<exclude_at)); excluded=tuple(dict.fromkeys(v for a,b,v in hits if a>=exclude_at))
        if included: setattr(p,key,included[0] if len(included)==1 else None); p.include[col]=included
        if excluded: p.exclude[col]=excluded
        entity_spans.extend((a,b) for a,b,_ in hits)
    if exclusion and not p.exclude: return replace(p,error='I could not resolve the requested exclusion to a stored merchant, category, bank or mode.')
    # OR across unlike fields needs an explicit Boolean expression, not accidental AND.
    if re.search(r'\bor\b',residual) and len(p.include)>1: return replace(p,error='OR across different fields is ambiguous. Use one field (e.g. Amazon or Swiggy) or ask separate questions.')
    if p.intent=='percentage' and re.search(r'\b(?:ratio|relative to|compared to)\b',q): return replace(p,error='Custom ratios require an explicit numerator and denominator; use category share or period comparison instead.')
    if p.intent=='percentage' and not (p.include or p.group): return replace(p,error='Specify a category, merchant, bank, mode or grouping for the percentage.')
    if p.intent!='search':
        cleaned=_mask(residual,entity_spans)
        # Do not silently treat unknown named filters as all transactions. Strip
        # chart/layout terms, then check remaining prepositional filter phrases.
        for _,pat in CHART_PATTERNS: cleaned=re.sub(pat,' ',cleaned,flags=re.I)
        for pat in groups.values(): cleaned=re.sub(r'\b(?:'+pat+r')\b',' ',cleaned)
        cleaned=re.sub(r"(?:'s\b|\b(?:only|just|exclusively|my|all|the|a|an|of|transactions?|expenses?|expenditure|spending|payments?|purchases?|income|debits?|credits?|amounts?|data|records?|pdf|report|png|image|graph|chart|side|by|and|or|with|in|together|vertically|horizontally|category|merchant|bank|mode|total|sum|number|count|yesterday|today|between|before|after|since|until|through|excluding|except|without|not including|other than|to|from|for|at|on|using|via)\b)",' ',cleaned)
        # Inspect phrases in original residual with entities removed. Date-only
        # tails are empty after stripping; ordinary action wording is allowed.
        for m in re.finditer(r'\b(?:at|on|from|via|using|for|excluding|except|without|related to)\s+([^,;?.]+)',_mask(residual,entity_spans)):
            tail=m[1]
            tail=re.sub(r"'s\b",' ',tail)
            for _,pat in CHART_PATTERNS: tail=re.sub(pat,' ',tail)
            for pat in groups.values(): tail=re.sub(r'\b(?:'+pat+r')\b',' ',tail)
            tail=re.sub(r'\b(?:only|just|exclusively|my|all|the|a|an|and|or|of|to|through|until|for|from|at|on|via|using|with|in|as|transactions?|expenses?|expenditure|spending|payments?|purchases?|income|debits?|credits?|amounts?|data|records?|pdf|report|png|image|charts?|plots?|graphs?|side|by|each|other|next|row|column|grid|vertically|horizontally|category|merchant|bank|mode|total|sum|number|count|compare|comparison|generate|create|show|display|prepare|please|above|below|excluding|except|without)\b',' ',tail)
            if re.search(r'[a-z0-9]',tail): return replace(p,error='I could not resolve the requested filter. Use a stored merchant, category, bank or mode, or ask to find similar transactions.')
        if re.search(r'\b(?:before|after|since|until|between|fortnight|quarter|ago)\b',residual): return replace(p,error='I could not resolve that date or amount range. Specify dates or a numeric amount range.')
        # Known category aliases that do not exist must not turn into unfiltered totals.
        # Unknown modifiers immediately before financial nouns must not be silently
        # ignored (e.g. 'show Zomato expenses' when Zomato is not in the snapshot).
        suspicious=re.search(r'\b(?:show|list|display|calculate|give me)\s+(?:me\s+)?(?:my\s+)?([a-z][a-z0-9_-]*)\s+(?:expenses?|transactions?|payments?|purchases?)\b',q)
        if suspicious:
            a,b=suspicious.span(1); word=suspicious[1]
            ordinary={'all','total','recent','latest','daily','weekly','monthly','yearly','annual','average','median','minimum','maximum','highest','lowest','top','bottom','last','first','only','recorded','debit','credit','net','cumulative','overall','matching','individual','cash','card','online','past','current','previous','yesterday','today','both','some','every'}
            if word not in ordinary and not any(a<y and b>x for x,y in entity_spans+date_spans):
                from difflib import get_close_matches
                names=[v for vals in store.values.values() for v in vals]
                hits=get_close_matches(word.lower(),[v.lower() for v in names],n=3,cutoff=.72)
                suggestion=(' Possible stored matches: '+', '.join(hits)+'.') if hits else ''
                return replace(p,error='I could not resolve the requested filter '+word+'.'+suggestion+' Use an exact stored value or ask to find similar transactions.')
        if not p.include.get('category'):
            for name,terms in ALIASES.items():
                if any(contains(_mask(residual,entity_spans),t) for t in terms): return replace(p,error=f'No stored category matches {name}. Try a known category or semantic search.')
    top=re.search(r'\b(top|bottom|last|latest|first)\s+('+_NUM+r')\s+(transactions?|merchants?|categories|banks)\b',q)
    if top:
        p.limit=min(100,max(1,number(top[2])))
        if not top[3].startswith('transaction'): p.top_groups=p.limit; p.group={'merchants':'merchant','merchant':'merchant','categories':'category','banks':'bank_name','bank':'bank_name'}[top[3]]; p.bottom_groups=top[1]=='bottom'
        elif top[1] in ('top','bottom'): p.rank_transactions=top[1]
    follow=bool(previous and (re.match(r'^(?:what about|how about|and\b|same\b|now\b|instead\b)',q) or ((p.pdf or p.image or p.chart) and p.intent in ('unknown','list') and not (date_spans or p.include or p.exclude or p.minimum is not None or p.maximum is not None) and not re.search(r'\b(?:transactions|expenses|income)\b',q))))
    if follow:
        if p.intent in ('unknown','list') and not re.search(r'\b(?:list|show transactions)\b',q): p.intent=previous.intent
        if p.kind=='all' and p.intent!='cashflow': p.kind=previous.kind
        if not date_spans: p.start,p.end,p.periods=previous.start,previous.end,previous.periods
        for col,key in [('category','category'),('merchant','merchant'),('bank_name','bank'),('transaction_mode','mode')]:
            if col not in p.include and col not in p.exclude:
                if col in previous.include: p.include[col]=previous.include[col]
                setattr(p,key,getattr(previous,key))
                if col in previous.exclude: p.exclude[col]=previous.exclude[col]
        for key in ('group','minimum','maximum','average_period'):
            if getattr(p,key) is None: setattr(p,key,getattr(previous,key))
        if p.minimum==previous.minimum: p.min_inclusive=previous.min_inclusive
        if p.maximum==previous.maximum: p.max_inclusive=previous.max_inclusive
        if not p.chart and (p.pdf or p.image): p.chart,p.charts=previous.chart,previous.charts
        if p.chart_layout=='auto': p.chart_layout=previous.chart_layout
        if p.top_groups is None: p.top_groups,p.bottom_groups=previous.top_groups,previous.bottom_groups
        if p.intent=='search': p.search_text=previous.search_text
        if not group_explicit: p.chart_group_auto=previous.chart_group_auto
    if re.search(r'\b(?:unique|distinct)\s+(?:merchants?|banks?|categories|days|transactions)|\b(?:percentile|variance|compound|interest rate|budget remaining|moving average|rolling average|recurring payments|duplicate transactions)\b',q):
        return replace(p,error='That calculation is not implemented yet. Ask for a total, median, count, average or grouped breakdown.')
    if p.intent=='stddev' and p.group in ('day','week','month'): p.average_period=p.group
    if p.intent=='cumulative' and p.group not in ('day','week','month'): return replace(p,error='Cumulative totals require an ordered day, week or month grouping.')
    if p.intent=='unknown' and (p.chart or p.pdf or p.image): p.intent='total'
    if p.intent=='unknown': return replace(p,error='Try a transaction list, total, count, statistic, comparison, search or report.')
    if p.intent in ('total','average','median','stddev','maximum','minimum','compare','percentage','cumulative') and p.kind=='all' and not re.search(r'\b(?:all transactions|transaction amounts?|both|all recorded)\b',q): p.kind='debit'
    if p.intent=='search': p.search_text=p.search_text or question
    if (p.chart or p.pdf or p.image) and p.intent not in ('search','cashflow','compare') and not p.group:
        p.chart_group_auto=True; p.group='day' if len(p.charts)<=1 and p.chart in ('line','area','waterfall') and p.start and p.end and (p.end-p.start).days<=45 else 'month' if len(p.charts)<=1 and p.chart in ('line','area','waterfall') else 'transaction_type' if p.intent=='list' and p.kind=='all' else 'category'
    if p.intent in ('compare','cashflow'): p.group=None
    if p.chart_group_auto and p.group=='category' and len(p.include.get('category',()))==1 and p.chart in ('pie','donut','bar','treemap','sunburst'):
        p.group='merchant'
    return p


# --- Hybrid retrieval: dense embeddings + BM25 + Reciprocal Rank Fusion ---

def create_document(row):
    return (f"Merchant: {row['merchant']}. Category: {row['category']}. "
            f"Bank: {row['bank_name']}. Mode: {row['transaction_mode']}. "
            f"Type: {row['transaction_type']}. Date: {row['transaction_date']}. "
            f"Amount: INR {row['amount']}.")


def tokenize(text):
    return re.findall(r'\w+', text.lower())


class HybridIndex:
    def __init__(self, rows, embedding_model):
        self.rows = rows
        self.embedding_model = embedding_model
        self.documents = [create_document(r) for r in rows]
        documents = self.documents
        # Dense vectors are needed only for similarity searches, not exact SQL totals.
        self.embeddings = None
        self.tokens = [Counter(tokenize(d)) for d in documents]
        self.lengths = np.asarray([sum(c.values()) for c in self.tokens], dtype=float)
        self.avg_length = max(1.0, float(self.lengths.mean())) if len(rows) else 1.0
        self.df = Counter(t for doc in self.tokens for t in doc)
        self.by_id = {r['id']: i for i, r in enumerate(rows)}

    def search(self, question, candidates, top_k=5, rrf_k=60):
        indices = [self.by_id[r['id']] for r in candidates]
        if not indices: return []
        if self.embeddings is None:
            self.embeddings = np.asarray(self.embedding_model.encode(
                self.documents, normalize_embeddings=True, show_progress_bar=False), dtype=np.float32)
        q = np.asarray(self.embedding_model.encode(question, normalize_embeddings=True), dtype=np.float32)
        dense = self.embeddings[indices] @ q
        query_tokens = set(tokenize(question))
        # Standard positive-IDF BM25; implemented locally to avoid another dependency.
        sparse = []
        for i in indices:
            score = 0.0
            for term in query_tokens:
                tf = self.tokens[i].get(term, 0)
                if not tf: continue
                df = self.df[term]
                idf = math.log(1 + (len(self.rows)-df+0.5)/(df+0.5))
                score += idf * tf * 2.5 / (tf + 1.5*(0.25 + 0.75*self.lengths[i]/self.avg_length))
            sparse.append(score)
        dense_order = sorted(range(len(indices)), key=lambda j: float(dense[j]), reverse=True)
        sparse_order = sorted((j for j in range(len(indices)) if sparse[j] > 0), key=lambda j: sparse[j], reverse=True)
        fused = defaultdict(float)
        for ranking in (dense_order[:max(20,top_k)], sparse_order[:max(20,top_k)]):
            for rank,j in enumerate(ranking,1): fused[j] += 1/(rrf_k+rank)
        ranked = sorted(fused, key=fused.get, reverse=True)[:top_k]
        return [dict(self.rows[indices[j]], dense_score=round(float(dense[j]),4),
                     bm25_score=round(sparse[j],4), rrf_score=round(fused[j],6)) for j in ranked]


# --- Exact financial calculations ---

def total(rows):
    return sum((Decimal(r['amount']) for r in rows), ZERO)


def scope_text(plan):
    period = (f'{plan.start.isoformat()} to {(plan.end-_DAY).isoformat()} (IST)' if plan.start and plan.end else
              f'from {plan.start.isoformat()} (IST)' if plan.start else f'before {plan.end.isoformat()} (IST)' if plan.end else 'all available dates')
    if plan.periods: period=' versus '.join(f'{a.isoformat()} to {(b-_DAY).isoformat()}' for a,b in plan.periods)
    parts = [period, f'type={plan.kind}', 'currency=INR']
    for key in ('category','merchant','bank','mode','minimum','maximum'):
        val=getattr(plan,key)
        if val is not None: parts.append(f'{key}={val}')
    for col,values in plan.include.items():
        if len(values)>1: parts.append(f'{col} in '+', '.join(values))
    for col,values in plan.exclude.items(): parts.append(f'{col} excluding '+', '.join(values))
    return '; '.join(parts)


def group_key(row,key):
    d=row['transaction_date']
    if key=='month': return d[:7]
    if key=='day': return d
    if key=='week':
        day=date.fromisoformat(d); return (day-timedelta(days=day.weekday())).isoformat()
    if key=='weekday': return calendar.day_name[date.fromisoformat(d).weekday()]
    return row[key]


def statistic(intent,rows):
    values=sorted(Decimal(r['amount']) for r in rows); n=len(values)
    if intent=='count': return Decimal(n)
    if not n: return ZERO
    if intent=='average': return sum(values,ZERO)/n
    if intent=='maximum': return values[-1]
    if intent=='minimum': return values[0]
    if intent=='median': return (values[(n-1)//2]+values[n//2])/2
    if intent=='stddev':
        mean=sum(values,ZERO)/n
        return (sum(((v-mean)**2 for v in values),ZERO)/n).sqrt()
    return sum(values,ZERO)


def group_rows(rows,key,intent='total'):
    groups=defaultdict(list)
    for row in rows: groups[group_key(row,key)].append(row)
    result=[{'label':label,'amount':statistic(intent,items),'count':len(items)} for label,items in groups.items()]
    if key=='weekday': return sorted(result,key=lambda r:list(calendar.day_name).index(r['label']))
    return sorted(result,key=lambda r:r['label'] if key in ('month','day','week') else -r['amount'])


def calculate(plan, rows, now, denominator=None):
    n=len(rows); amount=total(rows); metrics={'Matching transactions':str(n)}; series=[]; unit='INR'
    selected=rows[:plan.limit]
    if plan.rank_transactions: selected=sorted(rows,key=lambda r:Decimal(r['amount']),reverse=plan.rank_transactions=='top')[:plan.limit]
    if plan.intent=='compare':
        periods=plan.periods or ((shift_month(now,-1),month_start(now)),(month_start(now),now+_DAY))
        labels=[f'{a.isoformat()} to {(b-_DAY).isoformat()}' for a,b in periods]
        groups=[[r for r in rows if a.isoformat()<=r['transaction_date']<b.isoformat()] for a,b in periods]
        # Change is always chronological later minus earlier, independent of wording order.
        order=sorted(range(2),key=lambda i:periods[i][0]); i,j=order
        a,b=total(groups[i]),total(groups[j]); delta=b-a
        metrics.update({labels[i]:money(a),labels[j]:money(b),'Change (later minus earlier)':money(delta),'Change (%)':f'{delta/a*100:.2f}%' if a else 'N/A (zero baseline)'})
        series=[{'label':labels[k],'amount':total(groups[k]),'count':len(groups[k])} for k in order]
        answer=f'{labels[i]}: {money(a)}. {labels[j]}: {money(b)}. Change (later minus earlier): {money(delta)}.'
    elif plan.intent=='cashflow':
        debit=total([r for r in rows if r['transaction_type']=='debit']); credit=total([r for r in rows if r['transaction_type']=='credit']); net=credit-debit
        rate=f'{net/credit*100:.2f}%' if credit else 'N/A (zero credits)'
        metrics.update({'Recorded credits':money(credit),'Recorded debits':money(debit),'Net recorded flow':money(net),'Net flow / credits':rate})
        series=[{'label':'Credits','amount':credit,'count':sum(r['transaction_type']=='credit' for r in rows)},{'label':'Debits','amount':debit,'count':sum(r['transaction_type']=='debit' for r in rows)}]
        answer=f'Recorded credits: {money(credit)}. Recorded debits: {money(debit)}. Net recorded flow: {money(net)} ({rate} of credits). This is not necessarily true savings.'
    elif plan.intent=='percentage':
        unit='%'; base=denominator if denominator is not None else amount
        metrics.update({'Matching amount':money(amount),'Reference total':money(base),'Share':f'{amount/base*100:.2f}%' if base else 'N/A (zero reference total)'})
        answer=f'Matching amount {money(amount)} is {metrics["Share"]} of the reference total {money(base)} (same date and transaction type; entity filters removed).'
        if base:
            if plan.group: series=group_rows(rows,plan.group)
            else: series=[{'label':'Matching','amount':amount,'count':n}]
            for r in series: r['amount']=r['amount']/base*100
    elif plan.intent=='count':
        answer=f'There are {n} matching transactions.'; unit='transactions'
    elif plan.intent in ('maximum','minimum'):
        if n:
            row=(max if plan.intent=='maximum' else min)(rows,key=lambda r:Decimal(r['amount'])); selected=[row]; metrics['Selected amount']=money(row['amount']); answer=f"{plan.intent.capitalize()} transaction: {money(row['amount'])} at {row['merchant']} on {row['transaction_date']}."
        else: answer='No matching transactions; statistic unavailable.'
    elif plan.intent in ('average','median','stddev'):
        metrics['Total amount']=money(amount); name={'average':'Average','median':'Median','stddev':'Population standard deviation'}[plan.intent]
        value=statistic(plan.intent,rows) if n else None
        if plan.average_period and plan.intent in ('average','stddev'):
            key=plan.average_period
            # Include zero-transaction calendar buckets when a bounded range is selected.
            if plan.start and plan.end:
                start,end=plan.start,plan.end
                if key=='day': buckets=(end-start).days
                elif key=='week': buckets=((end-_DAY-timedelta(days=(end-_DAY).weekday()))-(start-timedelta(days=start.weekday()))).days//7+1
                else: buckets=(end-_DAY).year*12+(end-_DAY).month-start.year*12-start.month+1
            else: buckets=len({group_key(r,key) for r in rows})
            if plan.intent=='average': value=amount/buckets if buckets else None
            else:
                vals=[r['amount'] for r in group_rows(rows,key)]
                if buckets: vals.extend([ZERO]*max(0,buckets-len(vals)))
                mean=sum(vals,ZERO)/len(vals) if vals else ZERO
                value=(sum(((v-mean)**2 for v in vals),ZERO)/len(vals)).sqrt() if vals else None
            metrics['Calendar buckets' if plan.start and plan.end else 'Active buckets']=str(buckets)
            name=('Average ' if plan.intent=='average' else 'Population standard deviation of ')+key+' totals'; plan_group=plan.group
            # Plot actual period totals, not average of individual transactions.
            if plan_group: series=group_rows(rows,plan_group)
        metrics[name]=money(value) if value is not None else 'N/A'; answer=f'{name}: {metrics[name]} across {n} matching transactions.'
    elif plan.intent=='list': answer=f'{n} matching transactions; displaying {len(selected)}. See the records below.'
    else:
        metrics['Total amount']=money(amount); answer=f'Total {plan.kind} amount: {money(amount)} across {n} matching transactions.'
    if plan.group and plan.intent not in ('percentage','compare','cashflow') and not series:
        series=group_rows(rows,plan.group,plan.intent)
        if plan.intent=='cumulative':
            running=ZERO
            for item in series: running+=item['amount']; item['amount']=running
    if plan.top_groups is not None and series:
        series=sorted(series,key=lambda r:r['amount'],reverse=not plan.bottom_groups)[:plan.top_groups]; label='Bottom' if plan.bottom_groups else 'Top'; metrics['Groups displayed']=f'{label} {len(series)}; overall metrics use all matching records'; answer+=f' Showing the {label.lower()} {len(series)} groups.'
    if not series and n and plan.intent not in ('search','percentage'):
        if plan.intent=='list': series=group_rows(rows,'transaction_type' if plan.kind=='all' else 'category')
        elif plan.intent=='count': series=[{'label':'Matching transactions','amount':Decimal(n),'count':n}]
        elif plan.intent in ('minimum','maximum','average','median','stddev'): series=[{'label':plan.intent,'amount':statistic(plan.intent,rows),'count':n}]
        else: series=[{'label':plan.kind.title(),'amount':amount,'count':n}]
    return answer,metrics,series,selected,unit


# --- GPT-2: grounded answer generation with strict fallback ---

DEFAULT_MODEL_URL = (
    "https://media.githubusercontent.com/media/"
    "saisrivatsa123/LLM_Finance_Model/main/finee-gpt2-f16_v2.gguf"
)
MODEL_FILENAME = "finee-gpt2-f16_v2.gguf"


def is_valid_gguf(path):
    try:
        if not path.is_file() or path.stat().st_size < 24:
            return False
        with path.open("rb") as f:
            return f.read(4) == b"GGUF"
    except OSError:
        return False


def ensure_model(model_path=None):
    """Resolve a local GGUF or cache a remote GGUF in the OS temp directory."""
    from urllib.parse import urlsplit
    from urllib.request import Request, urlopen

    source = str(model_path or os.getenv("FINANCE_GGUF_PATH") or
                 os.getenv("FINANCE_GGUF_URL") or DEFAULT_MODEL_URL)
    if urlsplit(source).scheme not in ("http", "https"):
        path = Path(source).expanduser()
        if not is_valid_gguf(path):
            raise FileNotFoundError(f"Missing or invalid GGUF: {path}")
        return str(path)

    # The existing extractor uses this same temporary filename. For other
    # model URLs, keep a separate cache to avoid reusing unrelated weights.
    if source == DEFAULT_MODEL_URL:
        path = Path(tempfile.gettempdir()) / MODEL_FILENAME
    else:
        from hashlib import sha256
        name = Path(urlsplit(source).path).name or "model.gguf"
        path = Path(tempfile.gettempdir()) / f"{sha256(source.encode()).hexdigest()[:12]}-{name}"

    if is_valid_gguf(path):
        print(f"Using cached GGUF: {path}")
        return str(path)

    print(f"Fetching model from GitHub or configured URL...\nCache: {path}")
    partial = None
    try:
        request = Request(source, headers={"User-Agent": "PrivateFinanceAI/1.0", "Accept-Encoding": "identity"})
        with urlopen(request, timeout=60) as response:
            length = response.headers.get("Content-Length")
            expected = int(length) if length else None
            with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                             prefix=path.name + ".", suffix=".part",
                                             delete=False) as output:
                partial = Path(output.name)
                header = response.read(4)
                if header != b"GGUF":
                    raise ValueError("Remote response is not a GGUF model (possibly HTML or a Git LFS pointer).")
                output.write(header)
                written = len(header)
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    written += len(chunk)
            if expected is not None and written != expected:
                raise IOError(f"Incomplete model download: {written} of {expected} bytes")
        if not is_valid_gguf(partial):
            raise ValueError("Downloaded file is not a valid GGUF header.")
        os.replace(partial, path)
        print(f"Model fetched successfully! Size: {written / (1024 ** 2):.2f} MiB")
        return str(path)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)


def load_llm(model_path=None):
    from llama_cpp import Llama
    path = ensure_model(model_path)
    print(f"Loading GPT-2 GGUF model from: {path}")
    return Llama(model_path=path, n_ctx=1024, n_threads=4, n_batch=128, n_gpu_layers=-1,
                 use_mmap=True, use_mlock=False, seed=42, verbose=False)


def load_embeddings():
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2', device='cpu')


def grounded_answer(llm, question, canonical, records):
    if llm is None: return canonical, 'deterministic (model disabled)', ''
    # Merchant names are untrusted data; no model output can invoke tools or change facts.
    allowed = (canonical, 'Here is your result: '+canonical)
    prompt = ('Financial question answering. Copy one approved answer exactly. '
              'Never change any amounts or dates.\nQuestion: '+question[:600]+'\n'
              'Retrieved records (examples only):\n'+ '\n'.join(create_document(r)[:250] for r in records[:3])+
              '\nApproved answer: '+canonical+'\nAnswer:')
    try:
        # Reserve generation tokens in the 1024-token GPT-2 context.
        tokens = llm.tokenize(prompt.encode('utf-8'), add_bos=False)
        if len(tokens)>800:
            prompt = 'Copy exactly:\n'+canonical+'\nAnswer:'
        output = llm(prompt, max_tokens=180, temperature=0.0, top_k=40, top_p=0.95,
                     repeat_penalty=1.0, stop=['\nQuestion:', '\nApproved answer:','\n\n'], echo=False)
        raw = output['choices'][0]['text'].strip()
        if raw in allowed: return raw, 'GPT-2 (validated)', raw
        return canonical, 'deterministic fallback (GPT-2 output did not pass validation)', raw
    except Exception as exc:
        return canonical, f'deterministic fallback ({type(exc).__name__})', ''


# --- Charts, PNG dashboard and PDF report ---

# --- Plotly chart registry and visualization tool ---
CHART_PATTERNS = (
    ('stacked_bar', r'\b(?:stacked[ -]bar|stacked[ -]chart)\b'),
    ('grouped_bar', r'\b(?:grouped[ -]bar|clustered[ -]bar)\b'),
    ('histogram', r'\b(?:histogram)\b'),
    ('box', r'\b(?:box[ -]plot|box[ -]chart|box[ -]and[ -]whisker)\b'),
    ('violin', r'\bviolin\b'),
    ('scatter', r'\bscatter\b'),
    ('heatmap', r'\bheat[ -]?map\b'),
    ('treemap', r'\btree[ -]?map\b'),
    ('sunburst', r'\bsunburst\b'),
    ('waterfall', r'\bwaterfall\b'),
    ('donut', r'\b(?:donut|doughnut)\b'),
    ('pie', r'\bpie\b'),
    ('area', r'\barea[ -](?:chart|plot|graph)\b'),
    ('line', r'\b(?:line|trend|over time)\b'),
    ('bar', r'\b(?:chart|graph|plot|visuali[sz]e|bar)\b'),
)


def _chart_mentions(question):
    """Find explicit types in textual order, preferring longer overlapping names."""
    hits = []
    for name, pattern in CHART_PATTERNS:
        if name == 'bar': pattern = r'\bbar\b'
        elif name == 'line': pattern = r'\bline\b'
        elif name == 'area': pattern = r'\barea(?:[ -](?:chart|plot|graph))?\b'
        for match in re.finditer(pattern, question, re.I):
            hits.append((match.start(), match.end(), name))
    chosen = []
    for start, end, name in sorted(hits, key=lambda v: (v[0], -(v[1]-v[0]))):
        if any(start < b and end > a for a,b,_ in chosen): continue
        chosen.append((start,end,name))
    return chosen


def detect_charts(question):
    """All distinct explicit types; generic 'chart' is not an extra bar chart."""
    names = tuple(dict.fromkeys(name for _,_,name in _chart_mentions(question)))
    if names: return names
    if re.search(r'\b(?:trend|over time)\b', question, re.I): return ('line',)
    if re.search(r'\b(?:charts?|graphs?|plots?|visuali[sz]e|dashboard)\b', question, re.I): return ('bar',)
    return ()


def detect_chart(question):
    """Compatibility helper for existing callers expecting one chart type."""
    return next(iter(detect_charts(question)), None)


def is_chart_phrase(text):
    """Distinguish 'using pie and bar charts' from a payment-mode filter."""
    if not detect_charts(text): return False
    for a,b,_ in reversed(_chart_mentions(text)):
        text = text[:a] + ' ' + text[b:]
    text = re.sub(r'\b(?:side[ -]by[ -]side|next to each other|same row|one below the other|one above the other|single column|vertical layout|over time)\b', ' ', text, flags=re.I)
    text = re.sub(r'\b(?:a|an|the|both|and|or|with|in|charts?|graphs?|plots?|trend|horizontally|vertically|together|pdf|report|png|image|generate|create|prepare|export|save|download|as)\b', ' ', text, flags=re.I)
    return not re.sub(r'[\s,;.!?+&/\-]+', '', text)


def make_figure(result, dashboard=False, rows=None):
    """One or many Plotly charts, returned as ONE figure for UI and exports.

    All panels share the same complete SQL-filtered scope. Each panel is
    validated by the existing single-chart builder. For an implicit grouping,
    time-series panels use time buckets while composition panels use categories.
    """
    from math import ceil
    from html import escape as html_escape
    from plotly.subplots import make_subplots
    plan = result['plan']
    styles = plan.charts or ((plan.chart,) if plan.chart else ('bar',))
    if len(styles) == 1:
        return _make_single_figure(result, dashboard, rows)
    result.pop('chart_note', None)
    result.pop('chart_warning', None)
    panels, notes, warnings = [], [], []
    time_styles = {'line','area','waterfall'}
    for style in styles:
        group = plan.group
        if (plan.chart_group_auto and plan.top_groups is None and rows
                and plan.intent not in ('compare','cashflow','search')):
            if style in time_styles:
                # Daily buckets for a range within one calendar month, monthly otherwise.
                dates = [r['transaction_date'] for r in rows]
                group = 'day' if min(dates)[:7] == max(dates)[:7] else 'month'
            else:
                group = 'category'
        panel_plan = replace(plan, chart=style, charts=(style,), group=group)
        panel_result = dict(result, plan=panel_plan)
        if group != plan.group and rows and plan.intent!='percentage' and not plan.average_period:
            _, _, series, _, unit = calculate(panel_plan, rows, today_ist())
            panel_result.update(series=series, unit=unit)
        fig = _make_single_figure(panel_result, False, rows)
        name = style.replace('_',' ').title()
        if fig is None:
            notes.append(f'{name}: {panel_result.get("chart_note", "No valid numeric chart data.")}')
            continue
        if panel_result.get('chart_note'):
            notes.append(panel_result['chart_note'])
            name += ' (fallback)'
        if panel_result.get('chart_warning'):
            warnings.append(f'{name}: {panel_result["chart_warning"]}')
            name += ' *'
        if group and group != plan.group:
            name += ' · by ' + group.replace('_',' ')
        panels.append((name, fig))
    if notes: result['chart_note'] = ' | '.join(dict.fromkeys(notes))
    if warnings: result['chart_warning'] = ' | '.join(dict.fromkeys(warnings))
    return _combine_panels(result,panels,notes,warnings,dashboard)


def _combine_panels(result,panels,notes,warnings,dashboard=False):
    from math import ceil
    from html import escape as html_escape
    from plotly.subplots import make_subplots
    plan=result['plan']
    if not panels: return None
    count = len(panels)
    cols = 1 if plan.chart_layout == 'column' else min(count, 3 if plan.chart_layout == 'row' else 2)
    nrows = ceil(count/cols)
    specs = [[None for _ in range(cols)] for _ in range(nrows)]
    domain_types = {'pie','treemap','sunburst'}
    for i, (_, fig) in enumerate(panels):
        specs[i//cols][i%cols] = {'type':'domain' if fig.data and fig.data[0].type in domain_types else 'xy'}
    combined = make_subplots(rows=nrows, cols=cols, specs=specs,
        subplot_titles=[html_escape(name) for name,_ in panels],
        horizontal_spacing=min(.12,.6/max(cols-1,1)),
        vertical_spacing=min(.12,.5/max(nrows-1,1)))
    # Plotly barmode is figure-wide. Relative mode plus distinct offsetgroups
    # allows grouped and stacked bars to coexist on separate subplot axes.
    modes = [fig.layout.barmode for _,fig in panels]
    combined_mode = 'relative' if 'stack' in modes else ('group' if 'group' in modes else 'overlay')
    axis_keys = ('title','type','autorange','categoryorder','categoryarray','tickformat','tickangle','tickmode','tickvals','ticktext','range','showgrid','zeroline')
    for i,(name,fig) in enumerate(panels):
        r,c = i//cols+1,i%cols+1
        is_domain = specs[r-1][c-1]['type'] == 'domain'
        for j,trace in enumerate(fig.data):
            if trace.type in ('bar','histogram'):
                trace.offsetgroup = f'panel{i}' if fig.layout.barmode == 'stack' else f'panel{i}_{j}'
            if trace.type == 'heatmap':
                # Keep color bars from overlapping neighboring panels.
                trace.showscale = False
                notes.append(f'{name}: color scale hidden in combined layout; hover to inspect amounts.')
            if is_domain:
                if hasattr(trace,'showlegend'): trace.showlegend = False
            elif len(fig.data)>1 and trace.showlegend is not False:
                trace.name = f'{name.split(" · ")[0]}: {trace.name or "series"}'
                trace.legendgroup = f'panel{i}_{j}'
            combined.add_trace(trace,row=r,col=c)
        if not is_domain:
            for axis, updater in ((fig.layout.xaxis,combined.update_xaxes),(fig.layout.yaxis,combined.update_yaxes)):
                props = axis.to_plotly_json()
                updater(**{k:v for k,v in props.items() if k in axis_keys},row=r,col=c)
    if notes: result['chart_note'] = ' | '.join(dict.fromkeys(notes))
    title = 'Private Finance AI | ' + ('Financial dashboard' if dashboard else 'Multi-chart analysis')
    if dashboard:
        title += '<br><sup>'+html_escape(' | '.join(f'{k}: {v}' for k,v in list(result['metrics'].items())[:3]))+'</sup>'
    if warnings: title += '<br><sup>* Shares of displayed values; see interpretation warning.</sup>'
    if any(m == 'overlay' for m in modes) and combined_mode != 'overlay':
        result['chart_note'] = (result.get('chart_note','')+' | Histogram series use the combined figure bar layout.').strip(' |')
    height = sum(max(440, min(850,max(int(f.layout.height or 540) for _,f in panels[i:i+cols]))) for i in range(0,count,cols))
    combined.update_layout(title={'text':title,'x':.02}, template='plotly_white',
        barmode=combined_mode,height=height+70,margin={'l':55,'r':35,'t':125 if dashboard or warnings else 95,'b':90},
        legend={'orientation':'h','yanchor':'top','y':-.07},meta={'chart_columns':cols})
    return combined


def _write_chart_image(figure, path):
    meta = figure.layout.meta or {}
    cols = meta.get('chart_columns', 1) if isinstance(meta,dict) else 1
    figure.write_image(str(path),scale=2,**({'width':max(1000,cols*570)} if cols>1 else {}))


def _make_single_figure(result, dashboard=False, rows=None):
    """Build an interactive Plotly figure from aggregates or complete matched rows.

    rows: complete SQL-filtered transactions, not top-k RAG records.
    No model-generated Python is executed. Financial calculations stay in Decimal.
    """
    import plotly.express as px
    import plotly.graph_objects as go
    from html import escape as html_escape
    plan = result['plan']
    style = plan.chart or 'bar'
    data = result['series']
    if not data:
        return None
    df = pd.DataFrame(data)
    df['label'] = df['label'].astype(str)
    df['amount'] = df['amount'].map(float)
    unit = result['unit']
    raw_styles = {'histogram','box','violin','scatter','heatmap','stacked_bar','grouped_bar'}
    original = style
    reason = ''
    # Technical restrictions are separate from interpretation warnings.
    # Never silently change the actual financial values to make a chart fit.
    result.pop('chart_warning', None)
    result.pop('chart_note', None)
    if not np.isfinite(df['amount'].to_numpy()).all():
        result['chart_note'] = 'Chart unavailable: non-finite plotting values.'
        return None
    if style in ('pie','donut','treemap','sunburst'):
        if (df.amount < 0).any():
            style, reason = 'bar', 'Part-to-whole charts cannot represent negative values.'
        elif df.amount.sum() <= 0:
            style, reason = 'bar', 'Part-to-whole charts require a positive total.'
        else:
            warnings = []
            if plan.intent in ('average','maximum','minimum','median','stddev','cumulative'):
                warnings.append('Slices represent shares of the displayed statistics, not total expenditure.')
            if plan.intent == 'percentage':
                warnings.append('Chart slice percentages are normalized to the displayed shares; refer to the table for the reference-total percentages.')
            if plan.intent == 'compare':
                warnings.append('Slices compare displayed period amounts, not a growth rate; periods may differ in length.')
            if plan.intent == 'cashflow' or (plan.kind == 'all' and plan.intent != 'count'):
                warnings.append('Credits and debits are combined as displayed magnitudes, not net cash flow or spending.')
            if plan.top_groups is not None:
                warnings.append('Percentages use the displayed groups only, not all matching transactions.')
            if warnings:
                result['chart_warning'] = ' '.join(warnings)
    if style in ('line','area') and plan.group not in ('day','month','week') and plan.intent != 'compare':
        style, reason = 'bar', 'Trend charts require ordered time periods.'
    if style == 'waterfall' and (plan.group not in ('day','month','week') or plan.intent != 'total'):
        style, reason = 'bar', 'Waterfall requires additive time-period totals.'
    if style in raw_styles and (not rows or plan.intent not in ('total','list')):
        style, reason = 'bar', 'This chart requires individual matching transactions and a total/list request.'
    if style not in {name for name,_ in CHART_PATTERNS}:
        style, reason = 'bar', 'Unrecognized chart type.'
    if style in raw_styles:
        raw = pd.DataFrame(rows)
        raw['value'] = raw['amount'].map(float)
        raw['day'] = pd.to_datetime(raw['transaction_date'])
        raw['month'] = raw['day'].dt.strftime('%Y-%m')
        group = plan.group if plan.group in ('merchant','bank_name','transaction_mode','category') else 'category'
        if style == 'histogram':
            fig = px.histogram(raw, x='value', color='transaction_type', nbins=25, barmode='overlay', labels={'value':'Amount (INR)'})
            fig.update_layout(yaxis_title='Transaction count')
        elif style in ('box','violin'):
            factory = px.box if style == 'box' else px.violin
            fig = factory(raw, x=group, y='value', color='transaction_type', points='outliers' if style=='box' else 'all', labels={'value':'Amount (INR)'})
        elif style == 'scatter':
            fig = px.scatter(raw, x='day', y='value', color='transaction_type', hover_data=['merchant','category'], labels={'day':'Date','value':'Amount (INR)'})
        else:
            # Aggregate exact Decimal amounts before converting to plotting floats.
            cells = defaultdict(lambda: ZERO)
            for r in rows:
                period = r['transaction_date'] if plan.group == 'day' else r['transaction_date'][:7]
                label = str(r[group])
                if plan.kind == 'all': label += ' (' + r['transaction_type'] + ')'
                cells[(period,label)] += Decimal(r['amount'])
            grouped = pd.DataFrame([{'period':m,'group':g,'value':float(v)} for (m,g),v in sorted(cells.items())])
            if style == 'heatmap':
                matrix = grouped.pivot(index='group',columns='period',values='value').fillna(0)
                fig = go.Figure(go.Heatmap(z=matrix.values,x=list(matrix.columns),y=list(matrix.index),colorscale='Blues',colorbar={'title':'INR'}))
                fig.update_layout(xaxis_title='Day' if plan.group=='day' else 'Month',yaxis_title=group)
            else:
                fig = px.bar(grouped,x='period',y='value',color='group',barmode='stack' if style=='stacked_bar' else 'group',labels={'value':'Amount (INR)','period':'Day' if plan.group=='day' else 'Month'})
    elif style in ('pie','donut'):
        fig = px.pie(df,names='label',values='amount',hole=.45 if style=='donut' else 0)
        fig.update_traces(textinfo='percent+label')
    elif style in ('treemap','sunburst'):
        factory = px.treemap if style=='treemap' else px.sunburst
        fig = factory(df,path=['label'],values='amount')
    elif style in ('line','area'):
        if plan.group in ('day','month','week'): df = df.sort_values('label')
        if style=='line': fig = px.line(df,x='label',y='amount',markers=True)
        else: fig = px.area(df,x='label',y='amount')
        fig.update_layout(xaxis_title='Period',yaxis_title=unit)
    elif style == 'waterfall':
        df = df.sort_values('label')
        fig = go.Figure(go.Waterfall(x=df.label.tolist()+['Total'], y=df.amount.tolist()+[0], measure=['relative']*len(df)+['total']))
        fig.update_layout(xaxis_title='Period',yaxis_title=unit)
    else:
        fig = px.bar(df,x='amount',y='label',orientation='h',hover_data=['count'] if 'count' in df else None)
        fig.update_layout(xaxis_title=unit,yaxis_title=None,yaxis_autorange='reversed')
    title = 'Private Finance AI | ' + ('Financial dashboard' if dashboard else style.replace('_',' ').title()+' analysis')
    if dashboard:
        title += '<br><sup>'+html_escape(' | '.join(f'{k}: {v}' for k,v in list(result['metrics'].items())[:3]))+'</sup>'
    if reason:
        result['chart_note'] = f'{original} → {style}: {reason}'
        title += '<br><sup>'+html_escape(reason)+'</sup>'
    if result.get('chart_warning'):
        title += '<br><sup>Shares of displayed values only; see interpretation warning.</sup>'
    height = min(1200,max(460, len(df)*28+180)) if style=='bar' else 540
    fig.update_layout(title={'text':title,'x':.02},template='plotly_white',height=height,margin={'l':45,'r':35,'t':135 if dashboard and result.get('chart_warning') else 105 if dashboard or reason or result.get('chart_warning') else 70,'b':55},legend_title_text='')
    return fig


def save_pdf(result, path, chart_path=None):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image
    styles = getSampleStyleSheet()
    cell = ParagraphStyle('TableCell', parent=styles['BodyText'], fontSize=8, leading=11, wordWrap='CJK')
    def para(value, style='BodyText'):
        return Paragraph(escape(str(value)), styles[style])
    def table(header, records, widths):
        rows = [[Paragraph(escape(str(v)),cell) for v in header]]
        rows += [[Paragraph(escape(str(v)),cell) for v in row] for row in records]
        t = Table(rows, colWidths=widths, repeatRows=1, hAlign='LEFT')
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#DCE8EA')),
                               ('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#F1F5F6')]),
                               ('VALIGN',(0,0),(-1,-1),'TOP'),('BOTTOMPADDING',(0,0),(-1,-1),6),
                               ('LINEBELOW',(0,0),(-1,0),.5,colors.HexColor('#8AA3A7'))]))
        return t
    story = [para('Private Finance AI','Title'), para('Transaction analysis report','Heading2'),
             para(result['source']+' | Snapshot: '+result['loaded_at']), Spacer(1,8),
             para('Question: '+result['question']), para('Scope: '+result['scope']), Spacer(1,8),
             para(result['answer']), Spacer(1,8)]
    if result['metrics']:
        story += [para('Calculations','Heading2'),table(['Metric','Value'],result['metrics'].items(),[265,225]),Spacer(1,10)]
    if result['series']:
        story += [para('Breakdown','Heading2'),table(['Group','Value ('+result['unit']+')','Records'],
                    [(r['label'],f"{r['amount']:,.2f}" if result['unit'] in ('INR','%') else str(r['amount']),r['count']) for r in result['series']],[250,150,90]),Spacer(1,10)]
    if chart_path:
        img=Image(str(chart_path)); scale=min(490/img.imageWidth,330/img.imageHeight)
        img.drawWidth=img.imageWidth*scale; img.drawHeight=img.imageHeight*scale
        story += [img,Spacer(1,10)]
    if result['records']:
        story += [para('Retrieved / displayed records','Heading2'),table(['Date','Merchant','Type','Amount (INR)'],
                  [(r['transaction_date'],r['merchant'],r['transaction_type'],r['amount']) for r in result['records']],[90,210,80,110])]
    if result.get('chart_note'): story += [para(result['chart_note'])]
    if result.get('chart_warning'): story += [para('Visualization warning: '+result['chart_warning'])]
    story += [Spacer(1,10),para(result['note'])]
    SimpleDocTemplate(str(path),pagesize=A4,leftMargin=48,rightMargin=48,topMargin=40,bottomMargin=40).build(story)


# --- Orchestration / conversation / notebook UI ---

def _chart_tasks(question):
    """Separate full chart clauses, not simple lists such as 'pie and bar'."""
    chunks=re.split(r'(?:,\s*|\s+and\s+|;\s*)(?=(?:(?:generate|create|show|plot|draw)\s+)?(?:(?:a|an|the)\s+)?(?:pie|donut|doughnut|bar|line|area|scatter|histogram|box|violin|heatmap|treemap|sunburst|waterfall|stacked bar|grouped bar)\b)',question,flags=re.I)
    if len(chunks)<2: return []
    # Every chart clause must specify its own dataset or grouping. Shared-scope
    # phrasing belongs to the existing multi-chart builder.
    if not all(re.search(r'\b(?:of|for|by|showing|comparing|about)\b',c,re.I) for c in chunks): return []
    if not all(detect_charts(c) for c in chunks): return []
    if len(chunks)>6: raise ValueError('Request at most six independent charts.')
    cleaned=[]
    for c in chunks:
        c=re.sub(r'\b(?:arrange|place|put)\s+(?:them|these|all charts)\s+.*$','',c,flags=re.I)
        c=re.sub(r'\b(?:and\s+)?(?:generate|prepare|export|save|create)\s+(?:a\s+)?(?:pdf(?: report)?|png(?: image)?|image|report)\b','',c,flags=re.I)
        c=re.sub(r'\b(?:side[ -]by[ -]side|next to each other|vertically|horizontally|in a dashboard|in a grid)\b','',c,flags=re.I)
        cleaned.append(c.strip(' ,;.'))
    return cleaned


class FinanceAgent:
    def __init__(self, store, llm, embedding_model, output_dir='finance_reports', now=None):
        self.store=store; self.llm=llm; self.now=now
        self.index=HybridIndex(store.rows,embedding_model)
        self.previous=None
        self.output_dir=Path(output_dir)

    @property
    def previous(self): return self._previous

    @previous.setter
    def previous(self,value):
        self._previous=value
        if value is None: self.previous_tasks=None

    def ask(self, question):
        # Keep independent task scopes explicit and retain the current UI contract.
        try: tasks=_chart_tasks(question)
        except ValueError as e: return {'question':question,'answer':str(e),'error':True,'files':{}}
        if tasks: return self._ask_panels(question,tasks)
        if getattr(self,'previous_tasks',None) and re.fullmatch(r'\s*(?:please\s+)?(?:generate|create|prepare|export|save|download)\s+(?:a\s+)?(?:pdf(?: report)?|report|png(?: image)?|image)(?:\s+please)?[.!?]?\s*',question,re.I):
            return self._ask_panels(question,self.previous_tasks)
        result=self._ask_single(question)
        if not result.get('error'): self.previous_tasks=None
        return result

    def _ask_panels(self,question,tasks):
        now=self.now or today_ist(); plans=[]
        for task in tasks:
            plan=route(task,self.store,None,now)
            if plan.error: return {'question':question,'answer':f'Chart request {task!r}: {plan.error}','error':True,'files':{}}
            if plan.intent=='search' or len(plan.charts)!=1:
                return {'question':question,'answer':'Each independent chart needs one explicit chart type and a structured transaction scope.','error':True,'files':{}}
            plans.append(plan)
        combined_plan=Plan(intent='dashboard',tasks=tuple(plans),charts=tuple(p.chart for p in plans),chart=plans[0].chart,chart_layout='column' if re.search(r'\bvertically\b',question,re.I) else 'row' if re.search(r'\bside[ -]by[ -]side\b',question,re.I) else 'auto',pdf=bool(re.search(r'\b(?:pdf|report)\b',question,re.I)),image=bool(re.search(r'\b(?:png|image|infographic)\b',question,re.I)))
        panels=[]; notes=[]; warnings=[]; answers=[]; metrics={}; series=[]; sources={}; scopes=[]; units=set()
        for i,(task,plan) in enumerate(zip(tasks,plans),1):
            rows=self.store.select(plan); base=None
            if plan.intent=='percentage': base=total(self.store.select(replace(plan,category=None,merchant=None,bank=None,mode=None,include={},exclude={})))
            answer, met, ser, records, unit=calculate(plan,rows,now,base)
            label=f'{i}. {plan.chart.replace("_"," ").title()} — {plan.group or plan.intent}'
            scope=scope_text(plan); scopes.append(f'{label}: {scope}'); answers.append(f'{label}: {answer}'); units.add(unit)
            metrics[f'{label} / scope']=scope
            metrics.update({f'{label} / {k}':v for k,v in met.items()})
            # All mixed-unit values remain in per-panel metrics; do not merge incomparable series.
            series.extend(dict(r,label=f'{i}: {r["label"]}') for r in ser)
            sources.update({r['id']:r for r in records})
            sub=dict(plan=plan,series=ser,metrics=met,unit=unit)
            fig=_make_single_figure(sub,rows=rows)
            if fig is not None: panels.append((label,fig))
            else: notes.append(f'{label}: no chart data.')
            if sub.get('chart_warning'): warnings.append(f'{label}: {sub["chart_warning"]}')
            if sub.get('chart_note'): notes.append(f'{label}: {sub["chart_note"]}')
        result=dict(question=question,answer='\n'.join(answers),plan=combined_plan,scope=' | '.join(scopes),source=self.store.label,loaded_at=self.store.loaded_at,metrics=metrics,series=series if len(units)==1 else [],records=list(sources.values()),unit=next(iter(units)) if len(units)==1 else 'mixed',model_status='deterministic multi-task calculations',raw_model_output='',note='Independent chart scopes; panels can overlap. Do not add their totals together. Recorded debits/credits are not necessarily true spending/income. Each calculation uses all matching rows.',files={},figure=None,error=False)
        if warnings: result['chart_warning']=' | '.join(warnings)
        if notes: result['chart_note']=' | '.join(notes)
        if panels: result['figure']=_combine_panels(result,panels,notes,warnings)
        self._export_result(result,combined_plan,rows=None,independent=True)
        self.previous=None # no ambiguous single previous plan for independent charts
        self.previous_tasks=tasks
        return result

    def _ask_single(self, question):
        now=self.now or today_ist()
        p=route(question,self.store,self.previous,now)
        if p.error: return {'question':question,'answer':p.error,'error':True,'files':{}}
        # For similarity, do not restrict to a literal merchant/category unless asked explicitly.
        if p.intent=='search':
            if not re.search(r'\bcategory\b',p.search_text,re.I): p.category=None; p.include.pop('category',None)
            if not re.search(r'\bmerchant\b',p.search_text,re.I): p.merchant=None; p.include.pop('merchant',None)
        rows=self.store.select(p)
        if p.intent=='search':
            records=self.index.search(p.search_text or question,rows,top_k=min(p.limit,5))
            canonical=f'Found {len(records)} ranked candidate transactions from {len(rows)} filtered records. Relevance is approximate; these are not an exhaustive expense total.'
            metrics={}; series=[]; unit='INR'
        else:
            denominator=None
            if p.intent=='percentage':
                reference=replace(p,category=None,merchant=None,bank=None,mode=None,include={},exclude={})
                denominator=total(self.store.select(reference))
            canonical,metrics,series,records,unit=calculate(p,rows,now,denominator)
        # Only generate with exact, verified SQL/calculation output or retrieved candidates.
        answer, model_status, raw = grounded_answer(self.llm,question,canonical,records)
        note=('Amounts describe recorded INR debits and credits, not verified spending or income. '
              'Transfers, refunds and credit-card repayments may distort totals; duplicate economics are not reconciled. '
              'Search is approximate. Tables may display a subset of records; structured totals use all matched rows. Same-day records are ordered by ID, not time.')
        if self.store.excluded: note+=' Excluded rows: '+str(dict(self.store.excluded))+'.'
        result=dict(question=question,answer=answer,plan=p,scope=scope_text(p),source=self.store.label,
                    loaded_at=self.store.loaded_at,metrics=metrics,series=series,records=records,unit=unit,
                    model_status=model_status,raw_model_output=raw,note=note,files={},figure=None,error=False)
        if p.chart or p.pdf or p.image:
            result['figure']=make_figure(result,rows=rows if p.intent!='search' else None)
            self._export_result(result,p,rows)
        self.previous=p
        return result

    def _export_result(self,result,p,rows=None,independent=False):
        if p.pdf or p.image:
            self.output_dir.mkdir(parents=True,exist_ok=True)
            stem=datetime.now(IST).strftime('%Y%m%d_%H%M%S')+'_'+uuid4().hex[:8]
            chart_path=None
            # Interactive charts do not need Chrome. Export only when a file is requested.
            if result['figure'] is not None and (p.pdf or p.image):
                try:
                    chart_path=self.output_dir/f'{stem}_chart.png'
                    _write_chart_image(result['figure'],chart_path)
                    result['files']['chart']=chart_path
                except Exception as exc:
                    chart_path=None
                    result['note']+=f' PNG export unavailable ({type(exc).__name__}); install Kaleido and Chrome. Interactive chart remains available.'
            if p.image and result['figure'] is not None:
                path=self.output_dir/f'{stem}_dashboard.png'
                try:
                    dashboard_figure = result['figure'] if independent else make_figure(result,dashboard=True,rows=rows)
                    if dashboard_figure is not None:
                        _write_chart_image(dashboard_figure,path)
                        result['files']['image']=path
                except Exception as exc:
                    result['note']+=f' Dashboard PNG unavailable ({type(exc).__name__}).'
            if p.pdf:
                path=self.output_dir/f'{stem}_report.pdf'
                save_pdf(result,path,chart_path)
                result['files']['pdf']=path
            if p.image and result['figure'] is None: result['note']+=' No image generated because no valid numeric chart is available.'


def create_agent(use_postgres=False, model_path=None, llm=None, embedding_model=None, output_dir='finance_reports'):
    if use_postgres:
        dsn=os.getenv('DATABASE_URL')
        if not dsn: raise ValueError('Set DATABASE_URL to your read-only PostgreSQL SSL connection string.')
        records=load_postgres(dsn); label='POSTGRES TRANSACTIONS (read-only snapshot)'
    else: records=sample_transactions(); label='SYNTHETIC SAMPLE DATA'
    store=Snapshot(records,label)
    llm=llm if llm is not None else load_llm(model_path)
    embedding_model=embedding_model if embedding_model is not None else load_embeddings()
    print(f'{label}: {len(store.rows)} valid INR rows. Exclusions: {dict(store.excluded)}')
    return FinanceAgent(store,llm,embedding_model,output_dir)


def show_result(result, debug=False):
    from IPython.display import display, FileLink
    print(result['answer'])
    if result['error']: return
    print('\nSource:',result['source'],'\nScope:',result['scope'],'\nModel:',result['model_status'])
    if result['metrics']: display(pd.DataFrame(result['metrics'].items(),columns=['Metric','Value']))
    if result['series']: display(pd.DataFrame(result['series']))
    if result['records']: display(pd.DataFrame(result['records']))
    if result.get('chart_note'): print('Chart:', result['chart_note'])
    if result.get('chart_warning'): print('Visualization warning:', result['chart_warning'])
    if result.get('figure') is not None: result['figure'].show()
    for name,path in result['files'].items():
        print(name.upper()+':'); display(FileLink(str(path)))
    print('\nNote:',result['note'])
    if debug: print('\nRaw GPT-2 output (unverified):',result['raw_model_output'])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--postgres',action='store_true')
    parser.add_argument('--model-path')
    parser.add_argument('--output-dir',default='finance_reports')
    args=parser.parse_args()
    agent=create_agent(args.postgres,args.model_path,output_dir=args.output_dir)
    print('Ask about your transactions. Type exit to quit or reset to clear conversation.')
    while True:
        try: question=input('\nYou: ').strip()
        except (EOFError,KeyboardInterrupt): break
        if question.lower() in ('exit','quit'): break
        if question.lower()=='reset': agent.previous=None; continue
        if not question: continue
        try:
            result=agent.ask(question)
            print('AI:',result['answer'])
            if result['error']: continue
            print('Scope:',result['scope'],'\nModel:',result['model_status'])
            if result['metrics']: print(pd.DataFrame(result['metrics'].items(),columns=['Metric','Value']).to_string(index=False))
            if result['series']: print(pd.DataFrame(result['series']).to_string(index=False))
            if result['records']: print(pd.DataFrame(result['records']).to_string(index=False))
            if result.get('chart_note'): print('Chart:', result['chart_note'])
            if result.get('chart_warning'): print('Visualization warning:', result['chart_warning'])
            if result.get('figure') is not None: result['figure'].show()
            for name,path in result['files'].items(): print(name.upper(),path.resolve())
            print('Note:',result['note'])
        except Exception as exc: print(f'Could not complete this request: {type(exc).__name__}: {exc}')


if __name__=='__main__':
    main()
