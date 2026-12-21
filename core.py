"""Core logic: model (LangChain LlamaCpp), balance-alert rules, validation, Excel storage."""
import json
import os
import re
import threading
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlparse
from dotenv import load_dotenv
from decimal import Decimal, InvalidOperation
from learning import lookup_category
from merchant_search import search_merchant_category

load_dotenv()
# ----------------------------------------------------------------------------
# Settings (override with Space "Variables and secrets")
# ----------------------------------------------------------------------------
GGUF_PATH = os.environ.get("GGUF_PATH", "")
path = os.environ.get("MODEL_URL", "")          # one or more comma-separated links, tried in order (GitHub raw/blob links or Hugging Face resolve links)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")    # only if the GitHub repo is private
XLSX_NAME = os.environ.get("XLSX_NAME", "bank_messages.xlsx")
HF_DATASET_REPO = os.environ.get("HF_DATASET_REPO", "")   # optional private dataset repo used as a backup of the sheet
HF_TOKEN = os.environ.get("HF_TOKEN", "")


def extract_transaction_amount(message):

    message = message.replace("**", "")
    message = re.sub(r"\s+", " ", message).strip()

    currency = r"(?:Rs\.?|INR|₹)\s*"
    amount = r"(\d[\d,]*(?:\.\d{1,2})?)(?![\d,]|\.\d)"

    keywords = (
        r"(?:debited|credited|sent|received|paid|spent|"
        r"withdrawn|transferred|charged|deducted|deposited|"
        r"refunded)"
    )

    patterns = [

        # Rs.1156.20 has been debited
        rf"{currency}{amount}\s+"
        rf"(?:(?:has\s+been|have\s+been|is|was|were)\s+)?"
        rf"(?:(?:successfully)\s+)?{keywords}\b",

        # Sent Rs.80.00 / Received INR 500
        rf"\b{keywords}\s+"
        rf"(?:(?:with|by|of|for)\s+)?{currency}{amount}"
    ]

    amounts = set()

    for pattern in patterns:

        for match in re.finditer(pattern, message, re.I):

            try:
                value = Decimal(
                    match.group(1).replace(",", "")
                )

                if value.is_finite() and value > 0:
                    amounts.add(value)

            except InvalidOperation:
                continue

    # Return only an unambiguous transaction amount
    if len(amounts) == 1:
        return amounts.pop()

    return None

def extract_merchant(message):

    message = message.replace("**", "")
    message = re.sub(r"\s+", " ", message).strip()

    patterns = [

        # UPI VPA with beneficiary name in parentheses
        r"\bVPA\s+[^\s()]*@[^\s()]+\s*\(([^()]+)\)",

        # Credit card transactions
        r"\btowards\s+(.+?)\s+on\s+\d{1,2}\b",

        # Outgoing UPI transactions
        r"\bsent\b.*?\bto\s+(.+?)\s+on\s+\d{1,2}\b",

        # Paid transactions
        r"\bpaid\b.*?\bto\s+(.+?)\s+on\s+\d{1,2}\b"
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            message,
            re.IGNORECASE
        )

        if match:
            return match.group(1).strip()

    return None
def classify_merchant(merchant):

    if not merchant:
        return None

    categories = {
        "fuel": [
            "filling sta",
            "petrol",
            "fuel",
            "indian oil",
            "bharat petroleum",
            "hindustan petroleum"
        ],

        "food": [
            "cafe",
            "restaurant",
            "pizza",
            "bistro",
            "swiggy",
            "zomato",
            "bakery",
            "chat bhandar",
            "chaat",
            "tiffin",
            "biryani",
            "hotel",
            "mess",
            "canteen",
            "food court",
            "sweet shop"
        ],

        "grocery": [
            "supermarket",
            "grocery",
            "dmart"
        ],

        "shopping": [
            "amazon",
            "flipkart",
            "myntra"
        ],

        "health": [
            "hospital",
            "pharmacy",
            "medical"
        ]
    }

    merchant = merchant.lower()

    for category, keywords in categories.items():
        if any(keyword in merchant for keyword in keywords):
            return category

    return None


def data_dir():
    d = os.environ.get("DATA_DIR")
    if not d:
        d = "/data" if os.path.isdir("/data") and os.access("/data", os.W_OK) else "data"
    os.makedirs(d, exist_ok=True)
    return d


def xlsx_path():
    return os.path.join(data_dir(), XLSX_NAME)


# ----------------------------------------------------------------------------
# Model
# ----------------------------------------------------------------------------
_LLM = None
_LLM_LOCK = threading.Lock()
_GEN_LOCK = threading.Lock()      # llama.cpp is not thread-safe: one generation at a time


def _is_gguf(path):
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"GGUF" and os.path.getsize(path) > 1_000_000
    except OSError:
        return False


def _normalize_url(u):
    """A github.com/.../blob/... page link is turned into the raw download link."""
    u = u.strip()
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/blob/(.+)", u)
    return f"https://github.com/{m[1]}/{m[2]}/raw/{m[3]}" if m else u


def _headers_for(url):
    host = urlparse(url).netloc
    if host.endswith("github.com") or host.endswith("githubusercontent.com"):
        return {"Authorization": f"token {GITHUB_TOKEN}"} if GITHUB_TOKEN else {}
    if host.endswith("huggingface.co"):
        return {"Authorization": f"Bearer {HF_TOKEN}"} if HF_TOKEN else {}
    return {}


def _download(url, dest):
    import requests
    tmp = dest + ".part"
    with requests.get(url, headers=_headers_for(url), stream=True, timeout=120, allow_redirects=True) as r:
        r.raise_for_status()
        chunks = r.iter_content(1 << 20)
        first = next(chunks, b"")
        if not first.startswith(b"GGUF"):
            if first.startswith(b"version https://git-lfs"):
                raise RuntimeError("the link returned a Git LFS pointer, not the model "
                                   "(the file was pushed without LFS, or the repo is private)")
            raise RuntimeError(f"the link did not return a GGUF file (starts with {first[:30]!r})")
        with open(tmp, "wb") as f:
            f.write(first)
            for c in chunks:
                f.write(c)
    os.replace(tmp, dest)


def model_status():
    import tempfile
    from pathlib import Path

    if _LLM is not None:
        return "Model loaded and ready"

    if GGUF_PATH and _is_gguf(GGUF_PATH):
        return "Model available locally"

    if path:
        filename = Path(urlparse(path).path).name
        cached_path = Path(tempfile.gettempdir()) / filename

        if _is_gguf(cached_path):
            return (
                f"Cached model "
                f"({cached_path.stat().st_size / 1024**2:.2f} MiB)"
            )

        return "Downloads on first use"

    return "Missing: set MODEL_URL"


def ensure_model(path):
    import tempfile
    from pathlib import Path
    from urllib.parse import urlparse

    # Use configured local model if available
    if GGUF_PATH and _is_gguf(GGUF_PATH):
        return GGUF_PATH

    if not path:
        raise ValueError("MODEL_URL is not configured")

    # Dynamically obtain the model filename
    filename = Path(urlparse(path).path).name

    if not filename.endswith(".gguf"):
        raise ValueError("MODEL_URL must point to a GGUF file")

    model_path = Path(tempfile.gettempdir()) / filename

    # Download only if a valid model is unavailable
    if not _is_gguf(model_path):

        print("Fetching model from GitHub...")

        _download(_normalize_url(path), str(model_path))

        if not _is_gguf(model_path):
            raise ValueError("Invalid GGUF model file")

        print("Model fetched successfully!")

    else:
        print("Using cached model!")

    print(
        f"Model size: "
        f"{model_path.stat().st_size / 1024**2:.2f} MiB"
    )

    return str(model_path)

# def get_llm():
#     global _LLM
#     with _LLM_LOCK:
#         if _LLM is None:
#             from langchain_community.llms import LlamaCpp
#             # _LLM = LlamaCpp(
#             #     model_path=ensure_model(),
#             #     n_ctx=1024,
#             #     n_batch=256,                       # the default (8) makes prompt reading slow
#             #     n_threads=os.cpu_count() or 2,
#             #     max_tokens=200,                    # JSON answers are short; 1000 only invites rambling
#             #     temperature=0,                     # deterministic extraction (0.3 can corrupt numbers)
#             #     verbose=False,
#             # )
#             print("Check #1:", path)
#             _LLM = LlamaCpp(
#                 # Model configuration
#                 model_path=ensure_model(path),
#                 name="Private Finance AI",
#
#                 # Context configuration
#                 n_ctx=1024,
#                 max_tokens=512,
#
#                 # Generation configuration
#                 temperature=0.0,
#                 top_k=40,
#                 top_p=0.95,
#                 seed=42,
#                 repeat_penalty=1.0,
#                 last_n_tokens_size=64,
#
#                 # Hardware configuration
#                 n_threads=4,
#                 n_batch=128,
#                 n_gpu_layers=-1,
#                 use_mmap=True,
#                 use_mlock=False,
#
#                 # Output configuration
#                 echo=False,
#                 streaming=False,
#                 verbose=False,
#                 cache=False
#             )
#         return _LLM

def get_llm():

    global _LLM

    with _LLM_LOCK:

        if _LLM is None:

            from langchain_community.llms import LlamaCpp

            _LLM = LlamaCpp(

                # Model configuration
                model_path=ensure_model(path),
                name="Private Finance AI",

                # Context configuration
                n_ctx=1024,
                max_tokens=256,

                # Generation configuration
                temperature=0.0,
                top_k=40,
                top_p=0.95,
                seed=42,
                repeat_penalty=1.0,
                last_n_tokens_size=64,

                # Hardware configuration
                n_threads=4,
                n_batch=128,
                n_gpu_layers=int(
                    os.environ.get("N_GPU_LAYERS", "0")
                ),
                use_mmap=True,
                use_mlock=False,

                # Output configuration
                echo=False,
                streaming=False,
                verbose=False,
                cache=False
            )

            print("Model loaded successfully!")

        return _LLM


def prompt_of(text):
    return f"{text}\n\n### JSON:\n"


def first_json(text):
    i = text.find("{")
    if i < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[i:])
        return obj
    except json.JSONDecodeError:
        return None


# def run_model(text):
#     llm = get_llm()
#     with _GEN_LOCK:
#         out = llm.invoke(prompt_of(text))
#     return first_json(out)


def run_model(text):

    llm = get_llm()

    # Preserve the original message outside this function
    text = clean_email_text(text)

    # Remove unnecessary URLs
    text = re.sub(r"https?://\S+", " ", text)

    context_limit = llm.client.n_ctx()
    output_budget = llm.max_tokens
    safety_margin = 16

    input_budget = (
        context_limit
        - output_budget
        - safety_margin
    )

    if input_budget <= 0:
        raise ValueError("Invalid model token configuration")

    with _GEN_LOCK:

        tokenizer = llm.client.tokenize

        def count_tokens(value):
            return len(
                tokenizer(
                    value.encode("utf-8"),
                    add_bos=True
                )
            )

        prompt = prompt_of(text)
        original_count = count_tokens(prompt)

        print(
            f"[model] Original input tokens: {original_count}"
        )

        # ------------------------------------------------
        # 1. Prioritize financial content for long emails
        # ------------------------------------------------

        if original_count > input_budget:

            lines = [
                line.strip()
                for line in text.splitlines()
                if line.strip()
            ]

            selected = set()

            financial_pattern = re.compile(
                r"\b(?:debited|credited|sent|paid|spent|"
                r"received|withdrawn|transferred|amount|"
                r"account|merchant|transaction|reference|"
                r"UPI|VPA|balance|HDFC|ICICI|SBI|"
                r"INR|date)\b|₹|Rs\.?",
                re.I
            )

            for i, line in enumerate(lines):

                if financial_pattern.search(line):

                    # Preserve surrounding lines
                    for j in range(
                        max(0, i - 1),
                        min(len(lines), i + 2)
                    ):
                        selected.add(j)

            if selected:

                text = "\n".join(
                    lines[i] for i in sorted(selected)
                )

            prompt = prompt_of(text)

        # ------------------------------------------------
        # 2. Enforce the actual model token budget
        # ------------------------------------------------

        if count_tokens(prompt) > input_budget:

            suffix_tokens = count_tokens(prompt_of(""))

            text_budget = input_budget - suffix_tokens

            if text_budget <= 0:
                return None

            message_tokens = tokenizer(
                text.encode("utf-8"),
                add_bos=False
            )[:text_budget]

            while message_tokens:

                trimmed_text = llm.client.detokenize(
                    message_tokens
                ).decode("utf-8", errors="ignore")

                prompt = prompt_of(trimmed_text)

                if count_tokens(prompt) <= input_budget:
                    break

                message_tokens = message_tokens[:-1]

            if not message_tokens:
                return None

        final_count = count_tokens(prompt)

        # Final protection against context overflow
        if final_count + output_budget > context_limit:
            raise ValueError("Model context budget exceeded")

        print(
            f"[model] Final input tokens: {final_count}"
        )

        print(
            f"[model] Output token budget: {output_budget}"
        )

        print(
            f"[model] Context limit: {context_limit}"
        )

        out = llm.invoke(prompt)

    result = first_json(out)

    if isinstance(result, dict):
        print("[model] JSON extraction successful")
    else:
        print("[model] JSON extraction failed")

    return result


# ----------------------------------------------------------------------------
# Key names: the model may use different names than the sheet; map everything to one set
# ----------------------------------------------------------------------------
CANDIDATES = {
    "amount": ["amount"],
    "type": ["type", "transaction_type"],
    "bank": ["bank", "bank_name"],
    "account": ["account", "account_number", "account_last4", "account_no"],
    "merchant": ["merchant"],
    "category": ["category"],
    "reference": ["reference", "reference_number", "ref_no", "ref"],
    "balance": ["balance", "available_balance"],
    "date": ["date", "transaction_date"],
}
_INV = {name: canon for canon, names in CANDIDATES.items() for name in names}


def to_canonical(d):
    return {_INV.get(k, k): v for k, v in d.items()}


# ----------------------------------------------------------------------------
# Rules
# ----------------------------------------------------------------------------
DEBIT = re.compile(r"\b(debited|spent|paid|sent|withdrawn|withdrawal|purchase|transferred|EMI|charged|deducted)\b", re.I)
CREDIT = re.compile(r"\b(credited|received|refund|reversal|deposited|deposit)\b", re.I)
CURRENCY = re.compile(r"(?:rs\.?|inr|₹)\s*[\d,]+", re.I)
BAL_KW = re.compile(r"\b(avail(?:able)?\.?\s*bal(?:ance)?|avl\.?\s*bal(?:ance)?|a/?c\.?\s*bal(?:ance)?|balance)\b", re.I)
BAL_AMT = re.compile(r"(?:INR|Rs\.?|₹)\s*([\d,]+(?:\.\d+)?)", re.I)
ACCT = re.compile(r"[Xx*]{2,}(\d{3,4})")
BANK_NAME = re.compile(r"\b(HDFC|SBI|ICICI|Axis|Kotak|PNB|Canara|Union|IDFC|Yes Bank|Federal|IndusInd|Bank of Baroda|BOB)\b", re.I)
DATE_RE = re.compile(r"(\d{1,2}[-/][A-Za-z]{3}[-/]\d{2,4}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})")


def parse_date(s):
    for fmt in ("%d-%b-%y", "%d-%b-%Y", "%d/%b/%y", "%d/%b/%Y",
                "%d-%m-%y", "%d-%m-%Y", "%d/%m/%y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.title(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def parse_balance_alert(msg):
    if not BAL_KW.search(msg):
        return None
    amt = BAL_AMT.search(msg)
    if not amt:
        return None
    acct, bank, dt = ACCT.search(msg), BANK_NAME.search(msg), DATE_RE.search(msg)
    return {"message_type": "balance_alert",
            "bank": bank.group(1).upper() if bank else None,
            "account": acct.group(1) if acct else None,
            "balance": float(amt.group(1).replace(",", "")),
            "date": parse_date(dt.group(1)) if dt else None}


def numbers_in(text):
    out = []
    for n in re.findall(r"\d[\d,]*\.?\d*", text):
        try:
            out.append(float(n.replace(",", "")))
        except ValueError:
            pass
    return out


def validate_transaction(data, message):

    if not isinstance(data, dict) or not data:
        return None, "empty model response"

    data = dict(data)

    # ------------------------------------------------
    # 1. Validate and correct transaction amount
    # ------------------------------------------------

    actual_amount = extract_transaction_amount(message)

    try:
        predicted_amount = Decimal(str(data.get("amount")))

        if not predicted_amount.is_finite():
            predicted_amount = None

    except (InvalidOperation, TypeError, ValueError):
        predicted_amount = None

    if actual_amount is not None:

        if predicted_amount != actual_amount:

            print(
                f"Amount corrected: "
                f"{predicted_amount} -> {actual_amount}"
            )

        data["amount"] = float(actual_amount)

    else:

        return None, "Unable to verify transaction amount"

    # ------------------------------------------------
    # 2. Validate transaction type
    # ------------------------------------------------

    has_d = bool(DEBIT.search(message))
    has_c = bool(CREDIT.search(message))

    if has_d and not has_c:
        data["type"] = "debit"

    elif has_c and not has_d:
        data["type"] = "credit"

    else:
        return None, "Transaction type unclear"

    # ------------------------------------------------
    # 3. Validate and correct merchant
    # ------------------------------------------------

    actual_merchant = extract_merchant(message)

    if actual_merchant:

        if data.get("merchant") != actual_merchant:

            print(
                f"Merchant corrected: "
                f"{data.get('merchant')} -> {actual_merchant}"
            )

        data["merchant"] = actual_merchant

    elif data.get("merchant"):

        merchant = str(data["merchant"]).strip()
        if merchant.lower() not in message.lower():
            data["merchant"] = None
            data["category"] = None
            data["is_p2m"] = None


    # ------------------------------------------------
    # 4. Correct and verify merchant category
    # ------------------------------------------------

    from learning import lookup_category
    from merchant_search import search_merchant_category

    merchant = actual_merchant
    transaction_type = data.get("type")
    predicted_category = data.get("category")

    is_business = (
        str(data.get("is_p2m")).strip().lower() == "true"
    )

    actual_category = None
    category_source = "unverified"

    # 1. User-approved merchant memory
    if merchant:
        actual_category = lookup_category(
            merchant,
            transaction_type
        )

        if actual_category:
            category_source = "merchant_learning"

    # 2. Existing keyword classification
    if not actual_category:
        actual_category = classify_merchant(merchant)

        if actual_category:
            category_source = "keyword"

    # 3. Web-based merchant classification
    if (
        not actual_category
        and merchant
        and transaction_type == "debit"
        and is_business
    ):
        actual_category = search_merchant_category(
            merchant
        )

        if actual_category:
            category_source = "web_search"

    # 4. Do not retain an unverified GPT-2 category
    # for an independently identified business payment.
    if actual_category:
        data["category"] = actual_category

    elif merchant and is_business and transaction_type == "debit":
        data["category"] = None

    else:
        data["category"] = predicted_category
        category_source = "model_unverified"

    print(
        f"[Category] "
        f"Predicted: {predicted_category} | "
        f"Final: {data.get('category')} | "
        f"Source: {category_source}"
    )



    # 5. Correct explicit account suffix, date and UPI mode.
    account_match = re.search(
        r"\b(?:account|a/c|acct)\s+ending\s+(?:in\s+)?(\d{3,4})\b", message, re.I
    )
    if account_match:
        data["account"] = account_match.group(1)

    date_match = re.search(r"\bon\s+(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})\b", message, re.I)
    if date_match:
        verified_date = parse_date(date_match.group(1))
        if verified_date:
            # Preserve a model-provided time only if the message contains it;
            # otherwise the verified date is sufficient for a date-only alert.
            if not re.search(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", message):
                data["date"] = verified_date

    if re.search(r"\b(?:UPI|VPA)\b", message, re.I):
        data["transaction_mode"] = "UPI"

    return data, None

def process_text(message):

    message = message.strip()

    if DEBIT.search(message) or CREDIT.search(message):

        if not CURRENCY.search(message):
            return {"message_type": "other"}

        data = run_model(message)

        if not isinstance(data, dict) or not data:

            return {
                "message_type": "needs_review",
                "reason": "Model failed to generate valid JSON"
            }

        data, why = validate_transaction(
            to_canonical(data),
            message
        )

        if data is None:

            return {
                "message_type": "needs_review",
                "reason": why
            }

        data["message_type"] = "transaction"

        return data

    return parse_balance_alert(message) or {
        "message_type": "other"
    }

# ----------------------------------------------------------------------------
# Email text cleaning: keep only the sentences that matter (emails are long, the model is small)
# ----------------------------------------------------------------------------
class _Strip(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        if tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html):
    p = _Strip()
    p.feed(html)
    return "".join(p.parts)


# def clean_email_text(body, max_chars=700):
#     text = body.replace("\xa0", " ").replace("\r", "")
#     text = re.sub(r"[ \t]+", " ", text)
#     pieces = []
#     for line in text.split("\n"):
#         pieces += re.split(r"(?<=[.!?])\s+(?=[A-Z])", line.strip())
#     keep = [s.strip() for s in pieces
#             if s.strip() and (DEBIT.search(s) or CREDIT.search(s) or CURRENCY.search(s) or BAL_KW.search(s))]
#     return " ".join(keep[:4])[:max_chars].strip()
# def clean_email_text(body, max_chars=None):
#
#     text = body.replace("\xa0", " ")
#     text = text.replace("\r\n", "\n")
#     text = text.replace("\r", "\n")
#     text = text.replace("**", "")
#
#     return text.strip()



def clean_email_text(body, max_chars=None):

    if not body:
        return ""

    text = str(body)

    # Convert HTML if required
    if re.search(
        r"<(?:html|body|table|div|td|p|br)\b",
        text,
        re.I
    ):
        text = html_to_text(text)

    # Normalize whitespace characters
    text = text.replace("\xa0", " ")
    text = text.replace("\r\n", "\n")
    text = text.replace("\r", "\n")

    # Remove invisible characters
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)

    # Normalize each line independently
    lines = []

    for line in text.splitlines():

        line = re.sub(r"[ \t]+", " ", line).strip()

        if line:
            lines.append(line)

    # Preserve all non-empty lines
    text = "\n".join(lines)

    return text.strip()


# ----------------------------------------------------------------------------
# Excel storage: the file and its sheets are created on the first insert
# ----------------------------------------------------------------------------
TX_COLS = ["date", "received_at", "type", "amount", "bank", "account", "merchant", "category",
           "reference", "balance", "sender", "subject", "message_id", "message"]
BAL_COLS = ["date", "received_at", "bank", "account", "balance", "sender", "subject", "message_id", "message"]
REV_COLS = ["received_at", "reason", "sender", "subject", "message_id", "message"]
SHEETS = {"transactions": ("transaction", TX_COLS),
          "balances": ("balance_alert", BAL_COLS),
          "needs_review": ("needs_review", REV_COLS)}
_XLSX_LOCK = threading.Lock()


def _backup_up(path):
    if not (HF_DATASET_REPO and HF_TOKEN):
        return
    try:
        from huggingface_hub import HfApi
        HfApi().upload_file(path_or_fileobj=path, path_in_repo=os.path.basename(path),
                            repo_id=HF_DATASET_REPO, repo_type="dataset", token=HF_TOKEN)
    except Exception as e:                       # backup must never break the pipeline
        print("backup upload failed:", e)


def restore_backup():
    """Call once at startup: if the local sheet is missing, pull the backup copy."""
    path = xlsx_path()
    if os.path.exists(path) or not (HF_DATASET_REPO and HF_TOKEN):
        return
    try:
        from huggingface_hub import hf_hub_download
        hf_hub_download(repo_id=HF_DATASET_REPO, filename=os.path.basename(path),
                        repo_type="dataset", token=HF_TOKEN, local_dir=os.path.dirname(path))
    except Exception as e:
        print("no backup restored:", e)


def _open_book(path):
    from openpyxl import Workbook, load_workbook
    if os.path.exists(path):
        wb = load_workbook(path)
    else:
        wb = Workbook()
        wb.remove(wb.active)
    for name, (_, cols) in SHEETS.items():
        if name not in wb.sheetnames:
            wb.create_sheet(name).append(cols)
    return wb


def append_rows(rows):
    """Append rows to the right sheet; creates the workbook on first use. Returns counts."""
    counts = {k: 0 for k in SHEETS}
    if not rows:
        return counts
    path = xlsx_path()
    with _XLSX_LOCK:
        wb = _open_book(path)
        for r in rows:
            for name, (mtype, cols) in SHEETS.items():
                if r.get("message_type") == mtype:
                    wb[name].append([r.get(c) for c in cols])
                    counts[name] += 1
        wb.save(path)
    _backup_up(path)
    return counts


def known_message_ids():
    path = xlsx_path()
    ids = set()
    if not os.path.exists(path):
        return ids
    with _XLSX_LOCK:
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True)
        for name, (_, cols) in SHEETS.items():
            if name in wb.sheetnames and "message_id" in cols:
                idx = cols.index("message_id")
                for row in wb[name].iter_rows(min_row=2, values_only=True):
                    if len(row) > idx and row[idx]:
                        ids.add(row[idx])
        wb.close()
    return ids


def load_frames():
    import pandas as pd
    path = xlsx_path()
    if not os.path.exists(path):
        return {name: pd.DataFrame(columns=cols) for name, (_, cols) in SHEETS.items()}
    with _XLSX_LOCK:
        return pd.read_excel(path, sheet_name=None)
