"""Best-effort public merchant lookup. Never pass a bank message or VPA here."""
import html
import logging
import os
import re
import threading
import time
import unicodedata
from urllib.parse import urlparse


log = logging.getLogger(__name__)

# Extend these business activity phrases, not individual merchant names.
CATEGORY_TERMS = {
    'logistics': ('logistics', 'courier service', 'parcel delivery', 'express delivery', 'freight forwarding', 'shipping company', 'last mile delivery'),
    'food': ('restaurant', 'food delivery', 'cafe', 'coffee shop', 'bakery', 'fast food', 'catering service'),
    'grocery': ('supermarket', 'grocery store', 'grocery delivery', 'groceries', 'hypermarket'),
    'fuel': ('petrol station', 'fuel station', 'gas station', 'filling station', 'petroleum retail'),
    'health': ('hospital', 'pharmacy', 'medical clinic', 'diagnostic centre', 'healthcare provider', 'dental clinic'),
    'shopping': ('online marketplace', 'online shopping', 'clothing store', 'fashion retailer', 'electronics retailer', 'department store'),
    'transport': ('ride hailing', 'taxi service', 'cab service', 'railway', 'airline', 'bus service'),
    'education': ('university', 'school', 'college', 'educational institution', 'online learning'),
    'utilities': ('electricity distribution', 'water supply', 'internet service provider', 'telecommunications operator', 'mobile network operator'),
    'entertainment': ('cinema', 'movie theatre', 'video streaming', 'music streaming', 'amusement park'),
    'insurance': ('insurance company', 'insurance provider', 'life insurance', 'health insurance'),
    'travel': ('hotel chain', 'hotel booking', 'travel agency', 'resort', 'tour operator'),
}
_CACHE = {}
_LOCK = threading.Lock()
_CACHE_TTL = 7 * 24 * 60 * 60
_CACHE_LIMIT = 1024


def _normalize(value):
    value = unicodedata.normalize('NFKC', html.unescape(str(value))).casefold()
    value = re.sub(r'<[^>]*>', ' ', value)
    return ' '.join(re.findall(r'[^\W_]+', value, flags=re.UNICODE))


def _public_name(merchant):
    if not isinstance(merchant, str):
        return None
    merchant = unicodedata.normalize('NFKC', merchant).strip()
    # Fail closed on identifiers, URLs, control characters, masked VPAs,
    # and full message-like inputs. This cannot identify all private names.
    if not 3 <= len(merchant) <= 80 or re.search(r'[@*:/\\\d\r\n]', merchant):
        return None
    if not re.fullmatch(r"[^\W\d_][\w .&'’()-]*", merchant, re.UNICODE):
        return None
    if len(merchant.split()) > 8:
        return None
    if _normalize(merchant) in {'unknown', 'none', 'null', 'bank', 'hdfc bank', 'upi', 'transfer'}:
        return None
    return merchant


def _contains(text, phrase):
    return f' {_normalize(phrase)} ' in f' {text} '


def classify_search_results(merchant, results):
    """Require merchant identity and corroboration; abstain on close scores."""
    name = _normalize(merchant)
    scores = {}
    domains_by_category = {}
    seen_domains = set()
    for item in results:
        if not isinstance(item, dict):
            continue
        title = _normalize(item.get('title', ''))
        body = _normalize(item.get('body', ''))
        url = str(item.get('href', ''))
        try:
            parsed = urlparse(url)
            if parsed.scheme not in ('https', 'http'):
                continue
            host = (parsed.hostname or '').removeprefix('www.')
        except ValueError:
            continue
        if not host or host in seen_domains or not _contains(title, name):
            continue
        seen_domains.add(host)
        for category, terms in CATEGORY_TERMS.items():
            hits = sum(2 if _contains(title, term) else 1 if _contains(body, term) else 0 for term in terms)
            if hits:
                scores[category] = scores.get(category, 0) + min(hits, 4)
                domains_by_category.setdefault(category, set()).add(host)
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)
    best, score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    # A merchant's business category is not necessarily the purchase category.
    if len(domains_by_category[best]) < 2 or score < 3 or score - runner_up < 2:
        return None
    return best


def search_merchant_category(merchant):
    """Call only for a verified public business name; no paid API required."""
    if os.getenv('MERCHANT_WEB_SEARCH', 'false').lower() not in {'1', 'true', 'yes'}:
        return None
    merchant = _public_name(merchant)
    if not merchant:
        return None
    key = _normalize(merchant)
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and cached[0] > now:
            return cached[1]
    try:
        from ddgs import DDGS
        # Google's backend is a best-effort IPv6 candidate, not a supported
        # official Google Search API. Other backends may be IPv4-only.
        results = DDGS(timeout=5).text(
            f'"{merchant}" company business services India',
            region='in-en', max_results=8,
            backend=os.getenv('MERCHANT_SEARCH_BACKEND', 'google,wikipedia'),
        )
        category = classify_search_results(merchant, results)
    except Exception as exc:
        # Do not log the query or raw exception (which may contain a URL).
        log.warning('Merchant web lookup unavailable (%s)', type(exc).__name__)
        return None
    # Only cache successful classifications; no persistent feedback is written.
    if category:
        with _LOCK:
            if len(_CACHE) >= _CACHE_LIMIT:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = (time.monotonic() + _CACHE_TTL, category)
    return category

