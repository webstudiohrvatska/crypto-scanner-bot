import os
import re
import json
import time
import html
import threading
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from flask import Flask

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Zagreb")
except Exception:
    TZ = timezone.utc

# ══════════════════════════════════════════════════════════════════════════════
#  POSTAVKE
# ══════════════════════════════════════════════════════════════════════════════
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = int(os.environ.get("TELEGRAM_CHAT_ID", "-1003560067819"))  # jedini (privatni) kanal

# Tokeni za koje želiš upozorenje na unlock (na Renderu: Environment -> TRACK_TOKENS = ARB,OP,APT)
TRACK_TOKENS = [t.strip().upper() for t in os.environ.get("TRACK_TOKENS", "").split(",") if t.strip()]

# Ručni popis burnova koje znaš unaprijed. Primjer (makni # da radi):
# {"token": "BNB", "date": "2027-01-15", "amount": "~1.6M BNB", "pct": "1.1"},
MANUAL_BURNS = [
]

INTERVAL = 10            # glavna petlja (sekunde)
UNLOCK_CHECK_EVERY = 1800
UNLOCK_WARN_DAYS = 3     # upozori kad je unlock unutar 3 dana
UNLOCK_MIN_PCT = 0.3     # ignoriraj unlockove manje od 0.3% cirkulirajuće ponude
BURN_WARN_DAYS = 2

OLD_DAYS = 365           # stariji od ovoga = "STARI" (mogući rebrand)
OI_RISE = 3.0            # OI 24h > +3%  = raste
OI_FALL = 5.0            # OI 24h < -5%  = već pada
FUND_NEUTRAL_MAX = 0.01  # funding <= +0.01% = neutralan/negativan
FUND_EXTREME = 0.05      # funding >= +0.05% = ekstremno pozitivan

SEND_RED = True          # False = crvene (zamka) listinge uopće ne šalji

FAPI = "https://fapi.binance.com"
UNLOCK_BASE = "https://defillama-datasets.llama.fi/emissions"

# ══════════════════════════════════════════════════════════════════════════════
#  FLASK (keepalive za UptimeRobot)
# ══════════════════════════════════════════════════════════════════════════════
app = Flask(__name__)


@app.route("/")
def home():
    return "Bot is running!", 200


def run_flask():
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))


# ══════════════════════════════════════════════════════════════════════════════
#  POMOĆNE FUNKCIJE
# ══════════════════════════════════════════════════════════════════════════════
S = requests.Session()
S.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
})


def log(msg):
    print(f"[{datetime.now(TZ).strftime('%H:%M:%S')}] {msg}", flush=True)


def get_json(url, params=None, timeout=10):
    r = S.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.json()


def esc(s):
    return html.escape(str(s), quote=False)


def fmt_usd(v):
    if v is None:
        return "n/a"
    if v >= 1e9:
        return f"${v/1e9:.2f}B"
    if v >= 1e6:
        return f"${v/1e6:.1f}M"
    if v >= 1e3:
        return f"${v/1e3:.0f}K"
    return f"${v:.0f}"


# ══════════════════════════════════════════════════════════════════════════════
#  SEEN (deduplikacija po ID-u objave)
# ══════════════════════════════════════════════════════════════════════════════
lock = threading.Lock()
seen = set()
seen_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_entries.json")
seen_file_loaded = False


def load_seen():
    global seen, seen_file_loaded
    try:
        with open(seen_file, "r") as f:
            seen = set(json.load(f))
        seen_file_loaded = True
        log(f"Učitano {len(seen)} viđenih zapisa")
    except Exception:
        seen = set()
        log("Nema seen_entries.json — krećem od nule (prvi krug je tihi)")


def save_seen():
    try:
        with lock:
            data = list(seen)[-5000:]
        with open(seen_file, "w") as f:
            json.dump(data, f)
    except Exception as e:
        log(f"save_seen error: {e}")


# ══════════════════════════════════════════════════════════════════════════════
#  KLASIFIKACIJA NASLOVA
# ══════════════════════════════════════════════════════════════════════════════
BAD_RE = re.compile(
    r"\b(futures|margin|launchpool|megadrop|hodler|earn|staking|perpetuals?|"
    r"airdrops?|copy trading|leveraged)\b", re.I)

MONITOR_KW = ["monitoring tag", "monitoring-tag", "투자 유의", "투자유의",
              "유의 종목", "거래 유의"]
MONITOR_OFF_KW = ["remove", "removal", "해제"]
DELIST_KW = ["delist", "거래지원 종료", "상장폐지", "상장 폐지"]
LIST_KW = ["will list", "will be listed", "to list", "new listing", "lists ",
           "신규 거래지원", "마켓 추가", "listing of"]
BURN_PAST = ["completed", "completes", "has burned", "burned", "successfully"]


def classify(title):
    t = title.lower()
    if any(k in t for k in MONITOR_KW):
        if any(k in t for k in MONITOR_OFF_KW):
            return "monitor_off"
        return "monitor"
    if any(k in t for k in DELIST_KW):
        return "delist"
    if any(k in t for k in LIST_KW):
        return "list"
    if "burn" in t and not any(k in t for k in BURN_PAST):
        return "burn"
    return None


QUOTES = {"KRW", "USDT", "USDC", "USD", "BTC", "ETH", "EUR", "FDUSD", "UTC", "TRY", "BRL", "BNB"}
TOKEN_RE = re.compile(r"\(([A-Z0-9]{2,12})\)")
DELIST_LIST_RE = re.compile(r"(?:delist|remove)\s+(.+?)(?:\s+on\s+|\s+at\s+|\s+-\s+|$)", re.I)
PAIR_RE = re.compile(r"\b([A-Z0-9]{2,12})\s?/\s?(USDT|USDC|FDUSD|USD|BTC|ETH|EUR|KRW|TRY|BRL|BNB)\b")
UPBIT_MK_RE = re.compile(r"\(([A-Z]{3,5}(?:\s*,\s*[A-Z]{3,5})*)\s*마켓\)")
ADD_RE = re.compile(r"(?:add|adds|remove|removes)\s+(.+?)\s+(?:to|from)\b", re.I)
BURN_AMT_RE = re.compile(
    r"burn(?:ing)?\s+(?:approximately\s+|about\s+|~)?([\d][\d.,]*\s?(?:million|billion|[MBK])?)\s+\$?([A-Z0-9]{2,12})\b",
    re.I)


def tokens_from_title(title):
    toks = [t for t in TOKEN_RE.findall(title) if t not in QUOTES or t == "BNB"]
    if not toks:
        m = DELIST_LIST_RE.search(title)
        if m:
            for part in re.split(r",|\band\b|&", m.group(1)):
                p = part.strip()
                if re.fullmatch(r"[A-Z0-9]{2,12}", p) and p not in QUOTES:
                    toks.append(p)
    if not toks:
        m = ADD_RE.search(title)
        if m:
            for part in re.split(r",|\band\b|&", m.group(1)):
                p = part.strip()
                if re.fullmatch(r"[A-Z0-9]{2,12}", p) and p not in QUOTES:
                    toks.append(p)
    if not toks:
        m = BURN_AMT_RE.search(title)
        if m:
            toks.append(m.group(2).upper())
    out = []
    for t in toks:
        if t not in out:
            out.append(t)
    return out


def burn_amount(title):
    m = BURN_AMT_RE.search(title)
    if m:
        return f"{m.group(1).strip()} {m.group(2).upper()}"
    return None


def pairs_from_title(title, tokens):
    m = UPBIT_MK_RE.search(title)
    if m and tokens:
        return [f"{tokens[0]}/{q.strip()}" for q in m.group(1).split(",")]
    out = []
    for b, q in PAIR_RE.findall(title):
        p = f"{b}/{q}"
        if p not in out:
            out.append(p)
    return out


def pairs_from_text(text, tokens):
    out = []
    for b, q in PAIR_RE.findall(text):
        if tokens and b not in tokens:
            continue
        p = f"{b}/{q}"
        if p not in out:
            out.append(p)
    return out[:8]


def fetch_pairs(item, tokens):
    """Pokušaj izvući parove iz same objave (best effort)."""
    try:
        if item["exchange"] == "Binance":
            d = get_json(
                "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query",
                {"articleCode": item["id"]})
            text = json.dumps((d.get("data") or {}).get("body", ""))
        else:
            text = S.get(item["url"], timeout=10).text
        return pairs_from_text(text, tokens)
    except Exception as e:
        log(f"[{item['exchange']}] fetch_pairs error: {e}")
        return []


# ══════════════════════════════════════════════════════════════════════════════
#  IZVORI (samo tier-1: Upbit, Bithumb, Binance, Coinbase, OKX, Bybit)
#  Svaki vraća listu: {exchange, id, title, url, hint[, pairs, tokens]}
# ══════════════════════════════════════════════════════════════════════════════
def fetch_binance():
    out = []
    for cat, hint in ((48, "list"), (161, "delist"), (49, None)):
        d = get_json(
            "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query",
            {"type": 1, "catalogId": cat, "pageNo": 1, "pageSize": 15})
        for c in (d.get("data") or {}).get("catalogs", []):
            for a in c.get("articles", []):
                out.append({
                    "exchange": "Binance", "id": a["code"], "title": a["title"],
                    "url": f"https://www.binance.com/en/support/announcement/{a['code']}",
                    "hint": hint})
    return out


def fetch_bybit():
    out = []
    for typ, hint in (("new_crypto", "list"), ("delisting", "delist")):
        d = get_json("https://api.bybit.com/v5/announcements/index",
                     {"locale": "en-US", "type": typ, "limit": 20})
        for a in (d.get("result") or {}).get("list", []):
            out.append({"exchange": "Bybit", "id": a["url"], "title": a["title"],
                        "url": a["url"], "hint": hint})
    return out


def fetch_okx():
    out = []
    for typ, hint in (("announcements-new-listings", "list"),
                      ("announcements-delistings", "delist")):
        d = get_json("https://www.okx.com/api/v5/support/announcements",
                     {"annType": typ, "page": 1})
        for blk in d.get("data", []):
            for a in blk.get("details", []):
                out.append({"exchange": "OKX", "id": a["url"], "title": a["title"],
                            "url": a["url"], "hint": hint})
    return out


def fetch_upbit():
    d = get_json("https://api-manager.upbit.com/api/v1/announcements",
                 {"os": "web", "page": 1, "per_page": 20, "category": "trade"})
    out = []
    for n in (d.get("data") or {}).get("notices", []):
        out.append({"exchange": "Upbit", "id": str(n["id"]), "title": n["title"],
                    "url": f"https://upbit.com/service_center/notice?id={n['id']}",
                    "hint": None})
    return out


def fetch_bithumb():
    base = "https://feed.bithumb.com/notice"
    r = S.get(base, timeout=10)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        text = a.get_text(" ", strip=True)
        href = a["href"]
        if len(text) < 6 or href.startswith("#"):
            continue
        out.append({"exchange": "Bithumb", "id": href, "title": text,
                    "url": urljoin(base, href), "hint": None})
    return out


cb_state = None  # {product_id: status}


def fetch_coinbase():
    """Coinbase nema API za objave — pratimo pojavu/nestanak trading parova."""
    global cb_state
    prods = get_json("https://api.exchange.coinbase.com/products", timeout=15)
    cur = {p["id"]: (p.get("status") or "") for p in prods}
    meta = {p["id"]: p for p in prods}
    if cb_state is None:
        cb_state = cur
        return []
    out = []
    new_by_base, del_by_base = {}, {}
    for pid, status in cur.items():
        p = meta[pid]
        base, quote = p.get("base_currency", ""), p.get("quote_currency", "")
        if pid not in cb_state:
            new_by_base.setdefault(base, []).append(f"{base}/{quote}")
        elif status in ("delisted", "cancel_only") and cb_state.get(pid) not in ("delisted", "cancel_only"):
            del_by_base.setdefault(base, []).append(f"{base}/{quote}")
    cb_state = cur
    for base, pairs in new_by_base.items():
        out.append({"exchange": "Coinbase", "id": f"new:{base}:{int(time.time())}",
                    "title": f"Coinbase lists {base} ({', '.join(pairs)})",
                    "url": f"https://exchange.coinbase.com/trade/{pairs[0].replace('/', '-')}",
                    "hint": "list", "pairs": pairs, "tokens": [base]})
    for base, pairs in del_by_base.items():
        out.append({"exchange": "Coinbase", "id": f"del:{base}:{int(time.time())}",
                    "title": f"Coinbase delists {base} ({', '.join(pairs)})",
                    "url": f"https://exchange.coinbase.com/trade/{pairs[0].replace('/', '-')}",
                    "hint": "delist", "pairs": pairs, "tokens": [base]})
    return out


# (ime, funkcija, interval u sekundama)
SOURCES = [
    ("Binance", fetch_binance, 10),
    ("Bybit", fetch_bybit, 10),
    ("OKX", fetch_okx, 10),
    ("Upbit", fetch_upbit, 10),
    ("Bithumb", fetch_bithumb, 30),
    ("Coinbase", fetch_coinbase, 30),
]


# ══════════════════════════════════════════════════════════════════════════════
#  COINGECKO (MC, cirkulirajuća ponuda, starost) — s kratkim cacheom
# ══════════════════════════════════════════════════════════════════════════════
_cg_cache = {}


def coingecko_info(token):
    c = _cg_cache.get(token)
    if c and time.time() - c["t"] < 600:
        return c["v"]
    info = {"mc": None, "genesis": None, "id": None, "circ": None}
    try:
        arr = get_json("https://api.coingecko.com/api/v3/coins/markets",
                       {"vs_currency": "usd", "symbols": token.lower(),
                        "order": "market_cap_desc", "per_page": 3})
        if arr:
            c0 = arr[0]
            info["mc"] = c0.get("market_cap") or c0.get("fully_diluted_valuation") or None
            info["id"] = c0.get("id")
            info["circ"] = c0.get("circulating_supply") or None
            if info["id"]:
                d = get_json(f"https://api.coingecko.com/api/v3/coins/{info['id']}",
                             {"localization": "false", "tickers": "false",
                              "market_data": "false", "community_data": "false",
                              "developer_data": "false", "sparkline": "false"})
                info["genesis"] = d.get("genesis_date")
    except Exception as e:
        log(f"CoinGecko error ({token}): {e}")
    _cg_cache[token] = {"t": time.time(), "v": info}
    return info


# ══════════════════════════════════════════════════════════════════════════════
#  SANITY CHECK (Binance futures + CoinGecko) — iste metrike kao CoinGlass
# ══════════════════════════════════════════════════════════════════════════════
_fx = {"t": 0, "map": {}}


def perp_symbol(token):
    now = time.time()
    if now - _fx["t"] > 3600 or not _fx["map"]:
        info = get_json(FAPI + "/fapi/v1/exchangeInfo", timeout=15)
        _fx["map"] = {
            s["symbol"]: s.get("onboardDate") for s in info["symbols"]
            if s.get("contractType") == "PERPETUAL"
            and s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING"}
        _fx["t"] = now
    for cand in (f"{token}USDT", f"1000{token}USDT", f"1000000{token}USDT"):
        if cand in _fx["map"]:
            return cand, _fx["map"][cand]
    return None, None


def sanity(token):
    s = {"token": token, "perp": False, "api_error": False}
    try:
        sym, onboard = perp_symbol(token)
    except Exception as e:
        log(f"Binance futures error: {e}")
        s["api_error"] = True
        return s
    if not sym:
        return s
    s["perp"] = True
    s["symbol"] = sym

    def safe(fn):
        try:
            return fn()
        except Exception as e:
            log(f"sanity {sym}: {e}")
            return None

    prem = safe(lambda: get_json(FAPI + "/fapi/v1/premiumIndex", {"symbol": sym}))
    mark = float(prem["markPrice"]) if prem else None
    s["funding"] = float(prem["lastFundingRate"]) * 100 if prem else None

    oi_now = safe(lambda: float(get_json(FAPI + "/fapi/v1/openInterest", {"symbol": sym})["openInterest"]))
    s["oi_usd"] = oi_now * mark if (oi_now is not None and mark) else None

    hist = safe(lambda: get_json(FAPI + "/futures/data/openInterestHist",
                                 {"symbol": sym, "period": "1h", "limit": 24}))
    s["oi_chg"] = None
    if hist and len(hist) >= 2:
        a, b = float(hist[0]["sumOpenInterestValue"]), float(hist[-1]["sumOpenInterestValue"])
        if a > 0:
            s["oi_chg"] = (b / a - 1) * 100

    r = safe(lambda: get_json(FAPI + "/futures/data/globalLongShortAccountRatio",
                              {"symbol": sym, "period": "1h", "limit": 1}))
    s["ls_a"] = float(r[-1]["longShortRatio"]) if r else None
    r = safe(lambda: get_json(FAPI + "/futures/data/topLongShortPositionRatio",
                              {"symbol": sym, "period": "1h", "limit": 1}))
    s["ls_p"] = float(r[-1]["longShortRatio"]) if r else None

    cg = coingecko_info(token)
    s["mc"] = cg["mc"]
    s["oi_mc"] = (s["oi_usd"] / s["mc"]) if (s["oi_usd"] and s["mc"]) else None

    s["age_days"] = None
    if cg["genesis"]:
        try:
            g = datetime.strptime(cg["genesis"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            s["age_days"] = (datetime.now(timezone.utc) - g).days
        except Exception:
            pass
    if s["age_days"] is None and onboard:
        s["age_days"] = int((time.time() * 1000 - onboard) / 86400000)
    return s


def verdict(s):
    """Vraća (G/Y/R, [razlozi]) po pravilima iz tvog screenshota."""
    if s.get("api_error"):
        return "Y", ["Binance futures API nedostupan, provjeri ručno"]
    if not s.get("perp"):
        return "Y", ["nema perpsa, provjeri ručno"]

    red = []
    if s.get("age_days") is not None and s["age_days"] > OLD_DAYS:
        red.append("star token (rebrand/bagholder?)")
    if s.get("oi_chg") is not None and s["oi_chg"] < -OI_FALL:
        red.append(f"OI već pada ({s['oi_chg']:+.0f}%)")
    if s.get("funding") is not None and s["funding"] >= FUND_EXTREME:
        red.append(f"funding ekstremno pozitivan ({s['funding']:+.3f}%)")
    if red:
        return "R", red

    if s.get("oi_chg") is None or s.get("funding") is None:
        return "Y", ["nedostaju OI/funding podaci, provjeri ručno"]
    if s["oi_chg"] > OI_RISE and s["funding"] <= FUND_NEUTRAL_MAX:
        return "G", []
    why = []
    if s["oi_chg"] <= OI_RISE:
        why.append(f"OI ne raste ({s['oi_chg']:+.0f}%)")
    if s["funding"] > FUND_NEUTRAL_MAX:
        why.append(f"funding blago pozitivan ({s['funding']:+.3f}%)")
    return "Y", why


VERDICT_ICON = {"G": "🟩 ZELENO", "Y": "🟨 ŽUTO", "R": "🟥 CRVENO"}


def sanity_block(s):
    v, why = verdict(s)
    if v == "G":
        summary = f"OI {s['oi_chg']:+.0f}%, funding {s['funding']:+.3f}%"
    else:
        summary = "; ".join(why)
    lines = [f"{VERDICT_ICON[v]} · {esc(summary)}"]
    if s.get("perp"):
        if s.get("age_days") is not None:
            tip = "novi" if s["age_days"] <= OLD_DAYS else "STARI"
            lines.append(f"Starost tokena: {s['age_days']} d ({tip})")
        else:
            lines.append("Starost tokena: n/a")
        oimc = f"{s['oi_mc']:.2f}" if s.get("oi_mc") is not None else "n/a"
        la = f"{s['ls_a']:.2f}" if s.get("ls_a") is not None else "n/a"
        lp = f"{s['ls_p']:.2f}" if s.get("ls_p") is not None else "n/a"
        lines.append(f"MC {fmt_usd(s.get('mc'))} · OI/MC {oimc} · L/S(A) {la} · L/S(P) {lp}")
    return "\n".join(lines), v


# ══════════════════════════════════════════════════════════════════════════════
#  UNLOCK (DefiLlama emissions podaci, bez ključa) — samo SLJEDEĆI unlock
# ══════════════════════════════════════════════════════════════════════════════
_unlock_cache = {}


def parse_unlock(doc, circ):
    """Vraća {'ts','pct'} za sljedeći veći unlock, {'none':True} ako ga nema, None ako ne znamo."""
    now = time.time()
    horizon = now + 60 * 86400

    # 1) eksplicitni događaji
    best = None
    for e in ((doc.get("metadata") or {}).get("events") or []):
        ts = e.get("timestamp")
        if not ts or ts <= now:
            continue
        n = e.get("noOfTokens")
        amt = sum(x for x in n if isinstance(x, (int, float))) if isinstance(n, list) else n
        if amt and (best is None or ts < best[0]):
            best = (ts, float(amt))
    if best:
        return {"ts": best[0], "pct": best[1] / circ * 100}

    # 2) serija (documentedData): tražimo prvi veći skok u idućih 60 dana
    series = (doc.get("documentedData") or {}).get("data") or []
    tot = {}
    for s in series:
        for p in s.get("data", []):
            try:
                tot[p["timestamp"]] = tot.get(p["timestamp"], 0.0) + float(p.get("unlocked", 0))
            except Exception:
                continue
    if not tot:
        return None
    ts_sorted = sorted(tot)
    vals = [tot[t] for t in ts_sorted]
    cumulative = all(b >= a for a, b in zip(vals, vals[1:]))
    for i, t in enumerate(ts_sorted):
        if t <= now or t > horizon:
            continue
        inc = (vals[i] - vals[i - 1]) if (cumulative and i > 0) else (0 if cumulative else vals[i])
        pct = inc / circ * 100
        if pct >= UNLOCK_MIN_PCT:
            return {"ts": t, "pct": pct}
    return {"none": True}


def next_unlock(token):
    c = _unlock_cache.get(token)
    if c and time.time() - c["t"] < UNLOCK_CHECK_EVERY:
        return c["v"]
    v = None
    try:
        cg = coingecko_info(token)
        slug, circ = cg.get("id"), cg.get("circ")
        if slug and circ:
            r = S.get(f"{UNLOCK_BASE}/{slug}", timeout=10)
            if r.status_code == 200:
                v = parse_unlock(r.json(), circ)
            else:
                log(f"Unlock feed {slug}: HTTP {r.status_code}")
    except Exception as e:
        log(f"Unlock error ({token}): {e}")
    _unlock_cache[token] = {"t": time.time(), "v": v}
    return v


def when_str(ts):
    delta = ts - time.time()
    d = datetime.fromtimestamp(ts, TZ).strftime("%d.%m.")
    if delta <= 0:
        rel = "danas"
    elif delta < 86400:
        rel = f"za {max(1, int(delta // 3600))} h"
    else:
        rel = f"za {round(delta / 86400)} d"
    return f"{rel} ({d})"


def unlock_line(u):
    if u is None:
        return "🔓 Unlock: nema podataka"
    if u.get("none"):
        return "🔓 Sljedeći unlock: ništa veće u 60 d"
    return f"🔓 Sljedeći unlock: {u['pct']:.1f}% · {when_str(u['ts'])}"


# ══════════════════════════════════════════════════════════════════════════════
#  TELEGRAM
# ══════════════════════════════════════════════════════════════════════════════
def send_message(text):
    try:
        r = S.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                   data={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                         "disable_web_page_preview": "true"}, timeout=15)
        res = r.json()
        if res.get("ok"):
            log("✅ Poslano")
        else:
            log(f"❌ Telegram odbio: {res.get('description')}")
    except Exception as e:
        log(f"❌ Telegram error: {e}")


HEAD = {
    "list": "🟢 <b>LISTING</b>",
    "delist": "🔴 <b>DELISTING</b>",
    "monitor": "🟡 <b>MONITORING TAG</b>",
    "monitor_off": "🟡 <b>MONITORING TAG UKLONJEN</b>",
    "burn": "🔥 <b>BURN</b>",
}


def link(url):
    return f'<a href="{html.escape(url, quote=True)}">objava</a>'


def build_alert(ev, item, tokens, pairs):
    what = ", ".join(pairs) if pairs else (", ".join(tokens) if tokens else "—")
    msg = [HEAD[ev], f"<b>{esc(item['exchange'])} · {esc(what)}</b> · {link(item['url'])}"]
    v = None
    if ev == "list" and tokens:
        for tk in tokens[:3]:
            blk, vv = sanity_block(sanity(tk))
            if len(tokens) > 1:
                msg.append(f"<b>{esc(tk)}</b>")
            msg.append(blk)
            v = vv if v in (None, "R") else v
        msg.append(unlock_line(next_unlock(tokens[0])))
    elif ev == "burn":
        amt = burn_amount(item["title"])
        msg.append(f"Spaljuje se: {esc(amt)}" if amt else "Spaljuje se: iznos u objavi")
    return "\n".join(msg), v


def process_items(items, silent):
    for it in items:
        title = it["title"].strip()
        if BAD_RE.search(title):
            continue
        ev = classify(title) or it.get("hint")
        if not ev:
            continue
        tokens = it.get("tokens") or tokens_from_title(title)
        key = f"{it['exchange']}:{it['id']}"
        # burn se ponavlja za isti token, pa se dedupa samo po ID-u objave
        tkey = (f"{it['exchange']}|{ev}|{','.join(sorted(tokens))}"
                if tokens and ev in ("list", "delist") else None)
        with lock:
            if key in seen or (tkey and tkey in seen):
                continue
            seen.add(key)
            if tkey:
                seen.add(tkey)
        if silent:
            continue

        pairs = it.get("pairs") or pairs_from_title(title, tokens)
        if not pairs and ev == "list" and tokens:
            pairs = fetch_pairs(it, tokens)
        try:
            text, v = build_alert(ev, it, tokens, pairs)
        except Exception as e:
            log(f"build_alert error: {e}")
            continue
        if ev == "list" and v == "R" and not SEND_RED:
            log(f"Preskačem crveni listing: {title}")
            continue
        log(f"🚨 {ev.upper()} {it['exchange']}: {title}")
        send_message(text)


# ══════════════════════════════════════════════════════════════════════════════
#  PETLJE
# ══════════════════════════════════════════════════════════════════════════════
last_err = {}


def private_loop():
    last_run = {}
    first_cycle = True
    silent_first = not seen_file_loaded
    cycle = 0
    while True:
        cycle += 1
        now = time.time()
        for name, fn, every in SOURCES:
            if now - last_run.get(name, 0) < every:
                continue
            last_run[name] = now
            try:
                process_items(fn(), silent=(first_cycle and silent_first))
            except Exception as e:
                if now - last_err.get(name, 0) > 300:
                    log(f"[{name}] greška: {e}")
                    last_err[name] = now
        if first_cycle:
            log(f"Prvi krug gotov (tihi={silent_first}), seen={len(seen)}")
            first_cycle = False
        save_seen()
        if cycle % 30 == 0:
            log(f"💓 Heartbeat — krug {cycle}, seen={len(seen)}")
        time.sleep(INTERVAL)


def unlock_burn_loop():
    """Svakih 30 min: provjeri unlockove za TRACK_TOKENS i ručne burnove."""
    while True:
        now = time.time()
        for tok in TRACK_TOKENS:
            try:
                u = next_unlock(tok)
                if u and not u.get("none") and u["ts"] - now <= UNLOCK_WARN_DAYS * 86400:
                    key = f"unlock:{tok}:{datetime.fromtimestamp(u['ts'], TZ).strftime('%Y%m%d')}"
                    with lock:
                        fresh = key not in seen
                        seen.add(key)
                    if fresh:
                        send_message(
                            f"🔓 <b>UNLOCK</b> · {esc(tok)} · {when_str(u['ts'])}\n"
                            f"Otključava se: {u['pct']:.1f}% cirkulirajuće ponude")
            except Exception as e:
                log(f"unlock_loop {tok}: {e}")
        for b in MANUAL_BURNS:
            try:
                ts = datetime.strptime(b["date"], "%Y-%m-%d").replace(tzinfo=TZ).timestamp()
                if 0 < ts - now <= BURN_WARN_DAYS * 86400:
                    key = f"burn:{b['token']}:{b['date']}"
                    with lock:
                        fresh = key not in seen
                        seen.add(key)
                    if fresh:
                        pct = f" ({b['pct']}% cirkulirajuće)" if b.get("pct") else ""
                        send_message(
                            f"🔥 <b>BURN</b> · {esc(b['token'])} · {when_str(ts)}\n"
                            f"Spaljuje se: {esc(b.get('amount', 'iznos nepoznat'))}{pct}")
            except Exception as e:
                log(f"burn_loop: {e}")
        save_seen()
        time.sleep(UNLOCK_CHECK_EVERY)


def send_test():
    """Postavi env varijablu SEND_TEST=1 da dobiješ probne poruke (s pravim Binance/CoinGecko podacima)."""
    item = {"exchange": "Upbit", "id": "test", "url": "https://upbit.com/service_center/notice",
            "title": "[TEST] Primjer formata — SOL"}
    text, _ = build_alert("list", item, ["SOL"], ["SOL/KRW", "SOL/BTC", "SOL/USDT"])
    send_message(text)
    send_message("\n".join([HEAD["delist"], f"<b>Binance · ABC, DEF</b> · {link('https://binance.com')}"]))
    send_message("\n".join([HEAD["monitor"], f"<b>Binance · XYZ</b> · {link('https://binance.com')}"]))
    send_message("🔥 <b>BURN</b> · BNB · za 2 d (15.01.)\nSpaljuje se: ~1.6M BNB (1.1% cirkulirajuće)")
    send_message("🔓 <b>UNLOCK</b> · ARB · za 2 d (14.01.)\nOtključava se: 1.8% cirkulirajuće ponude")


if __name__ == "__main__":
    if not TOKEN:
        log("⚠️ TELEGRAM_BOT_TOKEN nije postavljen!")
    load_seen()
    log("🚀 Bot started")
    log(f"   Kanal: {CHAT_ID} | praćeni unlockovi: {TRACK_TOKENS or 'nema'}")
    threading.Thread(target=run_flask, daemon=True).start()
    if os.environ.get("SEND_TEST") == "1":
        send_test()
    threading.Thread(target=private_loop, daemon=True).start()
    threading.Thread(target=unlock_burn_loop, daemon=True).start()
    while True:
        time.sleep(60)
