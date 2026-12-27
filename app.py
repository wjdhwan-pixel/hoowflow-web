# -*- coding: utf-8 -*-
"""HookFlow backend — reads a real product URL and generates localized
hooks, a 25s UGC script and a competitor pain-point matrix.

Routes
------
GET  /                  index.html (single-page frontend; also /index.html)
GET  /healthz           {"ok": true} for hosting health checks
GET  /api/load          fixed JSON (no timestamps / random values)
POST /api/analyze-url   {"url": "...", "lang": "en|ko|ja|zh|ar|es|fr|de", "channel": "all|reels|tiktok|shorts|threads|shopping|amazon|tiktok_shop|x", "prompt": "optional custom instructions (max 400 chars)"}
POST /api/contact       {"name", "email", "topic", "message"} → ticket HF-YYYYMMDD-XXXX
GET  /api/waitlist      aggregate beta waitlist counters (no emails)
POST /api/waitlist      {"event": "click|signup", "plan": "growth|scale|free|undecided", "email": "...", "cycle": "monthly|annual", "lang": "en|..."} → records demand-test clicks and beta waitlist emails in waitlist.json
GET  /api/stats         current-session counters JSON (analyze count by mode, waitlist signups/clicks, permanent-log deliveries)

Permanent log (PERMANENT_LOG_WEBHOOK env var): when set to a Google Apps Script
web-app URL backed by a Google Sheet, every successful POST /api/analyze-url and
every POST /api/waitlist (signup and click) is also posted there from a
background thread (5 s timeout) so it survives free-host restarts. The Apps
Script side appends the event to the sheet (Waitlist / Usage / Clicks tabs). On
a waitlist signup it also emails wndhks95@gmail.com right away through MailApp.
waitlist.json is still written exactly as before, and GET /api/stats reports
the delivery counters. The webhook URL contains a shared key, so it is never
returned by any route (only permanent_log_configured: true/false).

Optional AI copy: when ANTHROPIC_API_KEY is set (preferred), the response copy is
written live by Claude via the Anthropic Messages API (model claude-haiku-4-5 by
default, override with ANTHROPIC_MODEL). When only OPENAI_API_KEY is set, it uses
OpenAI gpt-4o-mini (json_object, timeout 8 s). On any failure it falls back to the
deterministic rule engine, and the response says which one ran via ai_model
("claude-…", "gpt-4o-mini" or "fallback-rules"). API keys never leave the server
and are never returned or logged.

Per-IP free limit: POST /api/analyze-url allows DAILY_IP_LIMIT (env, default 5)
real AI generations per client IP (X-Forwarded-For first hop, else remote_addr)
in a sliding 24-hour window. Only actual AI calls (AI cache miss) are counted;
over the limit it answers HTTP 429 {"error": "rate_limit", "message": ...} and
never calls Claude/OpenAI. /healthz, /api/load and /api/waitlist are not limited.

Only Flask, requests and the Python standard library are used.
"""

import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urlparse, unquote, urljoin

import requests
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WAITLIST_FILE = os.environ.get("WAITLIST_FILE", "").strip() or os.path.join(BASE_DIR, "waitlist.json")
BETA_MODE = os.environ.get("BETA_MODE", "1").strip().lower() not in ("0", "false", "no", "off")

# Permanent log webhook: a Google Apps Script web app (?k=<key>) that appends to a
# Google Sheet and emails wndhks95@gmail.com on waitlist signups. Optional.
PERMANENT_LOG_WEBHOOK = os.environ.get("PERMANENT_LOG_WEBHOOK", "").strip()
PERMANENT_LOG_TIMEOUT = 5

ALLOWED_LANGS = ("en", "ko", "ja", "zh", "ar", "es", "fr", "de")
ALLOWED_CHANNELS = ("all", "reels", "tiktok", "shorts", "threads", "shopping", "amazon", "tiktok_shop", "x")
FETCH_TIMEOUT = 5
MAX_HTML_BYTES = 900000
PROMPT_MAX_CHARS = 400

# 1:1 contact form (POST /api/contact)
CONTACT_SUPPORT_EMAIL = "support@gethookflow.com"
CONTACT_TOPICS = ("general", "billing", "tech", "partner", "other")
CONTACT_MAX_MESSAGE = 2000
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")

# Anthropic Claude (preferred when set). The key never leaves the server and is never returned/logged.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "").strip() or "claude-haiku-4-5-20251001"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_TIMEOUT = 12
ANTHROPIC_MAX_TOKENS = 2048

# OpenAI (optional fallback). The key never leaves the server and is never returned/logged.
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = "gpt-4o-mini"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_TIMEOUT = 8
AI_MODEL_OPENAI = "gpt-4o-mini"
AI_MODEL_FALLBACK = "fallback-rules"
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

# ---------------------------------------------------------------------------
# Per-IP daily AI generation limit (protects the Anthropic/OpenAI bill)
# ---------------------------------------------------------------------------
# Sliding 24-hour window of counted AI calls per client IP. Only requests that
# would make a real (billed) AI call — i.e. an AI cache miss while a provider key
# is configured — are counted. Cache hits, rule-engine-only responses and the
# /healthz, /api/load and /api/waitlist routes are never limited.
# DAILY_IP_LIMIT env var overrides the default of 5; 0 disables the limit.

def _env_nonneg_int(name, default):
    try:
        raw = os.environ.get(name, "").strip()
        return max(0, int(raw)) if raw else default
    except (TypeError, ValueError):
        return default


DAILY_IP_LIMIT = _env_nonneg_int("DAILY_IP_LIMIT", 5)
RATE_LIMIT_WINDOW = 24 * 60 * 60  # seconds (sliding window)
_RATE_LIMIT_MAX_BUCKETS = 10000
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_HITS = {}  # client IP -> [unix timestamps of counted AI calls]


def _rate_now():
    return time.time()


def client_ip():
    """Client IP for rate limiting: first X-Forwarded-For hop (Render proxy), else remote_addr."""
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        first = fwd.split(",")[0].strip()
        if first:
            return first
    return (request.remote_addr or "unknown").strip()


def rate_limit_used(ip, now=None):
    """Number of counted AI generations in this IP's current 24h window."""
    if now is None:
        now = _rate_now()
    cutoff = now - RATE_LIMIT_WINDOW
    return len([t for t in _RATE_LIMIT_HITS.get(ip, []) if t > cutoff])


def rate_limit_reserve(ip):
    """Atomically check the IP's window and record one AI call.

    Returns (allowed, used, retry_after_seconds). When the limit is already reached
    nothing is recorded; allowed is False and retry_after is the seconds until the
    oldest counted call leaves the window.
    """
    limit = DAILY_IP_LIMIT
    if limit <= 0:
        return True, 0, 0
    now = _rate_now()
    cutoff = now - RATE_LIMIT_WINDOW
    with _RATE_LIMIT_LOCK:
        hits = [t for t in _RATE_LIMIT_HITS.get(ip, []) if t > cutoff]
        if len(hits) >= limit:
            _RATE_LIMIT_HITS[ip] = hits
            retry_after = max(1, int(math.ceil(hits[0] + RATE_LIMIT_WINDOW - now)))
            return False, len(hits), retry_after
        hits.append(now)
        _RATE_LIMIT_HITS[ip] = hits
        if len(_RATE_LIMIT_HITS) > _RATE_LIMIT_MAX_BUCKETS:
            # Keep memory bounded: drop the least recently active IP bucket.
            oldest_ip = min(_RATE_LIMIT_HITS, key=lambda k: _RATE_LIMIT_HITS[k][-1])
            if oldest_ip != ip:
                _RATE_LIMIT_HITS.pop(oldest_ip, None)
        return True, len(hits), 0


def reset_rate_limits():
    """Clear every per-IP counter (used by tests)."""
    with _RATE_LIMIT_LOCK:
        _RATE_LIMIT_HITS.clear()


RATE_LIMIT_MESSAGES = {
    "en": "Daily free limit reached ({limit} AI generations per IP in 24 hours). Try again in about {hours}h.",
    "ko": "무료 일일 한도(IP당 24시간 {limit}회)를 초과했습니다. 약 {hours}시간 후에 다시 시도해 주세요.",
    "ja": "1日の無料上限（IPあたり24時間で{limit}回）に達しました。約{hours}時間後に再度お試しください。",
    "zh": "已达到每日免费上限（每个 IP 24 小时内 {limit} 次）。请在约 {hours} 小时后重试。",
    "ar": "تم بلوغ الحد المجاني اليومي ({limit} مرات لكل IP خلال 24 ساعة). يُرجى المحاولة بعد نحو {hours} ساعة.",
    "es": "Se alcanzó el límite gratuito diario ({limit} generaciones por IP en 24 horas). Inténtalo de nuevo en unas {hours} h.",
    "fr": "Limite gratuite quotidienne atteinte ({limit} générations par IP sur 24 h). Réessayez dans environ {hours} h.",
    "de": "Tageslimit erreicht ({limit} kostenlose KI-Generierungen pro IP in 24 Stunden). Versuche es in etwa {hours} h erneut.",
}


def _rate_limit_message(lang, limit, retry_after):
    hours = max(1, int(math.ceil(retry_after / 3600.0)))
    tpl = RATE_LIMIT_MESSAGES.get(lang) or RATE_LIMIT_MESSAGES["en"]
    return tpl.format(limit=limit, hours=hours)


# ---------------------------------------------------------------------------
# /api/load — static, consistent JSON only
# ---------------------------------------------------------------------------

@app.get("/api/load")
def load():
    return jsonify(
        ok=True,
        live_backend=True,
        service="hookflow",
        endpoints=["/api/load", "/api/analyze-url", "/api/contact", "/api/waitlist", "/api/stats"],
        languages=list(ALLOWED_LANGS),
        channels=list(ALLOWED_CHANNELS),
        openai_configured=bool(OPENAI_API_KEY),
        anthropic_configured=bool(ANTHROPIC_API_KEY),
        ai_provider=("anthropic" if ANTHROPIC_API_KEY else ("openai" if OPENAI_API_KEY else AI_MODEL_FALLBACK)),
        beta_mode=BETA_MODE,
        waitlist_file=bool(WAITLIST_FILE),
        permanent_log_configured=bool(PERMANENT_LOG_WEBHOOK),
        daily_ip_limit=DAILY_IP_LIMIT,
        rate_limit_window_seconds=RATE_LIMIT_WINDOW,
    )


# ---------------------------------------------------------------------------
# Current-session stats + permanent log webhook delivery
# ---------------------------------------------------------------------------

_STATS_LOCK = threading.Lock()
_STARTED_AT = time.time()
_STARTED_AT_ISO = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
_STATS = {
    "analyze_total": 0,
    "analyze_live": 0,
    "analyze_cache": 0,
    "analyze_fallback": 0,
    "analyze_ai": 0,
    "analyze_ai_fallback": 0,
    "waitlist_signups": 0,
    "waitlist_clicks": 0,
    "permanent_log_sent": 0,
    "permanent_log_failed": 0,
}


def _stats_inc(key, n=1):
    with _STATS_LOCK:
        _STATS[key] = _STATS.get(key, 0) + n


def _stats_snapshot():
    with _STATS_LOCK:
        return dict(_STATS)


def reset_stats():
    """Zero the session counters (used by tests)."""
    with _STATS_LOCK:
        for key in _STATS:
            _STATS[key] = 0


def _permanent_log(payload):
    """Fire-and-forget POST of one event to the permanent log webhook.

    Runs in a background thread with a 5 s timeout so the user response is never
    slowed down or failed by the webhook. No-op when the env var is not set.
    """
    url = PERMANENT_LOG_WEBHOOK
    if not url:
        return

    def _worker():
        ok = False
        try:
            resp = requests.post(url, json=payload, timeout=PERMANENT_LOG_TIMEOUT)
            ok = resp.status_code < 400
        except requests.RequestException:
            ok = False
        _stats_inc("permanent_log_sent" if ok else "permanent_log_failed")

    try:
        threading.Thread(target=_worker, name="permanent-log", daemon=True).start()
    except Exception:
        _stats_inc("permanent_log_failed")


# ---------------------------------------------------------------------------
# Frontend + health check (for single-service hosting such as Render)
# ---------------------------------------------------------------------------

@app.get("/")
@app.get("/index.html")
def index_page():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/healthz")
def healthz():
    return jsonify(ok=True)


@app.after_request
def _api_cors(resp):
    # Lets the waitlist / analyze API be called from a separately hosted static frontend.
    if request.path.startswith("/api/"):
        resp.headers.setdefault("Access-Control-Allow-Origin", "*")
        resp.headers.setdefault("Access-Control-Allow-Headers", "Content-Type")
        resp.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    return resp


# ---------------------------------------------------------------------------
# URL safety + fetching
# ---------------------------------------------------------------------------

def normalize_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    return url[:2000]


def host_status(url: str) -> str:
    """'ok' (public host), 'unsafe' (private/loopback), 'unresolved' or 'invalid'."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return "invalid"
        host = parsed.hostname or ""
        if not host or "." not in host and host != "localhost":
            # allow punycode / ipv6 literal; plain single-label names are internal
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if host != "localhost":
                    return "invalid"
        if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
            return "unsafe"
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror:
            return "unresolved"
        except Exception:
            return "unresolved"
        ips = set()
        for info in infos:
            try:
                ips.add(info[4][0])
            except Exception:
                pass
        if not ips:
            return "unresolved"
        for ip_str in ips:
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                return "unsafe"
            if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                    or ip.is_multicast or ip.is_unspecified):
                return "unsafe"
        return "ok"
    except Exception:
        return "invalid"


def fetch_html(url: str):
    """Returns (html_text, status_code). html_text is None on network failure.

    Follows up to 5 redirects manually so every hop is re-checked against host_status
    (a public page may not redirect the backend to an internal address). Keeps the
    whole fetch inside ~7.5 s so the request stays well under the 10 s limit.
    """
    deadline = time.monotonic() + 7.5
    current = url
    for _ in range(6):
        try:
            resp = requests.get(
                current,
                timeout=FETCH_TIMEOUT,
                headers={
                    "User-Agent": UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
                allow_redirects=False,
                stream=True,
            )
        except requests.RequestException:
            return None, 0
        status = resp.status_code
        if status in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location") or ""
            try:
                resp.close()
            except Exception:
                pass
            if not loc or time.monotonic() > deadline:
                return "", status
            nxt = urljoin(current, loc)
            if host_status(nxt) != "ok":
                return "", status
            current = nxt
            continue
        try:
            if status != 200:
                return "", status
            chunks = []
            total = 0
            for chunk in resp.iter_content(65536):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_HTML_BYTES or time.monotonic() > deadline:
                    break
            raw = b"".join(chunks)
            enc = resp.encoding or "utf-8"
            try:
                text = raw.decode(enc, errors="replace")
            except LookupError:
                text = raw.decode("utf-8", errors="replace")
            return text, status
        except requests.RequestException:
            return None, status
        finally:
            try:
                resp.close()
            except Exception:
                pass
    return "", 0


# ---------------------------------------------------------------------------
# HTML extraction
# ---------------------------------------------------------------------------

class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.title = []
        self.h1 = []
        self.ld_scripts = []
        self.text_parts = []
        self._text_len = 0
        self._in_title = False
        self._in_h1 = False
        self._in_ld = False
        self._ld_buf = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "meta":
            a = {}
            for k, v in attrs:
                if k:
                    a[k.lower()] = v or ""
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").strip().lower()
            content = a.get("content", "").strip()
            if key and content and key not in self.meta:
                self.meta[key] = content
            return
        if tag == "title":
            self._in_title = True
        elif tag == "h1":
            self._in_h1 = True
        elif tag == "script":
            a = {}
            for k, v in attrs:
                if k:
                    a[k.lower()] = v or ""
            if "ld+json" in a.get("type", "").lower():
                self._in_ld = True
                self._ld_buf = []
            else:
                self._skip += 1
        elif tag in ("style", "noscript", "svg"):
            self._skip += 1

    def handle_startendtag(self, tag, attrs):
        # <meta ... /> etc. — HTMLParser calls handle_startendtag for self-closing tags
        if tag and tag.lower() == "meta":
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag == "h1":
            self._in_h1 = False
        elif tag == "script":
            if self._in_ld:
                self._in_ld = False
                self.ld_scripts.append("".join(self._ld_buf))
                self._ld_buf = []
            elif self._skip > 0:
                self._skip -= 1
        elif tag in ("style", "noscript", "svg") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data):
        if self._in_ld:
            self._ld_buf.append(data)
            return
        if self._skip > 0:
            return
        clean = " ".join(data.split())
        if not clean:
            return
        if self._in_title:
            self.title.append(clean)
        if self._in_h1:
            self.h1.append(clean)
        if self._text_len < 20000:
            self.text_parts.append(clean)
            self._text_len += len(clean) + 1


def _iter_products(node, out):
    if isinstance(node, dict):
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        for x in types:
            if isinstance(x, str) and x.lower() in ("product", "productgroup"):
                out.append(node)
                break
        for v in node.values():
            _iter_products(v, out)
    elif isinstance(node, list):
        for v in node:
            _iter_products(v, out)


def _as_text(v):
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        n = v.get("name")
        return n.strip() if isinstance(n, str) else ""
    if isinstance(v, list) and v:
        return _as_text(v[0])
    return ""


def _offer_price(offers):
    """Return (amount_str, currency) from a schema.org offers blob, if any."""
    candidates = offers if isinstance(offers, list) else [offers]
    for off in candidates:
        if not isinstance(off, dict):
            continue
        cur = off.get("priceCurrency") or off.get("currency") or ""
        price = off.get("price")
        if isinstance(price, dict):
            price = price.get("value") or price.get("amount")
        if price in (None, ""):
            price = off.get("lowPrice") or off.get("highPrice")
        if isinstance(off, dict) and "offers" in off:
            sub_p, sub_c = _offer_price(off.get("offers"))
            if sub_p:
                return sub_p, sub_c or cur
        if price not in (None, ""):
            return str(price), str(cur or "")
    return "", ""


def _clean_pct(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _strip_site_suffix(title: str) -> str:
    t = _clean_pct(title)
    if not t:
        return ""
    for sep in (" | ", " — ", " – ", " - ", " :: "):
        if sep in t:
            head = t.split(sep)[0].strip()
            if len(head) >= 3:
                t = head
    return t.strip(" -–—|·")


CATEGORY_KEYWORDS = {
    "skincare": [
        "skincare", "skin care", "serum", "cream", "moisturizer", "moisturiser", "cleanser",
        "toner", "sunscreen", "spf", "retinol", "vitamin c", "hyaluronic", "niacinamide",
        "exfoliant", "exfoliator", "acne", "blemish", "wrinkle", "wrinkles", "glass skin",
        "pdrn", "peptide", "peptides", "essence", "face mask", "mask", "ceramide", "ceramides",
        "collagen", "lotion", "micellar", "lip balm", "eye cream", "body lotion", "cleansing",
        "세럼", "크림", "스킨", "토너", "보습", "선크림", "앰플", "피부",
    ],
    "beauty": [
        "lipstick", "mascara", "eyeliner", "foundation", "concealer", "palette", "eyeshadow",
        "blush", "highlighter", "makeup", "cosmetics", "fragrance", "perfume", "nail polish",
        "brow", "tint", "lip gloss", "lip tint", "beauty", "컨실러", "파운데이션", "립스틱",
        "화장품", "뷰티", "향수",
    ],
    "supplement": [
        "supplement", "supplements", "vitamin", "vitamins", "magnesium", "capsule", "capsules",
        "softgel", "softgels", "gummies", "gummy", "protein", "collagen", "probiotic",
        "probiotics", "omega", "zinc", "melatonin", "l-theanine", "creatine", "ashwagandha",
        "multivitamin", "tablets", "electrolyte", "electrolytes", "magnesium glycinate",
        "영양제", "비타민", "유산균", "마그네슘", "프로틴", "콜라겐",
    ],
    "gadget": [
        "phone", "charger", "charging", "cable", "earbuds", "headphones", "speaker",
        "smartwatch", "smart watch", "laptop", "keyboard", "mouse", "camera", "drone", "led",
        "bluetooth", "wireless", "power bank", "battery", "gadget", "gadgets", "electronic",
        "electronics", "mount", "stand", "lamp", "vacuum", "blender", "humidifier", "projector",
        "webcam", "microphone", "hub", "adapter", "tracker", "tripod",
        "거치대", "충전기", "가젯", "이어폰", "스피커",
    ],
    "apparel": [
        "shirt", "t-shirt", "tshirt", "tee", "hoodie", "sweatshirt", "pants", "trousers",
        "jeans", "leggings", "dress", "skirt", "jacket", "coat", "socks", "shoes", "sneakers",
        "runners", "runner", "footwear", "apparel", "clothing", "knit", "sweater", "denim",
        "merino", "wool", "fleece", "parka", "cardigan", "shorts", "underwear",
        "의류", "패딩", "티셔츠", "후드", "바지", "신발", "양말",
    ],
    "general": [],
}

THEME_BY_CATEGORY = {
    "skincare": "skincare",
    "beauty": "skincare",
    "supplement": "supplement",
    "gadget": "gadget",
    "apparel": "apparel",
    "general": "general",
}

FEATURE_PATTERNS = {
    "skincare": [
        ("vitamin c", "vitamin C"), ("hyaluronic acid", "hyaluronic acid"), ("hyaluronic", "hyaluronic acid"),
        ("retinol", "retinol"), ("niacinamide", "niacinamide"), ("spf", "SPF"),
        ("fragrance-free", "fragrance-free"), ("fragrance free", "fragrance-free"),
        ("cruelty-free", "cruelty-free"), ("non-comedogenic", "non-comedogenic"),
        ("ceramides", "ceramides"), ("ceramide", "ceramides"), ("collagen", "collagen"),
        ("peptides", "peptides"), ("peptide", "peptides"), ("salicylic acid", "salicylic acid"),
        ("glycolic acid", "glycolic acid"), ("vegan", "vegan"), ("dermatologist-tested", "dermatologist-tested"),
    ],
    "supplement": [
        ("magnesium glycinate", "magnesium glycinate"), ("glycinate", "glycinate"),
        ("l-theanine", "L-theanine"), ("melatonin-free", "melatonin-free"), ("zero melatonin", "zero melatonin"),
        ("sugar-free", "sugar-free"), ("non-gmo", "non-GMO"), ("gluten-free", "gluten-free"),
        ("vegan", "vegan"), ("probiotics", "probiotics"), ("omega-3", "omega-3"),
        ("collagen", "collagen"), ("vitamin d", "vitamin D"), ("zinc", "zinc"), ("electrolytes", "electrolytes"),
    ],
    "gadget": [
        ("magnetic", "magnetic"), ("wireless charging", "wireless charging"), ("wireless", "wireless"),
        ("usb-c", "USB-C"), ("fast charging", "fast charging"), ("waterproof", "waterproof"),
        ("bluetooth", "Bluetooth"), ("led", "LED"), ("stainless steel", "stainless steel"),
        ("rechargeable", "rechargeable"), ("360°", "360° rotation"), ("noise-cancelling", "noise-cancelling"),
        ("smart", "smart features"),
    ],
    "apparel": [
        ("organic cotton", "organic cotton"), ("merino wool", "merino wool"), ("merino", "merino wool"),
        ("wool", "wool"), ("sustainable", "sustainable materials"), ("waterproof", "waterproof"),
        ("breathable", "breathable"), ("machine washable", "machine washable"),
        ("recycled", "recycled materials"), ("fleece", "fleece"), ("linen", "linen"), ("cashmere", "cashmere"),
    ],
    "general": [
        ("waterproof", "waterproof"), ("recycled", "recycled materials"), ("organic", "organic"),
        ("vegan", "vegan"), ("portable", "portable design"), ("foldable", "foldable design"),
        ("insulated", "insulated lining"), ("handmade", "handmade"), ("adjustable", "adjustable"),
        ("rechargeable", "rechargeable"),
    ],
}

CURRENCY_SYMBOLS = {
    "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CNY": "¥", "KRW": "₩",
    "CAD": "CA$", "AUD": "A$", "NZD": "NZ$", "INR": "₹", "BRL": "R$",
    "CHF": "CHF ", "SEK": "kr ", "NOK": "kr ", "DKK": "kr ", "PLN": "zł ",
    "MXN": "MX$", "SGD": "S$", "HKD": "HK$", "TWD": "NT$",
}


def format_price(amount, currency) -> str:
    try:
        val = float(str(amount).replace(",", "").strip())
    except Exception:
        return ""
    if val <= 0 or val > 10000000:
        return ""
    cur = (currency or "USD").upper().strip()
    symbol = CURRENCY_SYMBOLS.get(cur, (cur + " ") if cur else "$")
    if cur in ("JPY", "KRW"):
        return symbol + "{:,.0f}".format(val)
    return symbol + "{:,.2f}".format(val)


def _kw_match(word: str, low: str) -> bool:
    if re.search(r"[^\x00-\x7f]", word):
        return word in low
    return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", low) is not None


def classify_category(strong: str, weak: str = "") -> str:
    s_low = (strong or "").lower()
    w_low = (weak or "").lower()
    scores = {}
    strong_scores = {}
    for cat, words in CATEGORY_KEYWORDS.items():
        if not words:
            continue
        s = 0
        ss = 0
        for w in words:
            if not w:
                continue
            wt = 2 if " " in w else 1
            if _kw_match(w, s_low):
                s += wt * 3
                ss += wt * 3
            elif w_low and _kw_match(w, w_low):
                s += wt
        scores[cat] = s
        strong_scores[cat] = ss
    cands = [c for c in scores if strong_scores.get(c, 0) >= 3]
    if not cands:
        return "general"
    return max(cands, key=lambda c: scores.get(c, 0))


def extract_features(strong: str, weak: str, category: str):
    theme = THEME_BY_CATEGORY.get(category, "general")
    s_low = (strong or "").lower()
    w_low = (weak or "").lower()
    found = []
    for src in (s_low, w_low):
        if not src:
            continue
        for needle, display in FEATURE_PATTERNS.get(theme, []):
            if display in found:
                continue
            if _kw_match(needle, src):
                found.append(display)
            if len(found) >= 4:
                return found
    return found


def detect_platform(url: str, html: str = "") -> str:
    host = (urlparse(url).hostname or "").lower()
    if "amazon." in host:
        return "Amazon"
    if "tiktok." in host:
        return "TikTok Shop"
    if "etsy." in host:
        return "Etsy"
    if "walmart." in host:
        return "Walmart"
    if "myshopify" in host:
        return "Shopify"
    if html and ("cdn.shopify.com" in html or "Shopify.theme" in html or "shopify-features" in html):
        return "Shopify"
    return "Product URL"


def brand_from_host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return "Your Brand"
    if host.startswith("shop."):
        host = host[5:]
    if host in ("amazon.com", "amazon.co.uk", "amazon.co.jp", "amazon.ca", "amazon.de", "amazon.com.au"):
        return "Amazon"
    part = host.split(".")[0] if host else ""
    if not part:
        return "Your Brand"
    part = part.replace("-", " ").replace("_", " ")
    return " ".join(w.capitalize() for w in part.split()[:3])[:40] or "Your Brand"


def product_from_slug(url: str) -> str:
    parsed = urlparse(url)
    segs = [s for s in parsed.path.split("/") if s]
    last = unquote(segs[-1]) if segs else ""
    last = re.sub(r"\.(html?|php|aspx?)$", "", last, flags=re.I)
    words = [
        w for w in re.split(r"[-_+]+", last)
        if w and not re.fullmatch(r"\d+", w)
        and w.lower() not in ("dp", "p", "products", "product", "item", "listing", "collections", "collection")
    ]
    product = " ".join(w[:1].upper() + w[1:] for w in words)
    if len(product) > 40:
        product = product[:40].rsplit(" ", 1)[0]
    return product or "Your Product"


def _slug_words(url: str) -> str:
    parsed = urlparse(url)
    return unquote(parsed.path or "") + " " + (urlparse(url).hostname or "")


# Demo example URLs used by the page's example chips (same data as DEMO_META).
DEMO_FALLBACKS = [
    (
        ("lumiskin", "glass-glow-vitamin-c"),
        {
            "brand": "Lumi Skin",
            "product": "Glass Glow Vitamin C Serum",
            "price_amount": "34.00",
            "currency": "USD",
            "category": "skincare",
            "platform": "Shopify",
            "strength": 94,
            "reviews": 1284,
            "rating": "4.6",
        },
    ),
    (
        ("b0c7x4q2lm",),
        {
            "brand": "NovaRest",
            "product": "Magnesium Sleep Complex — 60 Capsules",
            "price_amount": "28.99",
            "currency": "USD",
            "category": "supplement",
            "platform": "Amazon",
            "strength": 91,
            "reviews": 2417,
            "rating": "4.4",
        },
    ),
    (
        ("1729405518466249102", "glowcart"),
        {
            "brand": "GlowCart",
            "product": "Magnetic LED Phone Stand",
            "price_amount": "19.99",
            "currency": "USD",
            "category": "gadget",
            "platform": "TikTok Shop",
            "strength": 96,
            "reviews": 3052,
            "rating": "4.5",
        },
    ),
]


def extract_live(html: str, url: str) -> dict:
    parser = PageParser()
    try:
        parser.feed(html[:MAX_HTML_BYTES])
    except Exception:
        pass

    meta = parser.meta
    page_title = _clean_pct(" ".join(parser.title))
    h1 = _clean_pct(" ".join(parser.h1))
    og_title = _clean_pct(meta.get("og:title") or meta.get("twitter:title") or "")
    desc = _clean_pct(meta.get("og:description") or meta.get("description") or meta.get("twitter:description") or "")
    site_name = _clean_pct(meta.get("og:site_name") or meta.get("application-name") or "")
    body_text = " ".join(parser.text_parts)[:15000]

    products = []
    for script in parser.ld_scripts[:12]:
        raw = script.strip()
        if not raw or '"product' not in raw.lower():
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        _iter_products(data, products)

    ld_name = ""
    ld_brand = ""
    ld_category = ""
    price_amount = ""
    currency = ""
    rating = ""
    review_count = None
    for pr in products[:6]:
        nm = pr.get("name")
        if isinstance(nm, str) and nm.strip() and not ld_name:
            ld_name = _clean_pct(nm)
        br = _as_text(pr.get("brand"))
        if br and not ld_brand:
            ld_brand = br
        cat = pr.get("category")
        if isinstance(cat, str) and cat.strip() and not ld_category:
            ld_category = _clean_pct(cat)
        if not price_amount:
            pa, cur = _offer_price(pr.get("offers"))
            if pa:
                price_amount, currency = pa, cur
        ar = pr.get("aggregateRating")
        if isinstance(ar, dict) and not rating:
            rv = ar.get("ratingValue")
            if rv not in (None, ""):
                try:
                    rating = "{:.1f}".format(float(str(rv)))
                except Exception:
                    rating = ""
            rc = ar.get("reviewCount") or ar.get("ratingCount")
            if rc not in (None, "") and review_count is None:
                try:
                    review_count = int(float(str(rc).replace(",", "")))
                except Exception:
                    pass

    # meta price fallbacks
    if not price_amount:
        for mk in ("product:price:amount", "og:price:amount", "product:sale_price:amount", "price"):
            val = meta.get(mk)
            if val and re.search(r"\d", val):
                price_amount = val.strip()
                currency = (
                    meta.get("product:price:currency") or meta.get("og:price:currency")
                    or meta.get("product:sale_price:currency") or meta.get("priceCurrency") or currency
                )
                break
    if not currency:
        currency = meta.get("product:price:currency") or meta.get("og:price:currency") or ""

    # raw JSON fallback ("price": "169.0" / "price": 99.95) — skip integer cent values
    if not price_amount:
        for m in re.finditer(r'"price"\s*:\s*"?(?:amount"\s*:\s*"?)?([0-9]+(?:\.[0-9]+)?)"?', html[:400000]):
            num = m.group(1)
            try:
                val = float(num)
            except Exception:
                continue
            if "." in num or val < 500:
                price_amount = num
                break
            # integer >= 500 looks like cents (e.g. 11200) — skip

    # title selection
    raw_product = ld_name or og_title or h1 or _strip_site_suffix(page_title) or ""
    signals = 0
    if raw_product or page_title:
        signals += 1
    if desc:
        signals += 1
    if price_amount:
        signals += 1
    if products:
        signals += 1
    if len(body_text) >= 400:
        signals += 1
    # bot-check / redirect / parking pages carry at most a bare title
    has_page_data = signals >= 2
    product = _strip_site_suffix(raw_product)[:70].strip()
    brand = ld_brand or site_name or brand_from_host(url)
    brand = _clean_pct(brand)[:40]

    if not product:
        product = product_from_slug(url)
    if brand and product.lower().startswith(brand.lower() + " "):
        stripped = product[len(brand):].strip(" -–—|·")
        if len(stripped) >= 3:
            product = stripped

    category_strong = " ".join([product, desc, ld_category, h1, _slug_words(url)])
    category = classify_category(category_strong, body_text[:4000])
    features = extract_features(" ".join([product, desc, ld_category]), body_text, category)

    platform = detect_platform(url, html)
    price = format_price(price_amount, currency) if price_amount else ""

    return {
        "title": raw_product[:140],
        "brand": brand,
        "product": product[:70],
        "price": price,
        "price_amount": price_amount,
        "currency": currency.upper() if currency else "",
        "rating": rating or None,
        "review_count": review_count,
        "description": desc[:400],
        "category": category,
        "features": features,
        "platform": platform,
        "has_page_data": has_page_data,
    }


def meaningful_live(extracted: dict) -> bool:
    return bool(extracted.get("has_page_data")) and bool(extracted.get("product"))


def fallback_extract(url: str) -> dict:
    low = url.lower()
    for needles, data in DEMO_FALLBACKS:
        if any(n in low for n in needles):
            return {
                "title": data["product"],
                "brand": data["brand"],
                "product": data["product"],
                "price": format_price(data["price_amount"], data["currency"]),
                "price_amount": data["price_amount"],
                "currency": data["currency"],
                "rating": data.get("rating"),
                "review_count": data.get("reviews"),
                "confidence_strength": data.get("strength"),
                "description": "",
                "category": data["category"],
                "features": [],
                "platform": data["platform"],
            }
    slug_text = _slug_words(url)
    category = classify_category(slug_text)
    features = extract_features(slug_text, "", category)
    return {
        "title": product_from_slug(url),
        "brand": brand_from_host(url),
        "product": product_from_slug(url),
        "price": "",
        "price_amount": "",
        "currency": "",
        "rating": None,
        "review_count": None,
        "description": "",
        "category": category,
        "features": features,
        "platform": detect_platform(url),
    }


def stable_hash(text: str) -> int:
    return int(hashlib.sha1(text.encode("utf-8")).hexdigest()[:8], 16)


# ---------------------------------------------------------------------------
# Localized content templates (8 languages)
# ---------------------------------------------------------------------------

def fill(tpl: str, ctx: dict) -> str:
    def rep(m):
        v = ctx.get(m.group(1))
        return "" if v is None else str(v)
    return re.sub(r"\{([a-z0-9_]+)\}", rep, tpl)


L10N = {}

L10N["en"] = {
    "cats": {"skincare": "Skincare", "beauty": "Beauty", "supplement": "Supplements", "gadget": "Gadget", "apparel": "Apparel", "general": "E-commerce"},
    "cats2": {"skincare": "skincare", "beauty": "beauty", "supplement": "supplement", "gadget": "gadget", "apparel": "apparel", "general": "product"},
    "sources": "competitor listings & reviews",
    "themes": {
        "skincare": {
            "feature": "the formula",
            "pains": [
                ["Sticky finish that pills under makeup", "10-second absorption test", 34, "Us vs. Them"],
                ["Turns skin orange or yellow by noon", "Stabilized formula + label proof", 22, "Curiosity Gap"],
                ["Breakouts after the first week", "Fragrance-free, barrier-safe", 19, "Objection Killer"],
                ["Overpriced for a tiny bottle", "Price-per-use comparison", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "the ingredient label",
            "pains": [
                ["Pills too big or hard to swallow", "Swallow test on camera", 29, "Satisfying Demo"],
                ["Doesn't actually work — no effect", "Ingredient label proof", 27, "Curiosity Gap"],
                ["Next-day grogginess or crash", "Clean label, nothing hidden", 21, "Us vs. Them"],
                ["Stomach cramps or side effects", "Gentle, chelated forms", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "the build",
            "pains": [
                ["Breaks or slips within a week", "Stress test on camera", 31, "Satisfying Demo"],
                ["Battery dies way too fast", "30-day battery counter", 24, "Results"],
                ["Feels flimsy and wobbly", "Torque & bend test", 19, "Us vs. Them"],
                ["A cheaper knockoff does the same", "Side-by-side durability", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "the fabric",
            "pains": [
                ["Fits wrong — shrinks after one wash", "Wash-and-stretch test", 30, "Satisfying Demo"],
                ["Feels scratchy or cheap on skin", "Fabric close-up + label", 24, "Curiosity Gap"],
                ["Falls apart at the seams", "Seam & stitch stress test", 18, "Us vs. Them"],
                ["Overpriced for a basic", "Cost-per-wear breakdown", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "the details",
            "pains": [
                ["Not as pictured — looks cheap in person", "Unfiltered one-take reveal", 28, "Curiosity Gap"],
                ["Arrived late or damaged", "Unboxing + packaging proof", 22, "Satisfying Demo"],
                ["Flimsy build — doesn't last", "30-day stress test", 20, "Us vs. Them"],
                ["Cheaper on another site", "Price comparison + link", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "1–3★ reviews all complain about one thing: “{pain}”. Watch {brand} {product} fix it in 10 seconds.",
        "Big-brand {cat} vs. {brand} {product}: we tested “{pain2}” side by side — the {price_ref} won.",
        "Stop buying {cat} that causes “{pain3}”. Do this 10-second check before you checkout.",
        "Nobody talks about {feature} — and that's the exact reason {brand} {product} hits different.",
        "POV: you finally threw out every {cat} in your drawer after trying {product} once.",
        "“{price_quote}” Fair question. Let's put {product} through a real stress test on camera.",
        "My entire 3-step {cat} routine just got replaced by one {brand} {product}.",
        "Day 1 vs. Day 14 with {product} — same light, zero filter, and “{pain}” never came back.",
        "You're paying 3x for a logo. {product} solves “{pain4}” head-on. {price_sentence}",
        "There's a reason {brand}'s {product} keeps selling out — watch {feature} work in real time.",
    ],
    "note1": "Opens on the #1 complaint in 1–3★ reviews (“{pain}” — {share}% of mentions) and promises proof in 10 seconds. That's the pattern behind top-performing {cat} Reels and Shorts.",
    "visual2": "Split-screen: the old way vs. {brand} {product} on the same setup. Zoom in on {feature} and hold the result for 2 seconds.",
    "broll": [
        ["Close-up of the #1 complaint from reviews: {pain}.", "“{pain}”"],
        ["One-take unbox of {brand} {product} — label and {feature} in frame.", "{brand} · {product}"],
        ["Demo the fix on camera: {feature} close-up, no cuts.", "{feature}"],
        ["Same angle, same light as day 1 — real use two weeks in.", "Day 1 → Day 14"],
        ["Product hero shot with the price tag — point to the link in bio.", "{price_cta}"],
    ],
    "kit_open": "“{pain}” is the #1 complaint in 1–3★ reviews — here's the 10-second test with {brand} {product}.",
    "kit_long": "I read the 1–3★ reviews for {product} and tested it for 14 days. The #1 complaint — “{pain}” — is exactly what it fixes.",
    "kit_post": "Hot take: “{pain}” isn't your fault. {brand}'s {product} is the 10-second fix — {price_cta}.",
    "script": [
        ["{hook1}", "Hook close-up: {pain}"],
        ["This is {brand} {product} — built to fix “{pain}”, not just hide it.", "Product + label close-up"],
        ["Here's the proof: {feature} in one take — no cuts, no edits.", "Demo / texture shot"],
        ["I've used it for 14 days. Day 1 vs. Day 14 — the difference is on camera.", "Before / after split"],
        ["{script_cta}", "Hero shot + CTA overlay"],
    ],
    "script_cta_with": "Link in bio — {price}, and it ships free today.",
    "script_cta_without": "Link in bio — check the price before it sells out again.",
    "price_ref_with": "{price} pick",
    "price_ref_without": "underdog",
    "price_quote_with": "{price} for {cat}? That's steep.",
    "price_quote_without": "Is it actually worth it?",
    "price_sentence_with": "It's {price}.",
    "price_sentence_without": "It's linked below.",
    "price_cta_with": "Link in bio · {price}",
    "price_cta_without": "Link in bio",
    "cues": [
        "Open on the wrong way, cut to the fix — 10 seconds max.",
        "On-screen text: “{pain}” → zoom the label that proves the fix.",
        "First-person POV in real use — no filter, no voiceover.",
        "Hold up the price tag, then the proof — answer the objection out loud.",
        "Three quick steps with on-screen numbers 1-2-3.",
        "Side-by-side day 1 vs. day 14, same light.",
        "Cost-per-use math on screen next to the price.",
        "Restock screen or stock counter, then tap the link.",
    ],
    "mbroll": [
        ["Opening frame: {product} with the hook as on-screen text.", "{brand} · {product}"],
        ["Proof shot: {feature} demo in one take.", "{feature}"],
        ["Result: day 1 vs. day 14, same angle.", "Day 1 → Day 14"],
    ],
    "k_open_suffix": " Watch the proof.",
    "k_long": "I checked the 1–3★ reviews for {product} so you don't have to. {hook}",
    "k_post_suffix": " Full breakdown in the comments.",
}

L10N["ko"] = {
    "cats": {"skincare": "스킨케어", "beauty": "뷰티", "supplement": "영양제", "gadget": "가젯", "apparel": "의류", "general": "이커머스"},
    "cats2": {"skincare": "스킨케어", "beauty": "뷰티", "supplement": "영양제", "gadget": "가젯", "apparel": "의류", "general": "제품"},
    "sources": "경쟁사 상품·리뷰",
    "themes": {
        "skincare": {
            "feature": "제형",
            "pains": [
                ["끈적임 & 메이크업 밀림", "10초 흡수 테스트", 34, "Us vs. Them"],
                ["낮이면 피부가 누렇게 변함", "안정화 포뮬러 + 라벨 증명", 22, "Curiosity Gap"],
                ["일주일 만에 올라오는 트러블", "무향료, 장벽 안전", 19, "Objection Killer"],
                ["작은 용량에 너무 비쌈", "1회 사용당 가격 비교", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "원료 라벨",
            "pains": [
                ["알약이 너무 커서 삼키기 힘듦", "삼키는 모습 그대로 촬영", 29, "Satisfying Demo"],
                ["먹어도 효과가 없음", "성분 라벨 증명", 27, "Curiosity Gap"],
                ["다음 날 멍함·피로감", "숨긴 성분 없는 깔끔한 라벨", 21, "Us vs. Them"],
                ["복통·설사 같은 부작용", "순한 킬레이트 형태", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "마감",
            "pains": [
                ["일주일이면 고장·탈락", "혹사 테스트 영상", 31, "Satisfying Demo"],
                ["배터리가 너무 빨리 닳음", "30일 배터리 카운터", 24, "Results"],
                ["흐물거리는 허접한 마감", "토크 & 굽힘 테스트", 19, "Us vs. Them"],
                ["더 싼 짝퉁도 똑같음", "나란히 내구성 비교", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "원단",
            "pains": [
                ["사이즈가 안 맞고 한 번 빨면 줄어듦", "세탁·늘리기 테스트", 30, "Satisfying Demo"],
                ["까슬거리거나 싸구려 같은 촉감", "원단 클로즈업 + 라벨", 24, "Curiosity Gap"],
                ["봉제선이 터짐", "솔기·스티치 혹사 테스트", 18, "Us vs. Them"],
                ["기본템 치고 너무 비쌈", "1회 착용당 가격 분석", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "디테일",
            "pains": [
                ["사진과 다름 — 실물이 싸 보임", "필터 없는 원테이크 공개", 28, "Curiosity Gap"],
                ["배송 지연 또는 파손", "언박싱 + 포장 증명", 22, "Satisfying Demo"],
                ["빈약한 내구성 — 금방 망가짐", "30일 혹사 테스트", 20, "Us vs. Them"],
                ["다른 사이트가 더 저렴", "가격 비교 + 링크", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "1–3점 리뷰마다 빠지지 않는 불만 “{pain}” — {brand} {product}로 10초 만에 끝내는 거 보여드릴게요.",
        "백화점 {cat} vs {brand} {product}, “{pain2}” 기준으로 정면 비교해 봤습니다. 승자는 {price_ref}.",
        "아직도 “{pain3}” 참고 쓰세요? 결제하기 전에 딱 10초만 이 기준 확인하세요.",
        "다들 광고에 안 속으려는데, {brand} {product}의 핵심은 결국 {feature} 하나 차이입니다.",
        "POV: {product} 한 번 써보고 서랍에 있던 기존 {cat} 전부 정리한 날.",
        "“{price_quote}” 저도 반신반의해서 카메라 켜고 무편집으로 바로 테스트해 봤습니다.",
        "귀찮던 {cat} 3단계 루틴, 요즘은 {brand} {product} 딱 하나로 컷합니다.",
        "1일 차 vs 14일 차 무보정 비교 — 같은 조명에서 찍었는데 “{pain}”이 아예 안 올라옵니다.",
        "브랜드 로고 값만 더 내고 계셨던 겁니다. {product}는 “{pain4}”부터 잡았습니다. {price_sentence}",
        "{brand} {product}가 매번 재입고되자마자 품절되는 이유, {feature} 실사용 보면 바로 납득됩니다.",
    ],
    "note1": "1–3★ 리뷰 1순위 불만(“{pain}” — 언급의 {share}%)으로 시작해 10초 안의 증거를 약속합니다. 잘 터지는 {cat} 릴스·쇼츠의 바로 그 패턴입니다.",
    "visual2": "분할 화면: 같은 조건에서 기존 방식 vs. {brand} {product}. {feature}를 클로즈업하고 결과를 2초간 보여주세요.",
    "broll": [
        ["리뷰 1순위 불만을 클로즈업으로 재현: {pain}.", "“{pain}”"],
        ["원테이크로 {brand} {product} 언박싱 — 라벨과 {feature}, 모두 화면에.", "{brand} · {product}"],
        ["해결 과정을 카메라에 그대로: {feature} 클로즈업, 컷 없이.", "{feature}"],
        ["1일 차와 같은 각도·같은 조명 — 2주 뒤 실제 사용 모습.", "1일 차 → 14일 차"],
        ["가격 태그와 함께 제품 히어로 컷 — 링크인바이오를 가리키세요.", "{price_cta}"],
    ],
    "kit_open": "1–3★ 리뷰 1순위 불만은 바로 “{pain}” — {brand} {product}로 10초 테스트를 보여드립니다.",
    "kit_long": "{product}의 1–3★ 리뷰를 읽고 14일 동안 써봤습니다. 1순위 불만 “{pain}” — 바로 이 제품이 해결하는 부분입니다.",
    "kit_post": "뜨거운 감자: “{pain}” — 당신 잘못이 아닙니다. {brand}의 {product}가 10초 해결책입니다 — {price_cta}.",
    "script": [
        ["{hook1}", "훅 클로즈업: {pain}"],
        ["{brand} {product}입니다 — “{pain}” 가리는 게 아니라 고치도록 만들었습니다.", "제품 + 라벨 클로즈업"],
        ["증거를 보세요: {feature}, 컷 없이 원테이크로.", "시연 / 제형 컷"],
        ["14일 써봤습니다. 1일 차 vs 14일 차 — 차이가 화면에 그대로 남습니다.", "전/후 스플릿"],
        ["{script_cta}", "제품 히어로 + CTA 오버레이"],
    ],
    "script_cta_with": "링크인바이오 — {price}, 오늘은 무료배송입니다.",
    "script_cta_without": "링크인바이오 — 또 품절되기 전에 가격 확인하세요.",
    "price_ref_with": "{price}짜리",
    "price_ref_without": "이 제품",
    "price_quote_with": "{cat}에 {price}이면 너무 비싸다?",
    "price_quote_without": "정말 살 만한 가치가 있을까?",
    "price_sentence_with": "{price}입니다.",
    "price_sentence_without": "링크는 아래에 있습니다.",
    "price_cta_with": "링크인바이오 · {price}",
    "price_cta_without": "링크인바이오",
    "cues": [
        "잘못된 방법으로 시작해 해결 장면으로 전환 — 10초 이내.",
        "화면 자막 “{pain}” → 해결을 증명하는 라벨을 줌인.",
        "실제 사용 중 1인칭 POV — 필터도, 내레이션도 없이.",
        "가격표를 먼저 들고 증거를 보여주며 반박을 말로 해소.",
        "화면 숫자 1-2-3과 함께 세 단계로 빠르게.",
        "같은 조명으로 1일 차 vs 14일 차 나란히 비교.",
        "가격 옆에 1회당 가격 계산을 화면에 띄우기.",
        "품절/재입고 화면이나 재고 카운터 후 링크 탭.",
    ],
    "mbroll": [
        ["오프닝 컷: {product}와 화면 자막으로 띄운 훅.", "{brand} · {product}"],
        ["증거 컷: {feature} 시연을 원테이크로.", "{feature}"],
        ["결과: 같은 각도로 1일 차 vs 14일 차.", "1일 차 → 14일 차"],
    ],
    "k_open_suffix": " 증거를 보세요.",
    "k_long": "{product}의 1–3★ 리뷰는 제가 대신 읽었습니다. {hook}",
    "k_post_suffix": " 자세한 정리는 댓글에.",
}

L10N["ja"] = {
    "cats": {"skincare": "スキンケア", "beauty": "ビューティー", "supplement": "サプリメント", "gadget": "ガジェット", "apparel": "アパレル", "general": "Eコマース"},
    "cats2": {"skincare": "スキンケア", "beauty": "ビューティー", "supplement": "サプリメント", "gadget": "ガジェット", "apparel": "アパレル", "general": "商品"},
    "sources": "競合の商品・レビュー",
    "themes": {
        "skincare": {
            "feature": "処方",
            "pains": [
                ["ベタつき＆メイクの下でモロモロ", "10秒吸収テスト", 34, "Us vs. Them"],
                ["昼には肌がオレンジ・黄色くくすむ", "安定化処方＋ラベルの証拠", 22, "Curiosity Gap"],
                ["1週間でニキビ・肌荒れ", "無香料・肌バリアにやさしい", 19, "Objection Killer"],
                ["小さいボトルの割に高すぎる", "1回あたりの価格比較", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "成分ラベル",
            "pains": [
                ["錠剤が大きくて飲みにくい", "飲む様子をそのまま撮影", 29, "Satisfying Demo"],
                ["飲んでも効果を感じない", "成分ラベルの証拠", 27, "Curiosity Gap"],
                ["翌日のだるさ・反動", "余計なものを隠さない表示", 21, "Us vs. Them"],
                ["腹痛・お腹のゆるみ", "やさしいキレート形態", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "作り",
            "pains": [
                ["1週間で壊れる・外れる", "カメラの前で耐久テスト", 31, "Satisfying Demo"],
                ["バッテリーの減りが早すぎる", "30日バッテリー計測", 24, "Results"],
                ["ぐらぐらで安っぽい作り", "トルク＆曲げテスト", 19, "Us vs. Them"],
                ["安いパクリ品と変わらない", "並べて耐久比較", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "生地",
            "pains": [
                ["サイズが合わず、一度洗うと縮む", "洗濯＆伸縮テスト", 30, "Satisfying Demo"],
                ["肌にチクチクして安っぽい", "生地アップ＋ラベル", 24, "Curiosity Gap"],
                ["縫い目がほつれる", "縫製ストレステスト", 18, "Us vs. Them"],
                ["ベーシックなのに高すぎる", "1回着用あたりのコスト計算", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "ディテール",
            "pains": [
                ["写真と違う — 実物が安っぽい", "フィルターなしの一発撮り", 28, "Curiosity Gap"],
                ["届くのが遅い・破損していた", "開封＋梱包の証拠", 22, "Satisfying Demo"],
                ["作りが貧弱ですぐ壊れる", "30日間ストレステスト", 20, "Us vs. Them"],
                ["別のサイトのほうが安い", "価格比較＋リンク", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "「{pain}」— これが1〜3★レビューの不満第1位。{brand}の{product}が10秒で解決する様子を見てください。",
        "大手ブランドの{cat} vs. {brand} {product} — 「{pain}」で真っ向比較。勝ったのは{price_ref}。",
        "「{pain}」を直してるんじゃなくて、隠してるだけ。本当に効く10秒の手順がこれです。",
        "なぜ{cat}のレビューはどれも「{pain}」に触れるのか？答えはラベルにあります。{brand}がちゃんと書いています。",
        "POV：{brand}の{product}に変えてから、「{pain}」の心配がなくなった瞬間。",
        "「{price_quote}」{product}が「{pain}」に真っ向から挑む様子を見てください — 合格です。",
        "「{pain}」を終わらせる3ステップの{cat}ルーティン — 使うのはこれ1つ：{brand} {product}。",
        "{product}を1日目 vs 14日目 — 「{pain}」が消えました。正直、自分でも信じられません。",
        "ラベルの値段を払っているだけかも。{product}は「{pain}」に正面から向き合います。{price_sentence}",
        "{brand}の{product}は「{pain}」を本当に解決するから売り切れ続出 — 今日入荷しました。",
    ],
    "note1": "1〜3★レビューの不満第1位（「{pain}」— 言及の{share}%）から入り、10秒以内の証拠を約束します。伸びている{cat}のリール・Shortsの定番パターンです。",
    "visual2": "分割画面：同じ条件で従来のやり方 vs. {brand} {product}。{feature}をアップにして、結果を2秒見せてください。",
    "broll": [
        ["レビュー不満第1位をアップで再現：{pain}。", "「{pain}」"],
        ["{brand} {product}を一発撮りで開封 — ラベルと{feature}を画面に。", "{brand} · {product}"],
        ["解決の様子をカメラに：{feature}をアップで、カットなし。", "{feature}"],
        ["1日目と同じ角度・同じ光で、2週間後の実際の使用シーン。", "1日目 → 14日目"],
        ["価格タグ付きの商品ヒーローカット — プロフィールのリンクを指さす。", "{price_cta}"],
    ],
    "kit_open": "「{pain}」は1〜3★レビューの不満第1位 — {brand} {product}による10秒テストをどうぞ。",
    "kit_long": "{product}の1〜3★レビューを読んで、14日間試しました。不満第1位「{pain}」こそ、この商品が解決するポイントです。",
    "kit_post": "辛口メモ：「{pain}」はあなたのせいじゃない。{brand}の{product}が10秒で解決 — {price_cta}。",
    "script": [
        ["{hook1}", "フックのアップ：{pain}"],
        ["{brand} {product}です — 「{pain}」を隠すのではなく直すために作りました。", "商品＋ラベルのアップ"],
        ["証拠をどうぞ：{feature}を一発撮りで、カットも編集もなし。", "実演／質感ショット"],
        ["14日間使いました。1日目 vs 14日目 — 違いはカメラに映っています。", "ビフォー・アフター分割"],
        ["{script_cta}", "商品ヒーロー＋CTAオーバーレイ"],
    ],
    "script_cta_with": "プロフィールのリンクから — {price}、今日は送料無料です。",
    "script_cta_without": "プロフィールのリンクから — また売り切れる前に価格をチェックしてください。",
    "price_ref_with": "{price}のほう",
    "price_ref_without": "これ",
    "price_quote_with": "{cat}に{price}は高すぎる？",
    "price_quote_without": "本当に価値あるの？",
    "price_sentence_with": "{price}です。",
    "price_sentence_without": "リンクは下にあります。",
    "price_cta_with": "プロフィールのリンク · {price}",
    "price_cta_without": "プロフィールのリンク",
    "cues": [
        "間違ったやり方で始めて、解決カットへ — 10秒以内。",
        "画面テロップ「{pain}」→ 解決を証明するラベルにズーム。",
        "実使用の一人称POV — フィルターもナレーションもなし。",
        "価格タグを見せてから証拠 — 反論を声に出して解答。",
        "画面の数字1-2-3と一緒に3ステップを素早く。",
        "同じ光で1日目 vs 14日目を並べて比較。",
        "価格の横に1回あたりのコスト計算を表示。",
        "売り切れ／再入荷の画面か在庫カウンター、そのあとリンクタップ。",
    ],
    "mbroll": [
        ["オープニング：{product}とテロップのフック。", "{brand} · {product}"],
        ["証拠ショット：{feature}の実演を一発撮りで。", "{feature}"],
        ["結果：同じ角度で1日目 vs 14日目。", "1日目 → 14日目"],
    ],
    "k_open_suffix": " 証拠を見てください。",
    "k_long": "{product}の1〜3★レビューは代わりに読んでおきました。{hook}",
    "k_post_suffix": " 詳しいまとめはコメント欄に。",
}

L10N["zh"] = {
    "cats": {"skincare": "护肤", "beauty": "美妆", "supplement": "保健品", "gadget": "数码配件", "apparel": "服饰", "general": "电商"},
    "cats2": {"skincare": "护肤品", "beauty": "美妆", "supplement": "保健品", "gadget": "数码产品", "apparel": "服饰", "general": "产品"},
    "sources": "竞品商品与评论",
    "themes": {
        "skincare": {
            "feature": "配方",
            "pains": [
                ["黏腻，上妆搓泥", "10秒吸收测试", 34, "Us vs. Them"],
                ["中午就氧化发黄", "稳定配方 + 标签实证", 22, "Curiosity Gap"],
                ["用一周就爆痘", "无香精、不伤屏障", 19, "Objection Killer"],
                ["小小一瓶太贵", "单次用量价格对比", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "成分标签",
            "pains": [
                ["药片太大难以下咽", "镜头前直接吞服测试", 29, "Satisfying Demo"],
                ["吃了也感受不到效果", "成分标签实证", 27, "Curiosity Gap"],
                ["第二天犯困、没精神", "干净标签，不藏成分", 21, "Us vs. Them"],
                ["胃痛、拉肚子", "温和螯合形态", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "做工",
            "pains": [
                ["一周就坏、松动掉落", "镜头前暴力测试", 31, "Satisfying Demo"],
                ["电池掉电太快", "30天电量记录", 24, "Results"],
                ["做工廉价、晃晃悠悠", "扭力与弯折测试", 19, "Us vs. Them"],
                ["便宜仿品也一样", "并排耐用度对比", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "面料",
            "pains": [
                ["版型不对，洗一次就缩水", "水洗拉伸测试", 30, "Satisfying Demo"],
                ["贴身穿扎人、显廉价", "面料特写 + 标签", 24, "Curiosity Gap"],
                ["缝线开裂", "缝线暴力测试", 18, "Us vs. Them"],
                ["基础款卖太贵", "单次穿着成本拆解", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "细节",
            "pains": [
                ["和图片不一样 — 实物廉价", "无滤镜一镜到底", 28, "Curiosity Gap"],
                ["到货晚或破损", "开箱 + 包装实证", 22, "Satisfying Demo"],
                ["做工单薄不耐用", "30天暴力测试", 20, "Us vs. Them"],
                ["别的网站更便宜", "比价 + 链接", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "“{pain}”—— 这是1–3★评论里排名第一的抱怨。看{brand}的{product}如何在10秒内解决它。",
        "大牌{cat} vs. {brand} {product} —— 围绕“{pain}”正面实测。赢的是{price_ref}。",
        "你根本没在解决“{pain}”，只是在遮住它。真正有效的10秒方法在这里。",
        "为什么每条{cat}评论都在提“{pain}”？答案就写在标签上，{brand}早就写好了。",
        "POV：换成{brand}的{product}之后，你再也不用担心“{pain}”。",
        "“{price_quote}” 看{product}正面挑战“{pain}”—— 结果过关。",
        "终结“{pain}”的三步{cat}流程 —— 只用这一件：{brand} {product}。",
        "{product}第1天 vs 第14天 —— “{pain}”消失了，我自己都不敢信。",
        "你只是在为标签付钱。{product}正面针对“{pain}”。{price_sentence}",
        "{brand}的{product}因为真的解决了“{pain}”而一直断货 —— 今天刚补货。",
    ],
    "note1": "用1–3★评论的头号抱怨开场（“{pain}”—— 占提及的{share}%），并承诺10秒内给出证据 —— 这正是爆款{cat} Reels和Shorts的套路。",
    "visual2": "分屏：同一条件下旧方法 vs. {brand} {product}。把{feature}拉近特写，结果定格2秒。",
    "broll": [
        ["特写复现评论头号抱怨：{pain}。", "“{pain}”"],
        ["一镜到底开箱{brand} {product} —— 标签和{feature}入镜。", "{brand} · {product}"],
        ["镜头展示解决过程：{feature}特写，不剪辑。", "{feature}"],
        ["与第1天同角度、同光线 —— 两周后的真实使用。", "第1天 → 第14天"],
        ["带价格标签的产品主视觉 —— 指向主页链接。", "{price_cta}"],
    ],
    "kit_open": "“{pain}”是1–3★评论的头号抱怨 —— 来看{brand} {product}的10秒测试。",
    "kit_long": "我读完了{product}的1–3★评论，并实测14天。头号抱怨“{pain}”正是它要解决的问题。",
    "kit_post": "热评：“{pain}”不是你的错。{brand}的{product}10秒解决 —— {price_cta}。",
    "script": [
        ["{hook1}", "钩子特写：{pain}"],
        ["这是{brand} {product} —— 专为修复“{pain}”而生，而不是遮盖它。", "产品 + 标签特写"],
        ["看证据：{feature}一镜到底，不剪辑不修图。", "演示 / 质地镜头"],
        ["我用了14天。第1天 vs 第14天 —— 差别就在镜头里。", "前后对比分屏"],
        ["{script_cta}", "产品主视觉 + CTA字幕"],
    ],
    "script_cta_with": "主页链接 —— {price}，今天免运费。",
    "script_cta_without": "主页链接 —— 在再次断货前看看价格。",
    "price_ref_with": "{price} 那款",
    "price_ref_without": "这款",
    "price_quote_with": "{cat}要{price}？太贵了吧",
    "price_quote_without": "真的值得买吗？",
    "price_sentence_with": "只要{price}。",
    "price_sentence_without": "链接在下面。",
    "price_cta_with": "主页链接 · {price}",
    "price_cta_without": "主页链接",
    "cues": [
        "从错误做法开场，切到解决方案 —— 10秒内。",
        "字幕“{pain}” → 拉近能证明的标签。",
        "真实使用中的第一人称POV —— 无滤镜、无配音。",
        "先举价格牌，再给证据 —— 口头回应质疑。",
        "配合屏幕数字1-2-3快速讲三步。",
        "同光线并排对比第1天 vs 第14天。",
        "价格旁边打出单次使用成本。",
        "断货/补货画面或库存倒计时，然后点链接。",
    ],
    "mbroll": [
        ["开场：{product} + 字幕钩子。", "{brand} · {product}"],
        ["证据镜头：{feature}一镜到底演示。", "{feature}"],
        ["结果：同角度第1天 vs 第14天。", "第1天 → 第14天"],
    ],
    "k_open_suffix": " 看证据。",
    "k_long": "{product}的1–3★评论我替你看完了。{hook}",
    "k_post_suffix": " 详细拆解见评论区。",
}

L10N["ar"] = {
    "cats": {"skincare": "العناية بالبشرة", "beauty": "التجميل", "supplement": "المكملات الغذائية", "gadget": "الإلكترونيات", "apparel": "الملابس", "general": "التجارة الإلكترونية"},
    "cats2": {"skincare": "العناية بالبشرة", "beauty": "مستحضرات التجميل", "supplement": "المكملات", "gadget": "الإلكترونيات", "apparel": "الملابس", "general": "المنتج"},
    "sources": "منتجات ومراجعات المنافسين",
    "themes": {
        "skincare": {
            "feature": "التركيبة",
            "pains": [
                ["ملمس لزج وتكتّل تحت المكياج", "اختبار الامتصاص في 10 ثوانٍ", 34, "Us vs. Them"],
                ["يتأكسد ويصفرّ الوجه بحلول الظهر", "تركيبة مستقرة + دليل على الملصق", 22, "Curiosity Gap"],
                ["حبوب بعد الأسبوع الأول", "بلا عطور وآمن على الحاجز", 19, "Objection Killer"],
                ["سعر مبالغ لزجاجة صغيرة", "مقارنة السعر لكل استخدام", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "ملصق المكونات",
            "pains": [
                ["حبوب كبيرة يصعب بلعها", "اختبار البلع أمام الكاميرا", 29, "Satisfying Demo"],
                ["لا يعمل فعلًا — بلا نتيجة", "دليل على ملصق المكونات", 27, "Curiosity Gap"],
                ["خمول أو ثقل في اليوم التالي", "ملصق نظيف بلا مكونات مخفية", 21, "Us vs. Them"],
                ["تقلصات أو آثار جانبية", "أشكال مخلّبة لطيفة", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "التصنيع",
            "pains": [
                ["يتعطل أو يسقط خلال أسبوع", "اختبار إجهاد أمام الكاميرا", 31, "Satisfying Demo"],
                ["البطارية تنفد بسرعة كبيرة", "عدّاد بطارية 30 يومًا", 24, "Results"],
                ["تصنيع هشّ ومهتزّ", "اختبار الالتواء والانحناء", 19, "Us vs. Them"],
                ["نسخة مقلّدة أرخص تفعل المثل", "مقارنة متانة جنبًا إلى جنب", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "القماش",
            "pains": [
                ["المقاس غلط وينكمش بعد غسلة", "اختبار الغسيل والتمدد", 30, "Satisfying Demo"],
                ["يخدش البشرة أو يبدو رخيصًا", "لقطة قريبة للقماش + الملصق", 24, "Curiosity Gap"],
                ["يتفكك من الخياطة", "اختبار إجهاد الخياطة", 18, "Us vs. Them"],
                ["سعر مبالغ لقطعة أساسية", "تفصيل التكلفة لكل استخدام", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "التفاصيل",
            "pains": [
                ["لا يشبه الصورة — يبدو رخيصًا", "كشف بلا فلاتر ولا قطع", 28, "Curiosity Gap"],
                ["وصل متأخرًا أو تالفًا", "فتح العلبة + دليل التغليف", 22, "Satisfying Demo"],
                ["تصنيع هشّ لا يدوم", "اختبار إجهاد 30 يومًا", 20, "Us vs. Them"],
                ["أرخص على موقع آخر", "مقارنة سعر + رابط", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "«{pain}» — هذه أكثر شكوى في مراجعات 1–3★. شاهد {product} من {brand} يحلها في 10 ثوانٍ.",
        "{cat} من علامة كبيرة مقابل {brand} {product}: مقارنة مباشرة على «{pain}». الفائز كان {price_ref}.",
        "أنت لا تحل «{pain}» — أنت تخفيه فقط. هذه هي الخطوة التي تعمل فعلًا في 10 ثوانٍ.",
        "لماذا تذكر كل مراجعات {cat} «{pain}»؟ الجواب مكتوب على الملصق — {brand} وضعته هناك.",
        "POV: توقفت أخيرًا عن القلق بشأن «{pain}» بعد التحول إلى {product} من {brand}.",
        "«{price_quote}» شاهد {product} يواجه «{pain}» — وينجح.",
        "روتين من 3 خطوات ينهي «{pain}» — بمنتج واحد: {brand} {product}.",
        "اليوم 1 مقابل اليوم 14 مع {product} — «{pain}» اختفى. بصراحة لم أصدق.",
        "أنت تدفع ثمن العلامة فقط. {product} يستهدف «{pain}» مباشرة. {price_sentence}",
        "{product} من {brand} ينفد دائمًا لأنه يعالج «{pain}» فعلًا — عاد للمخزون اليوم.",
    ],
    "note1": "يبدأ بأكثر شكوى في مراجعات 1–3★ («{pain}» — {share}% من الذكر) ويعد بدليل خلال 10 ثوانٍ — النمط نفسه وراء أنجح فيديوهات Reels وShorts في {cat}.",
    "visual2": "شاشة منقسمة: الطريقة القديمة مقابل {brand} {product} في نفس الظروف. قرّب الكاميرا على {feature} وثبّت النتيجة ثانيتين.",
    "broll": [
        ["لقطة قريبة تعيد أكثر شكوى من المراجعات: {pain}.", "«{pain}»"],
        ["فتح علبة {brand} {product} بلقطة واحدة — الملصق و{feature} في الكادر.", "{brand} · {product}"],
        ["أظهر الحل أمام الكاميرا: {feature} عن قرب بلا قطع.", "{feature}"],
        ["نفس الزاوية ونفس الإضاءة كاليوم الأول — استخدام حقيقي بعد أسبوعين.", "اليوم 1 → اليوم 14"],
        ["لقطة بطولية للمنتج مع بطاقة السعر — أشر إلى الرابط في البايو.", "{price_cta}"],
    ],
    "kit_open": "«{pain}» هي أكثر شكوى في مراجعات 1–3★ — إليك اختبار الـ10 ثوانٍ مع {brand} {product}.",
    "kit_long": "قرأت مراجعات 1–3★ لـ{product} وجرّبته 14 يومًا. الشكوى الأولى — «{pain}» — هي بالضبط ما يعالجه.",
    "kit_post": "رأي صريح: «{pain}» ليس خطأك. {product} من {brand} هو الحل في 10 ثوانٍ — {price_cta}.",
    "script": [
        ["{hook1}", "لقطة قريبة للخطاف: {pain}"],
        ["هذا {brand} {product} — صُمم ليصلح «{pain}» لا ليخفيه.", "لقطة قريبة للمنتج والملصق"],
        ["هذا هو الدليل: {feature} بلقطة واحدة، بلا قطع ولا تعديل.", "لقطة العرض / القوام"],
        ["استخدمته 14 يومًا. اليوم 1 مقابل اليوم 14 — الفرق أمام الكاميرا.", "شاشة قبل / بعد"],
        ["{script_cta}", "لقطة بطولية + شعار CTA"],
    ],
    "script_cta_with": "الرابط في البايو — {price}، والشحن مجاني اليوم.",
    "script_cta_without": "الرابط في البايو — اطّلع على السعر قبل أن ينفد من جديد.",
    "price_ref_with": "الخيار بـ{price}",
    "price_ref_without": "هذا الخيار",
    "price_quote_with": "{price} مقابل {cat}؟ هذا غالٍ.",
    "price_quote_without": "هل يستحق الشراء فعلًا؟",
    "price_sentence_with": "سعره {price}.",
    "price_sentence_without": "رابطه بالأسفل.",
    "price_cta_with": "الرابط في البايو · {price}",
    "price_cta_without": "الرابط في البايو",
    "cues": [
        "ابدأ بالطريقة الخطأ ثم انتقل إلى الحل — 10 ثوانٍ كحد أقصى.",
        "نص على الشاشة: «{pain}» ← ثم قرّب الملصق الذي يثبت الحل.",
        "POV بضمير المتكلم أثناء الاستخدام الحقيقي — بلا فلاتر ولا تعليق صوتي.",
        "ارفع بطاقة السعر أولًا ثم الدليل — وأجب عن الاعتراض بصوت عالٍ.",
        "ثلاث خطوات سريعة مع أرقام 1-2-3 على الشاشة.",
        "مقارنة جانبية بين اليوم 1 واليوم 14 بنفس الإضاءة.",
        "اعرض حساب التكلفة لكل استخدام بجانب السعر.",
        "شاشة إعادة التخزين أو عدّاد الكمية ثم اضغط على الرابط.",
    ],
    "mbroll": [
        ["لقطة الافتتاح: {product} مع الخطاف كنص على الشاشة.", "{brand} · {product}"],
        ["لقطة الدليل: عرض {feature} بلقطة واحدة.", "{feature}"],
        ["النتيجة: اليوم 1 مقابل اليوم 14 بنفس الزاوية.", "اليوم 1 → اليوم 14"],
    ],
    "k_open_suffix": " شاهد الدليل.",
    "k_long": "قرأت مراجعات 1–3★ لـ{product} بدلًا منك. {hook}",
    "k_post_suffix": " التفصيل الكامل في التعليقات.",
}

L10N["es"] = {
    "cats": {"skincare": "Cuidado de la piel", "beauty": "Belleza", "supplement": "Suplementos", "gadget": "Gadgets", "apparel": "Ropa", "general": "E-commerce"},
    "cats2": {"skincare": "cuidado de la piel", "beauty": "belleza", "supplement": "suplementos", "gadget": "gadgets", "apparel": "ropa", "general": "productos"},
    "sources": "listados y reseñas de la competencia",
    "themes": {
        "skincare": {
            "feature": "la fórmula",
            "pains": [
                ["Acabado pegajoso que se apelmaza bajo el maquillaje", "Prueba de absorción en 10 s", 34, "Us vs. Them"],
                ["Se oxida y deja la piel amarillenta al mediodía", "Fórmula estabilizada + prueba en la etiqueta", 22, "Curiosity Gap"],
                ["Granitos tras la primera semana", "Sin fragancia, seguro para la barrera", 19, "Objection Killer"],
                ["Demasiado caro para un frasco diminuto", "Comparación de precio por uso", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "la etiqueta de ingredientes",
            "pains": [
                ["Pastillas demasiado grandes para tragar", "Prueba de tragar en cámara", 29, "Satisfying Demo"],
                ["No hace nada — sin efecto", "Prueba con la etiqueta de ingredientes", 27, "Curiosity Gap"],
                ["Aturdimiento o bajón al día siguiente", "Etiqueta limpia, nada escondido", 21, "Us vs. Them"],
                ["Dolor de estómago o efectos secundarios", "Formas queladas y suaves", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "el acabado",
            "pains": [
                ["Se rompe o se cae en una semana", "Prueba de resistencia en cámara", 31, "Satisfying Demo"],
                ["La batería se agota demasiado rápido", "Contador de batería a 30 días", 24, "Results"],
                ["Se siente frágil y tambaleante", "Prueba de torsión y flexión", 19, "Us vs. Them"],
                ["Una imitación más barata hace lo mismo", "Durabilidad lado a lado", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "la tela",
            "pains": [
                ["Talla mal y encoge tras un lavado", "Prueba de lavado y estiramiento", 30, "Satisfying Demo"],
                ["Rasca o se siente barato en la piel", "Primer plano de la tela + etiqueta", 24, "Curiosity Gap"],
                ["Se deshace por las costuras", "Prueba de tensión en costuras", 18, "Us vs. Them"],
                ["Demasiado caro para una prenda básica", "Desglose de coste por uso", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "los detalles",
            "pains": [
                ["No se parece a la foto — se ve barato", "Revelado sin filtros en una toma", 28, "Curiosity Gap"],
                ["Llegó tarde o dañado", "Unboxing + prueba del embalaje", 22, "Satisfying Demo"],
                ["Construcción frágil — no dura", "Prueba de resistencia de 30 días", 20, "Us vs. Them"],
                ["Más barato en otra web", "Comparación de precio + enlace", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "«{pain}» — esa es la queja n.º 1 en las reseñas de 1–3★. Mira cómo {brand} {product} la resuelve en 10 segundos.",
        "El {cat} de gran marca vs. {brand} {product}: probados cara a cara con «{pain}». Ganó {price_ref}.",
        "No estás arreglando «{pain}» — lo estás tapando. Este es el paso de 10 segundos que sí funciona.",
        "¿Por qué todas las reseñas de {cat} mencionan «{pain}»? La respuesta está en la etiqueta — {brand} ya la puso ahí.",
        "POV: por fin dejas de preocuparte por «{pain}» después de cambiar a {product} de {brand}.",
        "«{price_quote}» Mira cómo {product} se enfrenta a «{pain}» — y aprueba.",
        "La rutina de 3 pasos para {cat} que acaba con «{pain}» — con un solo producto: {brand} {product}.",
        "Día 1 vs. día 14 con {product} — «{pain}» desapareció. Ni yo me lo creo.",
        "Estás pagando por la etiqueta. {product} ataca «{pain}» de frente. {price_sentence}",
        "{product} de {brand} se agota porque de verdad arregla «{pain}» — vuelve a estar disponible hoy.",
    ],
    "note1": "Abre con la queja n.º 1 de las reseñas de 1–3★ («{pain}» — {share}% de menciones) y promete prueba en 10 segundos. Es el patrón de los Reels y Shorts de {cat} que más funcionan.",
    "visual2": "Pantalla dividida: el método antiguo vs. {brand} {product} en el mismo montaje. Acerca {feature} y mantén el resultado 2 segundos.",
    "broll": [
        ["Primer plano que recrea la queja n.º 1 de las reseñas: {pain}.", "«{pain}»"],
        ["Unboxing en una toma de {brand} {product} — etiqueta y {feature} en cuadro.", "{brand} · {product}"],
        ["Muestra la solución en cámara: primer plano de {feature}, sin cortes.", "{feature}"],
        ["Mismo ángulo y luz que el día 1 — uso real dos semanas después.", "Día 1 → Día 14"],
        ["Plano héroe del producto con la etiqueta de precio — señala el enlace en la bio.", "{price_cta}"],
    ],
    "kit_open": "«{pain}» es la queja n.º 1 en reseñas de 1–3★ — aquí tienes la prueba de 10 segundos con {brand} {product}.",
    "kit_long": "Leí las reseñas de 1–3★ de {product} y lo probé 14 días. La queja n.º 1 — «{pain}» — es justo lo que corrige.",
    "kit_post": "Opinión impopular: «{pain}» no es tu culpa. {product} de {brand} es la solución en 10 segundos — {price_cta}.",
    "script": [
        ["{hook1}", "Primer plano del gancho: {pain}"],
        ["Esto es {brand} {product} — hecho para arreglar «{pain}», no para taparlo.", "Primer plano de producto + etiqueta"],
        ["Aquí está la prueba: {feature} en una toma, sin cortes ni edición.", "Toma de demostración / textura"],
        ["Lo he usado 14 días. Día 1 vs. día 14 — la diferencia está en cámara.", "Pantalla antes / después"],
        ["{script_cta}", "Plano héroe + superposición CTA"],
    ],
    "script_cta_with": "Enlace en la bio — {price} y hoy envío gratis.",
    "script_cta_without": "Enlace en la bio — mira el precio antes de que se agote otra vez.",
    "price_ref_with": "el de {price}",
    "price_ref_without": "este",
    "price_quote_with": "¿{price} por {cat}? Es caro.",
    "price_quote_without": "¿De verdad vale la pena?",
    "price_sentence_with": "Cuesta {price}.",
    "price_sentence_without": "Está enlazado abajo.",
    "price_cta_with": "Enlace en la bio · {price}",
    "price_cta_without": "Enlace en la bio",
    "cues": [
        "Empieza con la forma incorrecta y corta a la solución — máximo 10 segundos.",
        "Texto en pantalla: «{pain}» → zoom a la etiqueta que prueba la solución.",
        "POV en primera persona con uso real — sin filtro ni voz en off.",
        "Sostén la etiqueta de precio y después la prueba — responde la objeción en voz alta.",
        "Tres pasos rápidos con números 1-2-3 en pantalla.",
        "Comparación lado a lado día 1 vs. día 14 con la misma luz.",
        "Pon la cuenta del coste por uso junto al precio.",
        "Pantalla de reposición o contador de stock y luego toca el enlace.",
    ],
    "mbroll": [
        ["Plano inicial: {product} con el gancho como texto en pantalla.", "{brand} · {product}"],
        ["Plano de prueba: demostración de {feature} en una toma.", "{feature}"],
        ["Resultado: día 1 vs. día 14 desde el mismo ángulo.", "Día 1 → Día 14"],
    ],
    "k_open_suffix": " Mira la prueba.",
    "k_long": "Leí por ti las reseñas de 1–3★ de {product}. {hook}",
    "k_post_suffix": " Desglose completo en los comentarios.",
}

L10N["fr"] = {
    "cats": {"skincare": "Soins de la peau", "beauty": "Beauté", "supplement": "Compléments", "gadget": "Gadgets", "apparel": "Prêt-à-porter", "general": "E-commerce"},
    "cats2": {"skincare": "soin de la peau", "beauty": "beauté", "supplement": "compléments", "gadget": "gadgets", "apparel": "vêtements", "general": "produits"},
    "sources": "fiches et avis concurrents",
    "themes": {
        "skincare": {
            "feature": "la formule",
            "pains": [
                ["Fini collant qui pelote sous le maquillage", "Test d'absorption en 10 s", 34, "Us vs. Them"],
                ["S'oxyde et jaunit la peau avant midi", "Formule stabilisée + preuve sur l'étiquette", 22, "Curiosity Gap"],
                ["Boutons après la première semaine", "Sans parfum, respecte la barrière cutanée", 19, "Objection Killer"],
                ["Trop cher pour un petit flacon", "Comparaison du prix par utilisation", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "l'étiquette des ingrédients",
            "pains": [
                ["Gélules trop grosses à avaler", "Test d'ingestion face caméra", 29, "Satisfying Demo"],
                ["Ne fait rien — aucun effet", "Preuve sur l'étiquette des ingrédients", 27, "Curiosity Gap"],
                ["Lourdeur ou coup de barre le lendemain", "Étiquette propre, rien de caché", 21, "Us vs. Them"],
                ["Crampes d'estomac ou effets secondaires", "Formes chélatées douces", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "la finition",
            "pains": [
                ["Casse ou tombe en une semaine", "Test de résistance face caméra", 31, "Satisfying Demo"],
                ["Batterie qui se vide beaucoup trop vite", "Compteur de batterie sur 30 jours", 24, "Results"],
                ["Finition fragile et branlante", "Test de torsion et de flexion", 19, "Us vs. Them"],
                ["Une copie moins chère fait pareil", "Durabilité côte à côte", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "le tissu",
            "pains": [
                ["Mauvaise taille — rétrécit après un lavage", "Test lavage et étirement", 30, "Satisfying Demo"],
                ["Gratte ou fait bas de gamme sur la peau", "Gros plan tissu + étiquette", 24, "Curiosity Gap"],
                ["Se défait aux coutures", "Test de résistance des coutures", 18, "Us vs. Them"],
                ["Trop cher pour une pièce basique", "Coût par utilisation détaillé", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "les détails",
            "pains": [
                ["Pas comme sur la photo — fait bas de gamme", "Révélation sans filtre en un plan", 28, "Curiosity Gap"],
                ["Livré en retard ou abîmé", "Unboxing + preuve de l'emballage", 22, "Satisfying Demo"],
                ["Fabrication fragile — ne dure pas", "Test de résistance sur 30 jours", 20, "Us vs. Them"],
                ["Moins cher ailleurs", "Comparatif de prix + lien", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "« {pain} » — c'est la plainte n° 1 des avis 1–3★. Regardez {brand} {product} régler ça en 10 secondes.",
        "Le {cat} de grande marque vs. {brand} {product} : testés face à face sur « {pain} ». Le gagnant : {price_ref}.",
        "Vous ne corrigez pas « {pain} » — vous le cachez. Voici l'étape de 10 secondes qui marche vraiment.",
        "Pourquoi tous les avis {cat} parlent de « {pain} » ? La réponse est sur l'étiquette — {brand} l'y a mise.",
        "POV : vous arrêtez enfin de vous inquiéter de « {pain} » après être passé à {product} de {brand}.",
        "« {price_quote} » Regardez {product} s'attaquer à « {pain} » — et réussir.",
        "La routine {cat} en 3 étapes qui met fin à « {pain} » — avec un seul produit : {brand} {product}.",
        "Jour 1 vs jour 14 avec {product} — « {pain} » a disparu. Je n'arrive toujours pas à y croire.",
        "Vous payez l'étiquette. {product} vise « {pain} » de plein fouet. {price_sentence}",
        "{product} de {brand} est toujours en rupture parce qu'il règle vraiment « {pain} » — de retour en stock aujourd'hui.",
    ],
    "note1": "Ouvre sur la plainte n° 1 des avis 1–3★ (« {pain} » — {share}% des mentions) et promet une preuve en 10 secondes. C'est le schéma des Reels et Shorts {cat} qui marchent le mieux.",
    "visual2": "Écran scindé : l'ancienne méthode vs {brand} {product} dans le même cadre. Zoomez sur {feature} et tenez le résultat 2 secondes.",
    "broll": [
        ["Gros plan qui recrée la plainte n° 1 des avis : {pain}.", "« {pain} »"],
        ["Unboxing en un plan de {brand} {product} — étiquette et {feature} à l'image.", "{brand} · {product}"],
        ["Montrez la solution à la caméra : gros plan sur {feature}, sans coupe.", "{feature}"],
        ["Même angle, même lumière que le jour 1 — usage réel deux semaines après.", "Jour 1 → Jour 14"],
        ["Plan héros du produit avec l'étiquette de prix — pointez le lien en bio.", "{price_cta}"],
    ],
    "kit_open": "« {pain} » est la plainte n° 1 des avis 1–3★ — voici le test de 10 secondes avec {brand} {product}.",
    "kit_long": "J'ai lu les avis 1–3★ de {product} et je l'ai testé 14 jours. La plainte n° 1 — « {pain} » — est exactement ce qu'il corrige.",
    "kit_post": "Avis tranchant : « {pain} » n'est pas de votre faute. {product} de {brand} est la solution en 10 secondes — {price_cta}.",
    "script": [
        ["{hook1}", "Gros plan du hook : {pain}"],
        ["Voici {brand} {product} — conçu pour corriger « {pain} », pas pour le masquer.", "Gros plan produit + étiquette"],
        ["Voici la preuve : {feature} en un seul plan, sans coupe ni montage.", "Plan démo / texture"],
        ["Je l'utilise depuis 14 jours. Jour 1 vs jour 14 — la différence est à l'image.", "Écran avant / après"],
        ["{script_cta}", "Plan héros + texte CTA"],
    ],
    "script_cta_with": "Lien en bio — {price}, et livraison offerte aujourd'hui.",
    "script_cta_without": "Lien en bio — vérifiez le prix avant la prochaine rupture.",
    "price_ref_with": "celui à {price}",
    "price_ref_without": "celui-ci",
    "price_quote_with": "{price} pour du {cat} ? C'est cher.",
    "price_quote_without": "Est-ce que ça vaut vraiment le coup ?",
    "price_sentence_with": "Il coûte {price}.",
    "price_sentence_without": "Il est en lien ci-dessous.",
    "price_cta_with": "Lien en bio · {price}",
    "price_cta_without": "Lien en bio",
    "cues": [
        "Ouvrez sur la mauvaise méthode, puis coupez vers la solution — 10 secondes max.",
        "Texte à l'écran : « {pain} » → zoom sur l'étiquette qui prouve la solution.",
        "POV à la première personne en usage réel — sans filtre ni voix off.",
        "Montrez l'étiquette de prix, puis la preuve — répondez à l'objection à voix haute.",
        "Trois étapes rapides avec les chiffres 1-2-3 à l'écran.",
        "Comparatif côte à côte jour 1 vs jour 14, même lumière.",
        "Affichez le coût par utilisation à côté du prix.",
        "Écran de réapprovisionnement ou compteur de stock, puis tapez le lien.",
    ],
    "mbroll": [
        ["Plan d'ouverture : {product} avec le hook en texte à l'écran.", "{brand} · {product}"],
        ["Plan preuve : démo de {feature} en un seul plan.", "{feature}"],
        ["Résultat : jour 1 vs jour 14, même angle.", "Jour 1 → Jour 14"],
    ],
    "k_open_suffix": " Regardez la preuve.",
    "k_long": "J'ai lu les avis 1–3★ de {product} à votre place. {hook}",
    "k_post_suffix": " Détail complet en commentaires.",
}

L10N["de"] = {
    "cats": {"skincare": "Hautpflege", "beauty": "Beauty", "supplement": "Nahrungsergänzung", "gadget": "Gadgets", "apparel": "Bekleidung", "general": "E-Commerce"},
    "cats2": {"skincare": "Hautpflege", "beauty": "Beauty", "supplement": "Nahrungsergänzung", "gadget": "Gadgets", "apparel": "Kleidung", "general": "Produkte"},
    "sources": "Wettbewerber-Listings & -Bewertungen",
    "themes": {
        "skincare": {
            "feature": "die Formel",
            "pains": [
                ["Klebriges Gefühl, das unter Make-up abrollt", "10-Sekunden-Absorptionstest", 34, "Us vs. Them"],
                ["Oxidiert und färbt die Haut bis mittags gelb", "Stabilisierte Formel + Etikett-Beweis", 22, "Curiosity Gap"],
                ["Pickel nach der ersten Woche", "Parfumfrei, hautschonend", 19, "Objection Killer"],
                ["Zu teuer für eine winzige Flasche", "Preis pro Anwendung im Vergleich", 14, "Price Callout"],
            ],
        },
        "supplement": {
            "feature": "das Inhaltsstoff-Etikett",
            "pains": [
                ["Tabletten zu groß zum Schlucken", "Schlucktest vor der Kamera", 29, "Satisfying Demo"],
                ["Wirkt einfach nicht — kein Effekt", "Beweis auf dem Inhaltsstoff-Etikett", 27, "Curiosity Gap"],
                ["Benommenheit oder Tief am nächsten Tag", "Sauberes Etikett, nichts versteckt", 21, "Us vs. Them"],
                ["Bauchkrämpfe oder Nebenwirkungen", "Sanfte chelatierte Formen", 16, "Objection Killer"],
            ],
        },
        "gadget": {
            "feature": "die Verarbeitung",
            "pains": [
                ["Geht kaputt oder fällt in einer Woche ab", "Belastungstest vor der Kamera", 31, "Satisfying Demo"],
                ["Akku ist viel zu schnell leer", "30-Tage-Akku-Zähler", 24, "Results"],
                ["Fühlt sich billig und wackelig an", "Torsions- & Biegetest", 19, "Us vs. Them"],
                ["Billige Kopie kann dasselbe", "Haltbarkeit Seite an Seite", 15, "Price Callout"],
            ],
        },
        "apparel": {
            "feature": "der Stoff",
            "pains": [
                ["Falsche Passform — schrumpft nach einer Wäsche", "Wasch- & Dehntest", 30, "Satisfying Demo"],
                ["Kratzt oder fühlt sich billig an", "Stoff-Nahaufnahme + Etikett", 24, "Curiosity Gap"],
                ["Geht an den Nähten auseinander", "Naht-Belastungstest", 18, "Us vs. Them"],
                ["Zu teuer für ein Basic", "Kosten pro Tragen im Detail", 15, "Price Callout"],
            ],
        },
        "general": {
            "feature": "die Details",
            "pains": [
                ["Nicht wie auf dem Foto — wirkt billig", "Ungeschönt in einem Take", 28, "Curiosity Gap"],
                ["Zu spät oder beschädigt angekommen", "Unboxing + Verpackungsbeweis", 22, "Satisfying Demo"],
                ["Billige Verarbeitung — hält nicht", "30-Tage-Belastungstest", 20, "Us vs. Them"],
                ["Auf einer anderen Seite günstiger", "Preisvergleich + Link", 15, "Price Callout"],
            ],
        },
    },
    "hooks": [
        "„{pain}“ — das ist Beschwerde Nr. 1 in 1–3★-Bewertungen. Sieh zu, wie {brand} {product} das in 10 Sekunden löst.",
        "Die große Marke vs. {brand} {product}: direkt verglichen bei „{pain}“. Gewonnen hat {price_ref}.",
        "Du behebst „{pain}“ nicht — du versteckst es. Hier ist der 10-Sekunden-Schritt, der wirklich funktioniert.",
        "Warum erwähnt jede {cat}-Bewertung „{pain}“? Die Antwort steht auf dem Etikett — {brand} hat sie dort hingesetzt.",
        "POV: Du machst dir endlich keine Sorgen mehr um „{pain}“, seit du auf {product} von {brand} umgestiegen bist.",
        "„{price_quote}“ Sieh zu, wie {product} „{pain}“ angeht — und besteht.",
        "Die 3-Schritte-{cat}-Routine, die „{pain}“ beendet — mit nur einem Produkt: {brand} {product}.",
        "Tag 1 vs. Tag 14 mit {product} — „{pain}“ ist weg. Ich kann es selbst kaum glauben.",
        "Du zahlst für das Etikett. {product} geht „{pain}“ direkt an. {price_sentence}",
        "{product} von {brand} ist ständig ausverkauft, weil es „{pain}“ wirklich behebt — heute wieder lieferbar.",
    ],
    "note1": "Eröffnet mit der Beschwerde Nr. 1 aus 1–3★-Bewertungen („{pain}“ — {share}% der Nennungen) und verspricht den Beweis in 10 Sekunden. Genau das Muster hinter den besten {cat}-Reels und -Shorts.",
    "visual2": "Splitscreen: die alte Methode vs. {brand} {product} im gleichen Aufbau. Zoom auf {feature} und halte das Ergebnis 2 Sekunden.",
    "broll": [
        ["Nahaufnahme, die Beschwerde Nr. 1 aus den Bewertungen nachstellt: {pain}.", "„{pain}“"],
        ["Unboxing von {brand} {product} in einem Take — Etikett und {feature} im Bild.", "{brand} · {product}"],
        ["Zeig die Lösung vor der Kamera: {feature} in Nahaufnahme, ohne Schnitt.", "{feature}"],
        ["Gleicher Winkel, gleiches Licht wie Tag 1 — echter Einsatz nach zwei Wochen.", "Tag 1 → Tag 14"],
        ["Heldenaufnahme des Produkts mit Preisschild — zeig auf den Link in der Bio.", "{price_cta}"],
    ],
    "kit_open": "„{pain}“ ist Beschwerde Nr. 1 in 1–3★-Bewertungen — hier ist der 10-Sekunden-Test mit {brand} {product}.",
    "kit_long": "Ich habe die 1–3★-Bewertungen zu {product} gelesen und es 14 Tage getestet. Beschwerde Nr. 1 — „{pain}“ — ist genau das, was es behebt.",
    "kit_post": "Heiße These: „{pain}“ ist nicht deine Schuld. {product} von {brand} ist die 10-Sekunden-Lösung — {price_cta}.",
    "script": [
        ["{hook1}", "Hook-Nahaufnahme: {pain}"],
        ["Das ist {brand} {product} — gemacht, um „{pain}“ zu beheben, nicht nur zu kaschieren.", "Produkt- + Etikett-Nahaufnahme"],
        ["Hier ist der Beweis: {feature} in einem Take — ohne Schnitt, ohne Bearbeitung.", "Demo- / Textur-Shot"],
        ["Ich nutze es seit 14 Tagen. Tag 1 vs. Tag 14 — der Unterschied ist im Bild.", "Vorher / Nachher Splitscreen"],
        ["{script_cta}", "Helden-Shot + CTA-Overlay"],
    ],
    "script_cta_with": "Link in der Bio — {price}, heute versandkostenfrei.",
    "script_cta_without": "Link in der Bio — schau dir den Preis an, bevor es wieder ausverkauft ist.",
    "price_ref_with": "der für {price}",
    "price_ref_without": "dieses hier",
    "price_quote_with": "{price} für {cat}? Das ist steil.",
    "price_quote_without": "Ist es das wirklich wert?",
    "price_sentence_with": "Es kostet {price}.",
    "price_sentence_without": "Der Link steht unten.",
    "price_cta_with": "Link in der Bio · {price}",
    "price_cta_without": "Link in der Bio",
    "cues": [
        "Mit dem falschen Weg starten, dann zum Fix schneiden — maximal 10 Sekunden.",
        "Bildschirmtext „{pain}“ → auf das Etikett zoomen, das den Fix beweist.",
        "Ich-Perspektive im echten Einsatz — kein Filter, kein Voiceover.",
        "Erst das Preisschild zeigen, dann den Beweis — Einwand laut beantworten.",
        "Drei schnelle Schritte mit 1-2-3 auf dem Bildschirm.",
        "Tag 1 vs. Tag 14 nebeneinander, gleiches Licht.",
        "Kosten-pro-Nutzung-Rechnung neben dem Preis einblenden.",
        "Restock-Screen oder Bestandszähler, dann auf den Link tippen.",
    ],
    "mbroll": [
        ["Eröffnungsbild: {product} mit dem Hook als Bildschirmtext.", "{brand} · {product}"],
        ["Beweis-Shot: {feature}-Demo in einem Take.", "{feature}"],
        ["Ergebnis: Tag 1 vs. Tag 14, gleicher Winkel.", "Tag 1 → Tag 14"],
    ],
    "k_open_suffix": " Sieh dir den Beweis an.",
    "k_long": "Ich habe die 1–3★-Bewertungen zu {product} für dich gelesen. {hook}",
    "k_post_suffix": " Volle Aufschlüsselung in den Kommentaren.",
}

# ---------------------------------------------------------------------------
# Channel-native content (all / reels / tiktok / shorts / threads / shopping [Shopify · Store] / amazon / tiktok_shop / x)
# Each channel has its own 10 hooks, hook-1 "why it works" note and 5-beat
# script for every supported language. "all" reuses the base L10N values.
# ---------------------------------------------------------------------------

from channel_l10n import CHANNEL_L10N, HOOK_DEFS, KIT_DEFS, BROLL_T, SCRIPT_T

MBROLL_T = ["0–2s", "2–10s", "10–18s"]

CHANNEL_NAMES = {
    "all": "All channels",
    "reels": "Instagram Reels",
    "tiktok": "TikTok",
    "shorts": "YouTube Shorts",
    "threads": "Threads",
    "shopping": "Shopify · Store",
    "amazon": "Amazon",
    "tiktok_shop": "TikTok Shop",
    "x": "X",
}

CHANNEL_KIT_ICONS = {
    "all": "i-note",
    "reels": "i-reel",
    "tiktok": "i-note",
    "shorts": "i-play",
    "threads": "i-at",
    "shopping": "i-bag",
    "amazon": "i-star",
    "tiktok_shop": "i-cart",
    "x": "i-xlogo",
}

# Four native format labels shown in the Channel Format Kit per channel.
CHANNEL_KIT_FORMATS = {
    "all": ["2-second hook", "Opening line · 0–3s", "Long-form intro · 0:00–0:12", "Text hook post"],
    "reels": ["Aesthetic opener · 0–2s", "Before / after", "Save-worthy list", "Share prompt"],
    "tiktok": ["Raw 1s hook", "Pattern break", "Comment reply", "UGC testimonial"],
    "shorts": ["Curiosity opener · 0–3s", "Retention beat · 3s", "Conclusion tease", "Payoff preview"],
    "threads": ["Text hook · 1 line", "Hot take", "List post", "Reply bait"],
    "shopping": ["PDP hero headline", "Benefit bullet stack", "Option & size guide", "Review / stock proof"],
    "amazon": ["Buy-box headline", "Bullet fix · objection", "A+ comparison module", "Star-rating defense"],
    "tiktok_shop": ["Cart-tag hook · 0–3s", "3-second demo", "Live deal / stock FOMO", "Checkout CTA"],
    "x": ["Thread #1 tweet", "Hot take · one line", "Bookmark list", "Repost / reply bait"],
}

# Each channel has its own 10-slot composition: (format tag, channel label).
CHANNEL_HOOK_DEFS = {
    "all": HOOK_DEFS,
    "reels": [
        ("POV", "Instagram Reels · Save hook"),
        ("Satisfying Demo", "Instagram Reels · Aesthetic 0–2s"),
        ("Results", "Instagram Reels · Before / after"),
        ("Routine", "Instagram Reels · Save-worthy list"),
        ("Testimonial", "Instagram Reels · Share-bait"),
        ("Objection Killer", "Instagram Reels · Save + DM"),
        ("Curiosity Gap", "Instagram Reels · Mood opener"),
        ("Mistake", "Instagram Reels · Visual hook"),
        ("Tutorial", "Instagram Reels · How-to save"),
        ("Price Callout", "Instagram Reels · Caption CTA"),
    ],
    "tiktok": [
        ("Pain-Point Callout", "TikTok · 1s raw hook"),
        ("Mistake", "TikTok · 2s pattern break"),
        ("POV", "TikTok · Native UGC"),
        ("Curiosity Gap", "TikTok · 1–2s hook"),
        ("Satisfying Demo", "TikTok · Raw demo"),
        ("Results", "TikTok · Comment reply"),
        ("Testimonial", "TikTok · UGC testimonial"),
        ("Tutorial", "TikTok · Fast how-to"),
        ("Urgency", "TikTok Shop · Low-stock"),
        ("Objection Killer", "TikTok · Reply-to-comment"),
    ],
    "shorts": [
        ("Curiosity Gap", "YouTube Shorts · 0–3s curiosity"),
        ("Mistake", "YouTube Shorts · Retention hook"),
        ("Pain-Point Callout", "YouTube Shorts · Conclusion teased"),
        ("Objection Killer", "YouTube Shorts · 3s stop-scroll"),
        ("Results", "YouTube Shorts · Payoff preview"),
        ("Us vs. Them", "YouTube Shorts · Comparison"),
        ("Tutorial", "YouTube Shorts · 3-step"),
        ("Satisfying Demo", "YouTube Shorts · Visual proof"),
        ("Price Callout", "YouTube Shorts · Value reveal"),
        ("Urgency", "YouTube Shorts · Watch to end"),
    ],
    "threads": [
        ("Curiosity Gap", "Threads · Text hook"),
        ("Mistake", "Threads · Hot take"),
        ("Pain-Point Callout", "Threads · Short punch"),
        ("Us vs. Them", "Threads · Debate"),
        ("Objection Killer", "Threads · Reply bait"),
        ("Results", "Threads · 14-day log"),
        ("Price Callout", "Threads · Price list"),
        ("Testimonial", "Threads · Confession"),
        ("Tutorial", "Threads · 3-line list"),
        ("POV", "Threads · Poll bait"),
    ],
    "shopping": [
        ("Curiosity Gap", "Shopify · Store · Hero headline"),
        ("Objection Killer", "Store · Benefit bullets"),
        ("Us vs. Them", "Store · Comparison table"),
        ("Results", "Store · Before / after proof"),
        ("Testimonial", "Store · Review block"),
        ("Pain-Point Callout", "Store · Problem / solution"),
        ("Tutorial", "Store · How to use"),
        ("Mistake", "Store · Option guide"),
        ("Price Callout", "Store · Bundle / offer"),
        ("Urgency", "Store · Shipping / stock note"),
    ],
    "amazon": [
        ("Price Callout", "Amazon · Buy-box headline"),
        ("Objection Killer", "Amazon · Bullet fix"),
        ("Us vs. Them", "Amazon · Comparison row"),
        ("Results", "Amazon · A+ module"),
        ("Testimonial", "Amazon · Star-rating defense"),
        ("Pain-Point Callout", "Amazon · Bullet #1"),
        ("Curiosity Gap", "Amazon · A+ headline"),
        ("Mistake", "Amazon · Objection bullet"),
        ("Tutorial", "Amazon · How-to bullet"),
        ("Urgency", "Amazon · Offer headline"),
    ],
    "tiktok_shop": [
        ("Urgency", "TikTok Shop · Cart-tag hook"),
        ("Satisfying Demo", "TikTok Shop · 3s demo"),
        ("Price Callout", "TikTok Shop · Live deal"),
        ("POV", "TikTok Shop · Shoppable UGC"),
        ("Testimonial", "TikTok Shop · Buyer review"),
        ("Objection Killer", "TikTok Shop · Reply-to-comment"),
        ("Results", "TikTok Shop · Before / after"),
        ("Tutorial", "TikTok Shop · How-to → cart"),
        ("Pain-Point Callout", "TikTok Shop · 1s hook"),
        ("Curiosity Gap", "TikTok Shop · Stock FOMO"),
    ],
    "x": [
        ("Curiosity Gap", "X · Thread #1 tweet"),
        ("Pain-Point Callout", "X · Hot take"),
        ("Mistake", "X · Quote-bait"),
        ("Us vs. Them", "X · Debate post"),
        ("Objection Killer", "X · Reply bait"),
        ("Results", "X · 14-day log"),
        ("Tutorial", "X · Bookmark list"),
        ("Price Callout", "X · Price breakdown"),
        ("Testimonial", "X · Confession"),
        ("POV", "X · Repost bait"),
    ],
}


def make_ctx(lang, category, brand, product, price, theme, pains, feature):
    t = L10N[lang]
    has_price = bool(price)
    p = price or ""
    cat_inline = t["cats2"][category]

    def sub(x):
        return fill(x, {"price": p, "cat": cat_inline})

    return {
        "brand": brand,
        "product": product,
        "price": p,
        "price_ref": sub(t["price_ref_with"]) if has_price else t["price_ref_without"],
        "price_quote": sub(t["price_quote_with"]) if has_price else t["price_quote_without"],
        "price_sentence": sub(t["price_sentence_with"]) if has_price else t["price_sentence_without"],
        "price_cta": sub(t["price_cta_with"]) if has_price else t["price_cta_without"],
        "script_cta": sub(t["script_cta_with"]) if has_price else t["script_cta_without"],
        "cat": cat_inline,
        "feature": feature,
        "pain": pains[0][0],
        "pain2": pains[1][0],
        "pain3": pains[2][0],
        "pain4": pains[3][0],
        "share": pains[0][2],
    }


# ---------------------------------------------------------------------------
# Optional custom prompt ("요구사항 입력") — max 400 chars.
# Even on the rule-engine fallback (no OpenAI), a non-empty prompt is woven
# into 3 hooks and note1 so the user's instructions are visible immediately.
# ---------------------------------------------------------------------------

PROMPT_HOOK_WRAP = {
    "en": ["{hook} — per your brief: {kw}.", "{hook} — tuned to your brief: {kw}.", "{hook} — brief applied: {kw}."],
    "ko": ["{hook} — 요청 반영: {kw}.", "{hook} — 요청하신 대로: {kw}.", "{hook} — 요구사항 적용: {kw}."],
    "ja": ["{hook} — ご指定を反映：{kw}。", "{hook} — ご要望どおり：{kw}。", "{hook} — 要件を適用：{kw}。"],
    "zh": ["{hook} — 按要求调整：{kw}。", "{hook} — 按你的要求：{kw}。", "{hook} — 已应用需求：{kw}。"],
    "ar": ["{hook} — حسب طلبك: {kw}.", "{hook} — كما طلبت: {kw}.", "{hook} — طُبّق طلبك: {kw}."],
    "es": ["{hook} — según tu indicación: {kw}.", "{hook} — como pediste: {kw}.", "{hook} — requisito aplicado: {kw}."],
    "fr": ["{hook} — selon votre consigne : {kw}.", "{hook} — comme demandé : {kw}.", "{hook} — exigence appliquée : {kw}."],
    "de": ["{hook} — laut deiner Vorgabe: {kw}.", "{hook} — wie gewünscht: {kw}.", "{hook} — Vorgabe umgesetzt: {kw}."],
}

PROMPT_NOTE_SUFFIX = {
    "en": " Custom brief applied: {kw}.",
    "ko": " 요청 반영: {kw}.",
    "ja": " ご指定を反映：{kw}。",
    "zh": " 已按要求调整：{kw}。",
    "ar": " حسب طلبك: {kw}.",
    "es": " Según tu indicación: {kw}.",
    "fr": " Selon votre consigne : {kw}.",
    "de": " Laut deiner Vorgabe: {kw}.",
}


def clean_prompt(raw):
    """Normalizes the optional custom prompt. Returns '' when empty."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raw = str(raw)
    prompt = re.sub(r"\s+", " ", raw).strip()
    return prompt[:PROMPT_MAX_CHARS].strip()


def prompt_keywords(prompt, limit=3):
    """Splits the prompt into up to `limit` short keyword phrases."""
    raw = clean_prompt(prompt)
    if not raw:
        return []
    parts = re.split(r"[\n,;/·•|]+|\s+-\s+", raw)
    segs = []
    for part in parts:
        seg = re.sub(r"\s+", " ", part).strip(" .。-—")
        if len(seg) < 2:
            continue
        if len(seg) > 42:
            seg = seg[:42].rstrip()
        if seg and seg not in segs:
            segs.append(seg)
        if len(segs) >= limit:
            break
    if not segs:
        short = raw[:42].strip()
        if short:
            segs = [short]
    return segs


def apply_prompt_to_copy(lang, hook_texts, note1, prompt):
    """Adapts hook tone/angle from the user's custom brief without appending raw prompt tags."""
    p = clean_prompt(prompt)
    if not p:
        return hook_texts, note1
    low = p.lower()
    out = list(hook_texts)
    if lang == "ko":
        if any(w in p for w in ("반말", "친근", "친구")):
            swaps = [
                ("보여드릴게요.", "보여줄게."),
                ("해 봤습니다.", "해 봤어."),
                ("확인하세요.", "확인해 봐."),
                ("사라집니다.", "사라져."),
                ("남습니다.", "남아."),
                ("입니다.", "이야."),
                ("계셨던 겁니다.", "냈던 거야."),
                ("잡았습니다.", "잡았어."),
                ("납득됩니다.", "납득될걸."),
                ("컷합니다.", "끝."),
                ("올라옵니다.", "올라와."),
            ]
            for i, h in enumerate(out):
                for a, b in swaps:
                    h = h.replace(a, b)
                out[i] = h
        if any(w in p for w in ("세게", "강하게", "자극", "후킹", "어그로")):
            if out:
                out[0] = "솔직히 이거 모르면 손해입니다 — " + out[0]
            if len(out) > 2:
                out[2] = "아직도 이거 그냥 쓰세요? " + out[2]
        if any(w in p for w in ("가성비", "가격", "싼", "할인", "돈")):
            if len(out) > 1:
                out[1] = out[1].replace("정면 비교해 봤습니다.", "가격 대비 성능까지 정면 비교해 봤습니다.")
        if any(w in p for w in ("짧게", "한줄", "간결")):
            out = [h.split(" — ")[0].strip() if " — " in h else h for h in out]
    else:
        if any(w in low for w in ("bold", "strong", "aggressive", "viral", "edgy")):
            if out:
                out[0] = "Stop scrolling — " + out[0]
        if any(w in low for w in ("short", "concise", "brief", "punchy")):
            out = [h.split(" — ")[0].strip() if " — " in h else h for h in out]
        if any(w in low for w in ("price", "budget", "cheap", "value", "deal")):
            if len(out) > 8:
                out[8] = "Why pay 3x more? " + out[8]
    return out, note1


def build_bundle(lang, category, brand, product, price, extracted_features, channel="all", prompt=""):
    """Builds every localized text piece for one language and channel."""
    t = L10N[lang]
    if channel not in ALLOWED_CHANNELS:
        channel = "all"
    theme = THEME_BY_CATEGORY.get(category, "general")
    theme_t = t["themes"][theme]
    pains = theme_t["pains"]
    feature = (extracted_features[0] if extracted_features else "") or theme_t["feature"]
    ctx = make_ctx(lang, category, brand, product, price, theme, pains, feature)

    ch_pack = CHANNEL_L10N.get(lang, {}).get(channel) if channel != "all" else None
    hook_tpls = ch_pack["hooks"] if ch_pack else t["hooks"]
    note_tpl = ch_pack["note"] if ch_pack else t["note1"]
    script_tpl = ch_pack["script"] if ch_pack else t["script"]

    hook_texts = [fill(x, ctx) for x in hook_tpls]
    ctx_h = dict(ctx)
    ctx_h["hook1"] = hook_texts[0]

    note1 = fill(note_tpl, ctx)
    if prompt:
        hook_texts, note1 = apply_prompt_to_copy(lang, hook_texts, note1, prompt)
    visual2 = fill(t["visual2"], ctx)

    broll = [
        {"t": BROLL_T[i], "shot": fill(t["broll"][i][0], ctx), "overlay": fill(t["broll"][i][1], ctx)}
        for i in range(5)
    ]
    if channel == "all":
        kit_texts = [
            hook_texts[0],
            fill(t["kit_open"], ctx),
            fill(t["kit_long"], ctx),
            fill(t["kit_post"], ctx),
        ]
        channel_kit = [
            {"icon": KIT_DEFS[i][0], "platform": KIT_DEFS[i][1], "format": KIT_DEFS[i][2], "text": kit_texts[i]}
            for i in range(4)
        ]
    else:
        cf = CHANNEL_KIT_FORMATS[channel]
        cname = CHANNEL_NAMES[channel]
        cicon = CHANNEL_KIT_ICONS[channel]
        channel_kit = [
            {"icon": cicon, "platform": cname, "format": cf[i], "text": hook_texts[i]}
            for i in range(4)
        ]
    script = [
        {"t": SCRIPT_T[i], "vo": fill(script_tpl[i][0], ctx_h), "shot": fill(script_tpl[i][1], ctx)}
        for i in range(5)
    ]
    cues = [fill(c, ctx) for c in t["cues"]]
    mbroll = [
        {"t": MBROLL_T[i], "shot": fill(t["mbroll"][i][0], ctx), "overlay": fill(t["mbroll"][i][1], ctx)}
        for i in range(3)
    ]
    pain_rows = [
        {"pain": p[0], "share": p[2], "angle": p[1], "format": p[3]}
        for p in pains
    ]

    def make_kits(hook_text, hook_ctx):
        if channel == "all":
            long_text = fill(t["k_long"], hook_ctx)
            return [
                {"icon": "i-note", "platform": "TikTok · Reels", "format": "2-second hook", "text": hook_text},
                {"icon": "i-play", "platform": "YouTube Shorts", "format": "Opening line · 0–3s", "text": hook_text + t["k_open_suffix"]},
                {"icon": "i-film", "platform": "YouTube Review", "format": "Long-form intro · 0:00–0:12", "text": long_text},
                {"icon": "i-at", "platform": "Threads", "format": "Text hook post", "text": hook_text + t["k_post_suffix"]},
            ]
        cname = CHANNEL_NAMES[channel]
        cicon = CHANNEL_KIT_ICONS[channel]
        cf = CHANNEL_KIT_FORMATS[channel]
        long_text = fill(t["k_long"], hook_ctx)
        return [
            {"icon": cicon, "platform": cname, "format": cf[0], "text": hook_text},
            {"icon": "i-play", "platform": "YouTube Shorts", "format": "Opening line · 0–3s", "text": hook_text + t["k_open_suffix"]},
            {"icon": "i-film", "platform": "YouTube Review", "format": "Long-form intro · 0:00–0:12", "text": long_text},
            {"icon": "i-at", "platform": "Threads", "format": "Text hook post", "text": hook_text + t["k_post_suffix"]},
        ]

    return {
        "category": t["cats"][category],
        "sources": t["sources"],
        "channel": channel,
        "hook_texts": hook_texts,
        "note1": note1,
        "visual2": visual2,
        "broll": broll,
        "channel_kit": channel_kit,
        "pain_rows": pain_rows,
        "script": script,
        "cues": cues,
        "mbroll": mbroll,
        "make_kits": make_kits,
        "ctx": ctx,
        "feature": feature,
    }


def build_response(lang, url, extracted, source, channel="all", prompt=""):
    if channel not in ALLOWED_CHANNELS:
        channel = "all"
    prompt = clean_prompt(prompt)
    brand = extracted.get("brand") or "Your Brand"
    product = extracted.get("product") or "Your Product"
    price = extracted.get("price") or ""
    category = extracted.get("category") or "general"
    features = extracted.get("features") or []
    platform = extracted.get("platform") or "Product URL"

    primary = build_bundle(lang, category, brand, product, price, features, channel, prompt)
    pair_lang = "ko" if lang == "en" else "en"
    pair = build_bundle(pair_lang, category, brand, product, price, features, channel, prompt)

    hook_defs = CHANNEL_HOOK_DEFS.get(channel, HOOK_DEFS)
    hook_texts = primary["hook_texts"]
    pair_texts = pair["hook_texts"]

    pack = {
        "category": primary["category"],
        "sources": primary["sources"],
        "hook1": {
            "tag": hook_defs[0][0],
            "ch": hook_defs[0][1],
            "text": hook_texts[0],
            "note": primary["note1"],
            "broll": primary["broll"],
        },
        "hook2": {
            "tag": hook_defs[1][0],
            "ch": hook_defs[1][1],
            "text": hook_texts[1],
            "visual": primary["visual2"],
        },
        "hooks": [
            {"tag": hook_defs[i][0], "ch": hook_defs[i][1], "text": hook_texts[i]}
            for i in range(2, 10)
        ],
        "channelKit": primary["channel_kit"],
        "painPoints": primary["pain_rows"],
        "script": primary["script"],
    }

    unified = []
    for i in range(10):
        if i == 0:
            cue = primary["note1"]
            broll = primary["broll"]
            kits = primary["channel_kit"]
        elif i == 1:
            cue = primary["visual2"]
            broll = primary["mbroll"]
            ctx_hook = dict(primary["ctx"])
            ctx_hook["hook"] = hook_texts[i]
            kits = primary["make_kits"](hook_texts[i], ctx_hook)
        else:
            cue = primary["cues"][i - 2]
            broll = primary["mbroll"]
            ctx_hook = dict(primary["ctx"])
            ctx_hook["hook"] = hook_texts[i]
            kits = primary["make_kits"](hook_texts[i], ctx_hook)
        unified.append({
            "n": i + 1,
            "tag": hook_defs[i][0],
            "ch": hook_defs[i][1],
            "hook": hook_texts[i],
            "trans": pair_texts[i],
            "cue": cue,
            "broll": broll,
            "kits": kits,
        })

    # deterministic metrics (no randomness/timestamps)
    h = stable_hash(url)
    review_count = extracted.get("review_count")
    if review_count:
        reviews_scanned = "{:,}".format(int(review_count))
    else:
        reviews_scanned = "{:,}".format(900 + (h % 2300))

    strength = extracted.get("confidence_strength")
    if not strength:
        base = {"skincare": 93, "beauty": 92, "supplement": 91, "gadget": 94, "apparel": 90, "general": 88}
        strength = base.get(category, 88) + (2 if price else 0) + (2 if extracted.get("rating") else 0)
        strength = min(97, strength)

    meta = {
        "brand": brand,
        "product": product,
        "price": price or None,
        "rating": extracted.get("rating"),
        "reviewsScanned": reviews_scanned,
        "strength": int(strength),
        "platform": platform,
        "category": category,
    }

    return {
        "ok": True,
        "url": url,
        "lang": lang,
        "channel": channel,
        "prompt": prompt,
        "source": source,
        "live_backend": True,
        "ai_model": AI_MODEL_FALLBACK,
        "meta": meta,
        "pack": pack,
        "secondary": {"hook1": pair_texts[0], "hook2": pair_texts[1]},
        "hooks": unified,
        "script": primary["script"],
        "matrix": primary["pain_rows"],
        "extracted": {
            "title": extracted.get("title", ""),
            "brand": brand,
            "price": price,
            "currency": extracted.get("currency", ""),
            "category": category,
            "features": features,
            "feature_used": primary["feature"],
            "description": extracted.get("description", ""),
            "source": source,
        },
    }


# ---------------------------------------------------------------------------
# Optional OpenAI gpt-4o-mini copy generation (graceful rule-engine fallback)
# ---------------------------------------------------------------------------

LANG_NAMES = {
    "en": "English", "ko": "Korean", "ja": "Japanese", "zh": "Simplified Chinese",
    "ar": "Arabic", "es": "Spanish", "fr": "French", "de": "German",
}

AI_ALLOWED_TAGS = (
    "Pain-Point Callout", "Us vs. Them", "Mistake", "Curiosity Gap", "POV",
    "Objection Killer", "Tutorial", "Results", "Price Callout", "Urgency",
    "Satisfying Demo", "Testimonial", "Routine",
)

CHANNEL_BRIEFS = {
    "all": "a balanced mix of Instagram Reels, TikTok, YouTube Shorts, Amazon detail-page, TikTok Shop, Shopify · Store, Threads and X hooks",
    "reels": "Instagram Reels — save/share-driven, visual, mood-led, before/after tone",
    "tiktok": "TikTok — a 1–2 second straight-to-the-point hook in raw UGC / comment-reply tone",
    "shorts": "YouTube Shorts — curiosity / conclusion-tease opening that stops the first-3-second drop-off",
    "threads": "Threads — text-only hook posts (short fact punch, hot take, debate, list). NOT video scripts",
    "shopping": "Shopify · Store — product detail page copy (also Coupang/Naver Smart Store): hero headline, benefit bullets, comparison table, option/size guide, review proof and stock note that convert on the page",
    "amazon": "Amazon — detail page / A+ copy: buy-box headline, objection-killer bullets, comparison points and star-rating defense that lift conversion",
    "tiktok_shop": "TikTok Shop — shoppable video: 1–3s cart-tag tap hook, live deal / stock FOMO, 3-second one-take demo straight to checkout",
    "x": "X (Twitter) — text-only thread posts: thread #1 tweet hook, contrarian one-liner, bookmark / repost-worthy list. NOT video scripts",
}


def _openai_call(system_text, user_text):
    """POST to OpenAI chat completions. Returns a dict or None on any failure."""
    if not OPENAI_API_KEY:
        return None
    try:
        resp = requests.post(
            OPENAI_URL,
            headers={
                "Authorization": "Bearer " + OPENAI_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "model": OPENAI_MODEL,
                "temperature": 0.7,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_text},
                    {"role": "user", "content": user_text},
                ],
            },
            timeout=OPENAI_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        # Timeout, network error, bad JSON, quota, ... → caller falls back to rules.
        return None


def _parse_json_object(text):
    """Leniently parse a JSON object out of a model reply (strips code fences / prose)."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(s[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _anthropic_call(system_text, user_text):
    """POST to the Anthropic Messages API. Returns a dict or None on any failure."""
    if not ANTHROPIC_API_KEY:
        return None
    try:
        resp = requests.post(
            ANTHROPIC_URL,
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
            },
            json={
                "model": ANTHROPIC_MODEL,
                "max_tokens": ANTHROPIC_MAX_TOKENS,
                "temperature": 0.7,
                "system": system_text,
                "messages": [{"role": "user", "content": user_text}],
            },
            timeout=ANTHROPIC_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        blocks = data.get("content")
        if not isinstance(blocks, list):
            return None
        text = "".join(
            b.get("text", "") for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
        return _parse_json_object(text)
    except Exception:
        # Timeout, network error, bad JSON, overloaded, ... → caller falls back.
        return None


def _clean_ai_copy_part(raw):
    """Validates hooks[10] + note1 + visual2 (the 'copy' half of the reply)."""
    if not isinstance(raw, dict):
        return None
    hooks = raw.get("hooks")
    if not isinstance(hooks, list) or len(hooks) < 10:
        return None
    hooks = [str(x).strip() for x in hooks[:10]]
    if any(not h for h in hooks):
        return None
    note1 = str(raw.get("note1") or "").strip()
    visual2 = str(raw.get("visual2") or "").strip()
    if not note1 or not visual2:
        return None
    return {"hooks": hooks, "note1": note1, "visual2": visual2}


def _clean_ai_support_part(raw, base):
    """Validates broll[5] + script[5] + painPoints[4] (the 'support' half of the reply)."""
    if not isinstance(raw, dict):
        return None
    raw_broll = raw.get("broll") if isinstance(raw.get("broll"), list) else []
    broll = []
    for i in range(5):
        item = raw_broll[i] if i < len(raw_broll) and isinstance(raw_broll[i], dict) else {}
        shot = str(item.get("shot") or "").strip()
        overlay = str(item.get("overlay") or "").strip()
        if not shot and not overlay:
            return None
        broll.append({"t": BROLL_T[i], "shot": shot or overlay, "overlay": overlay})

    raw_script = raw.get("script") if isinstance(raw.get("script"), list) else []
    script = []
    for i in range(5):
        item = raw_script[i] if i < len(raw_script) and isinstance(raw_script[i], dict) else {}
        vo = str(item.get("vo") or "").strip()
        shot = str(item.get("shot") or "").strip()
        if not vo:
            return None
        script.append({"t": SCRIPT_T[i], "vo": vo, "shot": shot})

    base_pains = base["pack"]["painPoints"]
    raw_pains = raw.get("painPoints") if isinstance(raw.get("painPoints"), list) else []
    pains = []
    for i in range(4):
        item = raw_pains[i] if i < len(raw_pains) and isinstance(raw_pains[i], dict) else {}
        pain = str(item.get("pain") or "").strip()
        if not pain:
            return None
        try:
            share = int(round(float(item.get("share"))))
        except Exception:
            share = base_pains[i]["share"] if i < len(base_pains) else 20
        share = max(1, min(99, share))
        angle = str(item.get("angle") or "").strip() or (base_pains[i]["angle"] if i < len(base_pains) else "")
        fmt = str(item.get("format") or "").strip()
        if fmt not in AI_ALLOWED_TAGS:
            fmt = base_pains[i]["format"] if i < len(base_pains) else "Curiosity Gap"
        pains.append({"pain": pain, "share": share, "angle": angle, "format": fmt})
    return {"broll": broll, "script": script, "painPoints": pains}


def _clean_ai_content(raw, base):
    """Validate and normalize the model's JSON. Returns None when unusable."""
    copy_part = _clean_ai_copy_part(raw)
    if copy_part is None:
        return None
    support_part = _clean_ai_support_part(raw, base)
    if support_part is None:
        return None
    out = dict(copy_part)
    out.update(support_part)
    return out


def _build_copy_request(lang, url, extracted, base, channel, prompt="", part="all"):
    """Builds the copywriting prompt for any AI provider: (system_text, user_text).

    part="all" asks for the whole JSON in one reply; "copy" (hooks + note1 + visual2)
    and "support" (broll + script + painPoints) are the two halves Claude is asked for
    in parallel, so the reply arrives in about half the time.
    """
    prompt = clean_prompt(prompt)
    hook_defs = CHANNEL_HOOK_DEFS.get(channel, HOOK_DEFS)
    meta = base["meta"]
    slots = [
        {"n": i + 1, "tag": hook_defs[i][0], "where": hook_defs[i][1]}
        for i in range(10)
    ]
    system_text = (
        "You are HookFlow's senior short-form copywriter. "
        "Write every string in the requested target language only. "
        "Return one JSON object and nothing else (no markdown, no code fences, no prose before or after): "
        "the reply must start with { and end with }. "
        "Never invent certifications, lab results, awards, prices, discounts or medical claims; "
        "stay grounded in the product facts and review pain points provided. "
        "Keep the whole JSON compact (about 1,000 tokens or less) so it returns fast: "
        "each hook at most 18 words (Korean/Japanese/Chinese at most 42 characters), "
        "note1 and visual2 at most 25 words, each broll shot/overlay at most 12 words, "
        "each script vo at most 20 words, painPoints pain at most 8 words and angle at most 6 words, "
        "while keeping all 10 hooks distinct. "
        "If user_custom_instructions are provided, treat them as the top-priority creative direction: "
        "follow them over the channel brief for tone, audience and emphasis, and reflect them explicitly "
        "in at least three hooks, note1 and the script."
    )
    if part == "copy":
        system_text += (
            " This reply is only the copy part: hooks, note1 and visual2 — "
            "do not include broll, script or painPoints."
        )
        task_text = "Write the hook copy only: 10 channel-native hooks plus note1 and visual2 for this product."
    elif part == "support":
        system_text += (
            " This reply is only the support part: broll, script and painPoints — "
            "do not include hooks, note1 or visual2."
        )
        task_text = "Write the production support only: broll, a 25-second UGC script and competitor painPoints for this product."
    else:
        task_text = "Write channel-native social hooks and a 25-second UGC script for this product."
    task = {
        "task": task_text,
        "reply_part": part,
        "target_language": LANG_NAMES.get(lang, "English"),
        "language_code": lang,
        "channel": channel,
        "channel_brief": CHANNEL_BRIEFS.get(channel, CHANNEL_BRIEFS["all"]),
        "user_custom_instructions": prompt,
        "user_custom_instructions_priority": "highest" if prompt else "none",
        "product": {
            "url": url,
            "brand": meta.get("brand"),
            "product": meta.get("product"),
            "price": meta.get("price"),
            "category": extracted.get("category") or meta.get("category"),
            "features": extracted.get("features") or [],
            "title": extracted.get("title") or "",
        },
        "hook_slots": slots,
        "source_pain_points": base["pack"]["painPoints"],
    }
    channel_rule = (
        "For Threads and X hooks write plain-text posts (no camera/shots talk). "
        "For Amazon write detail-page copy (buy-box headline, objection-killer bullet, comparison point, star-rating defense). "
        "For TikTok Shop push the cart-tag tap, stock/deal FOMO and a 3-second demo straight to checkout. "
        "For Shopify · Store write PDP hero headline, benefit bullet, comparison and review proof."
    )
    prompt_rule = (
        "If user_custom_instructions is non-empty, it overrides tone, audience and emphasis: "
        "weave it into at least 3 hooks, note1 and the script."
    )
    if part == "copy":
        task["rules"] = [
            "hooks: exactly 10 strings, slot n follows hook_slots[n-1] (tag angle, where it lives). Make all 10 different.",
            "note1: 1-2 sentences on why hook #1 works for this channel (may cite the top pain-point share).",
            "visual2: one visual direction sentence for hook #2.",
            channel_rule,
            prompt_rule,
            "Output JSON schema (ONLY these keys): {\"hooks\":[10 strings],\"note1\":string,\"visual2\":string}",
        ]
    elif part == "support":
        task["rules"] = [
            "broll: exactly 5 objects for hook #1, each {shot, overlay}.",
            "script: exactly 5 beats for a 25s vertical UGC script, each {vo, shot}; beat 1 is the opening hook line (same angle as hook_slots[0]).",
            "painPoints: exactly 4 competitor review pain points, each {pain, share (integer percent), angle, format}; format must be one of " + ", ".join(AI_ALLOWED_TAGS) + ".",
            "If user_custom_instructions is non-empty, it overrides tone, audience and emphasis: weave it into the script.",
            "Output JSON schema (ONLY these keys): {\"broll\":[{\"shot\":string,\"overlay\":string}],\"script\":[{\"vo\":string,\"shot\":string}],\"painPoints\":[{\"pain\":string,\"share\":number,\"angle\":string,\"format\":string}]}",
        ]
    else:
        task["rules"] = [
            "hooks: exactly 10 strings, slot n follows hook_slots[n-1] (tag angle, where it lives). Make all 10 different.",
            "note1: 1-2 sentences on why hook #1 works for this channel (may cite the top pain-point share).",
            "visual2: one visual direction sentence for hook #2.",
            "broll: exactly 5 objects for hook #1, each {shot, overlay}.",
            "script: exactly 5 beats for a 25s vertical UGC script, each {vo, shot}; beat 1 uses hook #1 as the voiceover.",
            "painPoints: exactly 4 competitor review pain points, each {pain, share (integer percent), angle, format}; format must be one of " + ", ".join(AI_ALLOWED_TAGS) + ".",
            channel_rule,
            prompt_rule,
            "Output JSON schema: {\"hooks\":[10 strings],\"note1\":string,\"visual2\":string,\"broll\":[{\"shot\":string,\"overlay\":string}],\"script\":[{\"vo\":string,\"shot\":string}],\"painPoints\":[{\"pain\":string,\"share\":number,\"angle\":string,\"format\":string}]}",
        ]
    return system_text, json.dumps(task, ensure_ascii=False)


def openai_generate_copy(lang, url, extracted, base, channel, prompt=""):
    """Ask gpt-4o-mini for channel-native copy. Returns cleaned dict or None."""
    if not OPENAI_API_KEY:
        return None
    system_text, user_text = _build_copy_request(lang, url, extracted, base, channel, prompt)
    raw = _openai_call(system_text, user_text)
    return _clean_ai_content(raw, base)


def anthropic_generate_copy(lang, url, extracted, base, channel, prompt=""):
    """Ask Claude (Anthropic Messages API) for channel-native copy. Returns cleaned dict or None.

    Two requests (hooks/notes and broll/script/matrix) run in parallel and are merged, so a
    Korean/Japanese reply lands in roughly half the latency of one big completion (~6-8 s).
    """
    if not ANTHROPIC_API_KEY:
        return None
    sys_copy, user_copy = _build_copy_request(lang, url, extracted, base, channel, prompt, part="copy")
    sys_support, user_support = _build_copy_request(lang, url, extracted, base, channel, prompt, part="support")
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_copy = pool.submit(_anthropic_call, sys_copy, user_copy)
        fut_support = pool.submit(_anthropic_call, sys_support, user_support)
        raw_copy = fut_copy.result()
        raw_support = fut_support.result()
    if raw_copy is None or raw_support is None:
        return None
    merged = dict(raw_copy)
    merged.update(raw_support)
    return _clean_ai_content(merged, base)


def _apply_ai_content(payload, ai, model_name=AI_MODEL_OPENAI):
    """Overlay AI-written copy onto the rule-engine skeleton so the schema stays identical."""
    pack = payload["pack"]
    old_hooks = [pack["hook1"]["text"], pack["hook2"]["text"]] + [h["text"] for h in pack["hooks"]]
    new_hooks = ai["hooks"]

    pack["hook1"]["text"] = new_hooks[0]
    pack["hook1"]["note"] = ai["note1"]
    pack["hook1"]["broll"] = ai["broll"]
    pack["hook2"]["text"] = new_hooks[1]
    pack["hook2"]["visual"] = ai["visual2"]
    for i, h in enumerate(pack["hooks"]):
        h["text"] = new_hooks[i + 2]
    pack["script"] = ai["script"]
    pack["painPoints"] = ai["painPoints"]
    if pack.get("channelKit"):
        pack["channelKit"][0]["text"] = new_hooks[0]

    payload["script"] = ai["script"]
    payload["matrix"] = ai["painPoints"]
    for i, u in enumerate(payload.get("hooks", [])):
        old = old_hooks[i] if i < len(old_hooks) else ""
        u["hook"] = new_hooks[i]
        for kit in u.get("kits", []):
            if isinstance(kit.get("text"), str) and old and old in kit["text"]:
                kit["text"] = kit["text"].replace(old, new_hooks[i])
        if i == 0:
            u["cue"] = ai["note1"]
            u["broll"] = ai["broll"]
            for kit in u.get("kits", []):
                if kit.get("platform") == CHANNEL_NAMES.get(payload.get("channel"), "") and kit.get("format") in CHANNEL_KIT_FORMATS.get(payload.get("channel"), []):
                    kit["text"] = new_hooks[0]
        elif i == 1:
            u["cue"] = ai["visual2"]

    payload["ai_model"] = model_name or AI_MODEL_OPENAI
    return payload


# Small in-memory caches so language / channel switches do not re-fetch or re-bill.
_EXTRACT_CACHE = {}
_AI_CACHE = {}
_CACHE_MAX = 32


def _cache_put(cache, key, value):
    cache[key] = value
    while len(cache) > _CACHE_MAX:
        cache.pop(next(iter(cache)))


# ---------------------------------------------------------------------------
# POST /api/analyze-url
# --------------------------------------------------------------------------

@app.post("/api/analyze-url")
def analyze_url():
    data = request.get_json(silent=True) or {}
    raw_url = data.get("url") or ""
    lang = (data.get("lang") or "en").strip().lower()
    if lang not in L10N:
        lang = "en"
    channel = (data.get("channel") or "all").strip().lower()
    if channel not in ALLOWED_CHANNELS:
        channel = "all"
    prompt = clean_prompt(data.get("prompt"))

    url = normalize_url(str(raw_url))
    if not url:
        return jsonify(ok=False, error="URL is required."), 400
    status = host_status(url)
    if status in ("invalid", "unsafe"):
        return jsonify(ok=False, error="Please enter a public product page URL (https://...)."), 400

    cached = _EXTRACT_CACHE.get(url)
    was_cached = cached is not None
    if cached is not None:
        extracted, source = cached
    else:
        extracted = None
        source = "url_fallback"

        if status == "ok":
            html, http_status = fetch_html(url)
            if html:
                try:
                    extracted = extract_live(html, url)
                except Exception:
                    extracted = None
                if extracted and meaningful_live(extracted):
                    source = "live_page"

        if source != "live_page":
            extracted = fallback_extract(url)
        _cache_put(_EXTRACT_CACHE, url, (extracted, source))

    payload = build_response(lang, url, extracted, source, channel, prompt)

    if ANTHROPIC_API_KEY or OPENAI_API_KEY:
        ai_key = (url, lang, channel, prompt)
        cached_ai = _AI_CACHE.get(ai_key)
        if cached_ai is not None:
            ai_content, ai_model_name = cached_ai
        else:
            # A real (billed) AI call is about to happen: count it against this IP's
            # 24-hour free quota first. Over the limit → 429 and no Claude/OpenAI call.
            allowed, used, retry_after = rate_limit_reserve(client_ip())
            if not allowed:
                limited = jsonify(
                    ok=False,
                    error="rate_limit",
                    message=_rate_limit_message(lang, DAILY_IP_LIMIT, retry_after),
                    limit=DAILY_IP_LIMIT,
                    used=used,
                    retry_after=retry_after,
                )
                limited.status_code = 429
                limited.headers["Retry-After"] = str(retry_after)
                return limited
            ai_content, ai_model_name = None, None
            # Claude first when configured; OpenAI is the optional fallback.
            if ANTHROPIC_API_KEY:
                ai_content = anthropic_generate_copy(lang, url, extracted, payload, channel, prompt)
                if ai_content is not None:
                    ai_model_name = ANTHROPIC_MODEL
            if ai_content is None and OPENAI_API_KEY:
                ai_content = openai_generate_copy(lang, url, extracted, payload, channel, prompt)
                if ai_content is not None:
                    ai_model_name = AI_MODEL_OPENAI
            if ai_content is not None:
                _cache_put(_AI_CACHE, ai_key, (ai_content, ai_model_name))
        if ai_content is not None:
            _apply_ai_content(payload, ai_content, ai_model_name)

    # Session stats + permanent Google Sheet log (fire-and-forget; never blocks the reply).
    mode = "cache" if was_cached else ("live" if source == "live_page" else "fallback")
    ai_model_used = payload.get("ai_model") or AI_MODEL_FALLBACK
    _stats_inc("analyze_total")
    _stats_inc("analyze_" + mode)
    _stats_inc("analyze_ai" if ai_model_used != AI_MODEL_FALLBACK else "analyze_ai_fallback")
    _permanent_log({
        "type": "analyze_url",
        "ts": _now_iso(),
        "url": url,
        "channel": channel,
        "lang": lang,
        "mode": mode,
        "url_source": source,
        "ai_model": ai_model_used,
        "cached": bool(was_cached),
    })

    resp = jsonify(payload)
    # keep the answer comfortably inside the 192 KB transport limit
    if len(resp.get_data()) > 190000:
        payload.pop("hooks", None)
        payload.pop("script", None)
        payload.pop("matrix", None)
        resp = jsonify(payload)
    return resp


# ---------------------------------------------------------------------------
# POST /api/contact — 1:1 inquiry (demo, in-memory only)
# ---------------------------------------------------------------------------

_CONTACT_TICKETS = []
_CONTACT_MAX_STORED = 200


def make_contact_ticket(email, message):
    stamp = time.strftime("%Y%m%d", time.gmtime())
    seed = (str(email) + "|" + str(message) + "|" + str(time.time_ns())).encode("utf-8")
    code = hashlib.sha1(seed).hexdigest().upper()[:4]
    return "HF-%s-%s" % (stamp, code)


@app.post("/api/contact")
def contact():
    data = request.get_json(silent=True) or {}
    name = re.sub(r"\s+", " ", str(data.get("name") or "")).strip()[:80]
    email = str(data.get("email") or "").strip()[:120]
    topic = str(data.get("topic") or "general").strip().lower()
    if topic not in CONTACT_TOPICS:
        topic = "other"
    message = re.sub(r"\s+", " ", str(data.get("message") or "")).strip()[:CONTACT_MAX_MESSAGE]

    fields = {}
    if len(name) < 2:
        fields["name"] = "Name is required."
    if not EMAIL_RE.match(email):
        fields["email"] = "Enter a valid email address."
    if len(message) < 10:
        fields["message"] = "Message must be at least 10 characters."
    if fields:
        return jsonify(ok=False, error="Please check the highlighted fields.", fields=fields), 400

    ticket = make_contact_ticket(email, message)
    _CONTACT_TICKETS.append({
        "ticket": ticket,
        "name": name,
        "email": email,
        "topic": topic,
        "message": message,
    })
    while len(_CONTACT_TICKETS) > _CONTACT_MAX_STORED:
        _CONTACT_TICKETS.pop(0)

    return jsonify(
        ok=True,
        ticket=ticket,
        topic=topic,
        reply_to=email,
        support_email=CONTACT_SUPPORT_EMAIL,
        message="Your message was received. Our team replies to " + email + " within 1 business day. For urgent help email " + CONTACT_SUPPORT_EMAIL + " and mention ticket " + ticket + ".",
    )


# ---------------------------------------------------------------------------
# /api/waitlist — 2-week free beta demand test (clicks + emails in waitlist.json)
# ---------------------------------------------------------------------------

_WAITLIST_LOCK = threading.Lock()
_WAITLIST_PLANS = ("free", "growth", "scale", "undecided")
_WAITLIST_MAX_SIGNUPS = 5000


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _waitlist_load():
    """Read waitlist.json safely; a missing or corrupt file yields an empty store."""
    raw = {}
    try:
        with open(WAITLIST_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            raw = loaded
    except (OSError, ValueError):
        raw = {}
    clicks = raw.get("clicks") if isinstance(raw.get("clicks"), dict) else {}
    clean_clicks = {}
    for key in ("free", "growth", "scale", "undecided", "total"):
        try:
            clean_clicks[key] = max(0, int(clicks.get(key, 0)))
        except (TypeError, ValueError):
            clean_clicks[key] = 0
    signups = raw.get("signups") if isinstance(raw.get("signups"), list) else []
    clean_signups = [row for row in signups if isinstance(row, dict) and row.get("email")]
    return {
        "created_at": raw.get("created_at") or _now_iso(),
        "updated_at": raw.get("updated_at") or _now_iso(),
        "clicks": clean_clicks,
        "signups": clean_signups,
    }


def _waitlist_save(store):
    """Atomic write so concurrent requests never leave a half-written JSON file."""
    directory = os.path.dirname(WAITLIST_FILE) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (WAITLIST_FILE, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp, WAITLIST_FILE)


@app.route("/api/waitlist", methods=["GET", "POST"])
def waitlist():
    if request.method == "GET":
        with _WAITLIST_LOCK:
            store = _waitlist_load()
        return jsonify(
            ok=True,
            beta_mode=BETA_MODE,
            signup_count=len(store["signups"]),
            clicks=store["clicks"],
        )

    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip()[:120]
    plan = str(data.get("plan") or "").strip().lower()
    if plan not in _WAITLIST_PLANS:
        plan = "undecided"
    lang = str(data.get("lang") or "en").strip().lower()
    if lang not in ALLOWED_LANGS:
        lang = "en"
    cycle = str(data.get("cycle") or "monthly").strip().lower()
    if cycle not in ("monthly", "annual"):
        cycle = "monthly"
    event = str(data.get("event") or "").strip().lower()
    if event not in ("click", "signup"):
        event = "signup" if email else "click"

    if event == "click":
        with _WAITLIST_LOCK:
            store = _waitlist_load()
            store["clicks"][plan] = store["clicks"].get(plan, 0) + 1
            store["clicks"]["total"] += 1
            store["updated_at"] = _now_iso()
            recorded = True
            try:
                _waitlist_save(store)
            except OSError:
                recorded = False
        _stats_inc("waitlist_clicks")
        _permanent_log({
            "type": "waitlist_click",
            "ts": _now_iso(),
            "plan": plan,
            "cycle": cycle,
            "lang": lang,
        })
        return jsonify(ok=True, event="click", plan=plan, recorded=recorded, total_clicks=store["clicks"]["total"])

    # signup: beta early-access email + selected plan + timestamp
    if not EMAIL_RE.match(email):
        return jsonify(
            ok=False,
            error="Enter a valid email address.",
            fields={"email": "Enter a valid email address."},
        ), 400

    email_norm = email.lower()
    now = _now_iso()
    with _WAITLIST_LOCK:
        store = _waitlist_load()
        existing = None
        for row in store["signups"]:
            if str(row.get("email", "")).lower() == email_norm:
                existing = row
                break
        if existing is not None:
            existing["plan"] = plan
            existing["cycle"] = cycle
            existing["lang"] = lang
            existing["updated_at"] = now
            status = "updated"
            position = store["signups"].index(existing) + 1
        else:
            if len(store["signups"]) >= _WAITLIST_MAX_SIGNUPS:
                return jsonify(ok=False, error="The beta waitlist is full. Email support@gethookflow.com."), 429
            store["signups"].append({
                "email": email_norm,
                "plan": plan,
                "cycle": cycle,
                "lang": lang,
                "created_at": now,
                "updated_at": now,
            })
            status = "added"
            position = len(store["signups"])
        store["updated_at"] = now
        try:
            _waitlist_save(store)
        except OSError:
            return jsonify(ok=False, error="Could not save your email. Please try again."), 503

    _stats_inc("waitlist_signups")
    _permanent_log({
        "type": "waitlist_signup",
        "ts": now,
        "email": email_norm,
        "plan": plan,
        "cycle": cycle,
        "lang": lang,
        "status": status,
        "position": position,
    })

    return jsonify(
        ok=True,
        event="signup",
        status=status,
        plan=plan,
        cycle=cycle,
        position=position,
        signup_count=len(store["signups"]),
        message="You're on the HookFlow Beta early-access list. We'll email you when the beta opens.",
    )


# ---------------------------------------------------------------------------
# GET /api/stats — current-session counters (resets when the server restarts)
# ---------------------------------------------------------------------------

@app.get("/api/stats")
def stats():
    with _WAITLIST_LOCK:
        store = _waitlist_load()
    snap = _stats_snapshot()
    return jsonify(
        ok=True,
        session_started_at=_STARTED_AT_ISO,
        uptime_seconds=int(time.time() - _STARTED_AT),
        analyze_total=snap["analyze_total"],
        analyze_by_mode={
            "live": snap["analyze_live"],
            "cache": snap["analyze_cache"],
            "fallback": snap["analyze_fallback"],
        },
        analyze_ai=snap["analyze_ai"],
        analyze_ai_fallback=snap["analyze_ai_fallback"],
        waitlist_signups=len(store["signups"]),
        waitlist_clicks=store["clicks"]["total"],
        waitlist_clicks_by_plan=store["clicks"],
        session_waitlist_signups=snap["waitlist_signups"],
        session_waitlist_clicks=snap["waitlist_clicks"],
        permanent_log_configured=bool(PERMANENT_LOG_WEBHOOK),
        permanent_log_sent=snap["permanent_log_sent"],
        permanent_log_failed=snap["permanent_log_failed"],
        note="Counters cover this server session only (reset on restart). Waitlist counts come from waitlist.json; the permanent copy lives in Google Sheets.",
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "0.0.0.0")
    app.run(host=host, port=port)
