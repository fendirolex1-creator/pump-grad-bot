"""
Pump.fun Graduation Bot (GeckoTerminal-version)
-----------------------------------------------
Bevakar pump.fun-coins via GeckoTerminals gratis-API (ingen nyckel behövs)
och skickar Telegram-larm när en memecoin:
  1) passerar MIN_PROGRESS % (standard 94 %) på bonding curve -> "snart ute"
  2) graduerar (100 %) och flyttas till PumpSwap               -> "nu handelbar i Phantom/Jupiter"

Körs i en loop i MAX_RUNTIME_SEC sekunder och sparar state i state.json.
"""

import json
import math
import os
import sys
import time
from datetime import datetime, timezone

import requests

# ---------- Inställningar ----------
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")

MIN_PROGRESS = float(os.getenv("MIN_PROGRESS", "94"))
MIN_MCAP_USD = float(os.getenv("MIN_MCAP_USD", "0"))
MAX_AGE_DAYS = float(os.getenv("MAX_AGE_DAYS", "3"))  # bara coins skapade senaste X dagar (0 = av)
MIN_TX_5M = int(os.getenv("MIN_TX_5M", "1"))          # minst X trades senaste 5 min (hoppar över döda coins)
ALERT_GRADUATION = os.getenv("ALERT_GRADUATION", "true").lower() == "true"

# Nystartade coins
ALERT_NEW = os.getenv("ALERT_NEW", "true").lower() == "true"
NEW_MAX_AGE_MIN = float(os.getenv("NEW_MAX_AGE_MIN", "30"))     # max ålder i minuter
NEW_MIN_PROGRESS = float(os.getenv("NEW_MIN_PROGRESS", "10"))   # minst X % på curven (0 = av)
NEW_MAX_PROGRESS = float(os.getenv("NEW_MAX_PROGRESS", "50"))   # max X % på curven
NEW_MIN_TX_5M = int(os.getenv("NEW_MIN_TX_5M", "15"))           # minst X trades senaste 5 min
NEW_MAX_PER_SCAN = int(os.getenv("NEW_MAX_PER_SCAN", "1"))      # max 1 ny coin per kontroll
NEW_MIN_PRICE_UP_5M = float(os.getenv("NEW_MIN_PRICE_UP_5M", "5"))   # priset upp minst X % senaste 5 min
NEW_MIN_BUY_RATIO = float(os.getenv("NEW_MIN_BUY_RATIO", "0.6"))     # minst 60 % av trades är köp

POLL_SEC = int(os.getenv("POLL_SEC", "30"))
MAX_RUNTIME_SEC = int(os.getenv("MAX_RUNTIME_SEC", "270"))   # 0 = för evigt
PAGES = int(os.getenv("PAGES", "3"))                         # 20 pooler per sida

STATE_FILE = os.getenv("STATE_FILE", "state.json")
GT = "https://api.geckoterminal.com/api/v2"
HEADERS = {"Accept": "application/json;version=20230302", "User-Agent": "pump-grad-bot"}

# pump.fun bonding curve: virtuella reserver 30 SOL / 1 073 000 000 tokens,
# 793 100 000 tokens säljs via curven.
V_SOL0, V_TOK0, CURVE_TOKENS = 30.0, 1_073_000_000.0, 793_100_000.0
K = V_SOL0 * V_TOK0


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


# ---------- State ----------
def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    for k in ("alerted", "graduated", "history"):
        s.setdefault(k, {})
    return s


def save_state(s):
    now = time.time()
    s["alerted"] = {k: v for k, v in s["alerted"].items() if v.get("time", 0) > now - 3 * 86400}
    s["graduated"] = {k: v for k, v in s["graduated"].items() if v > now - 3 * 86400}
    s["history"] = {k: v for k, v in s["history"].items() if v[0] > now - 3600}
    s["new_alerted"] = {k: v for k, v in s.get("new_alerted", {}).items() if v > now - 86400}
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


# ---------- GeckoTerminal ----------
def get_json(url, params=None):
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=20)
            if r.status_code == 200:
                return r.json()
            log(f"HTTP {r.status_code} från {url}: {r.text[:150]}")
            if r.status_code == 429:
                time.sleep(20)
                continue
        except Exception as e:
            log(f"Fel mot {url}: {e}")
        time.sleep(3 * (attempt + 1))
    return None


def parse_pools(data):
    """Gör om GeckoTerminal-svar till enkla dicts."""
    if not data:
        return []
    tokens = {}
    for inc in data.get("included", []) or []:
        if inc.get("type") == "token":
            a = inc.get("attributes", {})
            tokens[inc["id"]] = {"name": a.get("name"), "symbol": a.get("symbol")}
    items = data.get("data") or []
    if isinstance(items, dict):
        items = [items]
    out = []
    for p in items:
        a = p.get("attributes", {})
        rel = p.get("relationships", {})
        base_id = (rel.get("base_token", {}).get("data") or {}).get("id", "")
        dex_id = (rel.get("dex", {}).get("data") or {}).get("id", "")
        mint = base_id.replace("solana_", "") if base_id else None
        tok = tokens.get(base_id, {})
        tx5 = (a.get("transactions") or {}).get("m5") or {}
        out.append({
            "pool": a.get("address"),
            "mint": mint,
            "name": tok.get("name") or (a.get("name") or "").split(" / ")[0],
            "symbol": tok.get("symbol") or (a.get("name") or "").split(" / ")[0],
            "price_sol": _f(a.get("base_token_price_native_currency")),
            "mcap": _f(a.get("market_cap_usd")) or _f(a.get("fdv_usd")),
            "liq": _f(a.get("reserve_in_usd")),
            "vol24": _f((a.get("volume_usd") or {}).get("h24")),
            "tx5": int(tx5.get("buys") or 0) + int(tx5.get("sells") or 0),
            "buys5": int(tx5.get("buys") or 0),
            "sells5": int(tx5.get("sells") or 0),
            "created": a.get("pool_created_at"),
            "launchpad": a.get("launchpad_details") or {},
            "chg5": _f((a.get("price_change_percentage") or {}).get("m5")),
            "chg1h": _f((a.get("price_change_percentage") or {}).get("h1")),
            "_named": bool(tok.get("name")),
            "dex": dex_id,
        })
    return out


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def fetch_pumpfun_pools():
    pools = []
    for page in range(1, PAGES + 1):
        data = get_json(f"{GT}/networks/solana/dexes/pump-fun/pools",
                        {"page": page, "sort": "h24_volume_usd_desc", "include": "base_token"})
        pools += parse_pools(data)
        time.sleep(1.2)
    return pools


def fetch_new_pumpfun_pools():
    """Senast skapade pooler på Solana, filtrerat på pump.fun."""
    pools = []
    for page in (1, 2, 3):
        data = get_json(f"{GT}/networks/solana/new_pools",
                        {"page": page, "include": "base_token,dex"})
        got = parse_pools(data)
        pools += [p for p in got if p.get("dex") == "pump-fun"]
        time.sleep(1.2)
        if not got:
            break
    return pools


def fetch_pools_multi(addresses):
    out = []
    for i in range(0, len(addresses), 30):
        chunk = ",".join(addresses[i:i + 30])
        out += parse_pools(get_json(f"{GT}/networks/solana/pools/multi/{chunk}",
                                    {"include": "base_token"}))
        time.sleep(1.2)
    return out


# ---------- Progress ----------
def progress_of(p):
    """Graduation-% – från GeckoTerminals launchpad_details om det finns,
    annars uträknat från priset i SOL via pump.funs bonding curve."""
    lp = p.get("launchpad") or {}
    if lp.get("completed"):
        return 100.0
    gp = _f(lp.get("graduation_percentage"))
    if gp is not None:
        return max(0.0, min(100.0, gp))
    price = p.get("price_sol")
    if not price or price <= 0:
        return None
    v_tok = math.sqrt(K / price)
    real_left = v_tok - (V_TOK0 - CURVE_TOKENS)
    return max(0.0, min(100.0, 100.0 * (1 - real_left / CURVE_TOKENS)))


def is_graduated(p):
    lp = p.get("launchpad") or {}
    return bool(lp.get("completed") or lp.get("migrated_destination_pool_address")
                or (progress_of(p) or 0) >= 99.95)


# ---------- Telegram ----------
def esc(t):
    return str(t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_usd(x):
    if x is None:
        return "?"
    if x >= 1e6:
        return f"${x/1e6:.2f}M"
    if x >= 1e3:
        return f"${x/1e3:.1f}k"
    return f"${x:.0f}"


def age_days(iso):
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - t).total_seconds() / 86400
    except Exception:
        return None


def age_minutes(iso):
    d = age_days(iso or "")
    return None if d is None else d * 1440


def too_old(p):
    if not MAX_AGE_DAYS:
        return False
    d = age_days(p.get("created") or "")
    return d is None or d > MAX_AGE_DAYS


def fill_token_info(p):
    """Hämtar exakt namn/ticker från GeckoTerminal om det saknas."""
    if p.get("_named"):
        return
    data = get_json(f"{GT}/networks/solana/tokens/{p['mint']}")
    a = ((data or {}).get("data") or {}).get("attributes") or {}
    if a.get("name"):
        p["name"] = a["name"]
    if a.get("symbol"):
        p["symbol"] = a["symbol"]
    p["_named"] = True


def fmt_age(iso):
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        m = int((datetime.now(timezone.utc) - t).total_seconds() // 60)
    except Exception:
        return "?"
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if h < 48 else f"{h // 24} dagar"


def links(mint):
    return (f'<a href="https://pump.fun/coin/{mint}">pump.fun</a> · '
            f'<a href="https://dexscreener.com/solana/{mint}">DexScreener</a> · '
            f'<a href="https://www.geckoterminal.com/solana/tokens/{mint}">GeckoTerminal</a> · '
            f'<a href="https://solscan.io/token/{mint}">Solscan</a>')


def send(text):
    if not TG_TOKEN or not TG_CHAT:
        log("(ingen Telegram-token satt) ->\n" + text)
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": True}, timeout=15)
        if r.status_code != 200:
            log(f"Telegram-fel {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log(f"Telegram-fel: {e}")


def near_msg(p, prog, speed):
    speed_txt = f"{speed:+.2f} %/min" if speed is not None else "ny"
    return (
        f"🚀 <b>SNART GRADUERING – {prog:.1f}%</b>\n\n"
        f"🪙 Namn: <b>{esc(p['name'])}</b>\n"
        f"🏷 Ticker: <b>${esc(p['symbol'])}</b>\n"
        f"📍 Kontrakt: <code>{p['mint']}</code>\n\n"
        f"📈 Bonding curve: <b>{prog:.1f}%</b>  ({speed_txt})\n"
        f"💰 Market cap: {fmt_usd(p['mcap'])}\n"
        f"📊 Volym 24h: {fmt_usd(p['vol24'])}\n"
        f"🔄 Senaste 5 min: {p['buys5']} köp / {p['sells5']} sälj\n"
        f"⏱ Skapad: {fmt_age(p['created'])} sedan\n\n"
        f"{links(p['mint'])}"
    )


def new_msg(p, prog):
    return (
        f"🆕 <b>NY COIN MED FART</b>\n\n"
        f"🪙 Namn: <b>{esc(p['name'])}</b>\n"
        f"🏷 Ticker: <b>${esc(p['symbol'])}</b>\n"
        f"📍 Kontrakt: <code>{p['mint']}</code>\n\n"
        f"⏱ Skapad: <b>{fmt_age(p['created'])} sedan</b>\n"
        f"📈 Bonding curve: {prog:.1f}%\n"
        f"💰 Market cap: {fmt_usd(p['mcap'])}\n"
        f"🔄 Senaste 5 min: {p['buys5']} köp / {p['sells5']} sälj\n"
        f"📊 Pris 5 min: {_pct(p.get('chg5'))} · 1 h: {_pct(p.get('chg1h'))}\n\n"
        f"{links(p['mint'])}"
    )


def _pct(x):
    return "?" if x is None else f"{x:+.0f}%"


def grad_msg(p, info):
    took = ""
    if info.get("time"):
        mins = int((time.time() - info["time"]) // 60)
        took = f"\n⏱ {mins} min efter {info.get('progress', MIN_PROGRESS):.0f}%-larmet"
    mint = p.get("mint") or info.get("mint")
    return (
        f"🎓 <b>GRADUERAD – nu på marknaden!</b>\n\n"
        f"🪙 Namn: <b>{esc(info.get('name') or p.get('name'))}</b>\n"
        f"🏷 Ticker: <b>${esc(info.get('symbol') or p.get('symbol'))}</b>\n"
        f"📍 Kontrakt: <code>{mint}</code>\n\n"
        f"Flyttad till PumpSwap → köpbar i Phantom / Jupiter.\n"
        f"💰 Market cap: {fmt_usd(p.get('mcap'))}{took}\n\n"
        f"{links(mint)}"
    )


# ---------- Huvudlogik ----------
def scan(state):
    now = time.time()
    pools = fetch_pumpfun_pools()
    if not pools:
        log("Inga graderings-pooler hämtade från GeckoTerminal")

    candidates = []
    for p in pools:
        if not p["mint"] or not p["pool"]:
            continue
        prog = progress_of(p)
        if prog is None:
            continue
        speed = None
        prev = state["history"].get(p["mint"])
        if prev and now - prev[0] > 5:
            speed = (prog - prev[1]) / ((now - prev[0]) / 60)
        state["history"][p["mint"]] = [now, prog]
        p["_prog"], p["_speed"] = prog, speed

        if prog < MIN_PROGRESS or prog >= 99.95 or p["mint"] in state["alerted"]:
            continue
        if MIN_MCAP_USD and (p["mcap"] or 0) < MIN_MCAP_USD:
            continue
        if p["tx5"] < MIN_TX_5M or too_old(p):
            continue
        candidates.append(p)

    for p in candidates:
        fill_token_info(p)
        send(near_msg(p, p["_prog"], p["_speed"]))
        state["alerted"][p["mint"]] = {"progress": p["_prog"], "time": now, "pool": p["pool"],
                                       "mint": p["mint"], "name": p["name"], "symbol": p["symbol"]}
        log(f"LARM {p['symbol']} {p['_prog']:.1f}%")

    new_count = 0
    if ALERT_NEW:
        state.setdefault("new_alerted", {})
        seen = {p["pool"] for p in pools}
        fresh = [p for p in pools] + [p for p in fetch_new_pumpfun_pools() if p["pool"] not in seen]
        new_cands = []
        for p in fresh:
            if not p["mint"] or p["mint"] in state["new_alerted"]:
                continue
            age = age_minutes(p.get("created"))
            if age is None or age > NEW_MAX_AGE_MIN:
                continue
            prog = progress_of(p)
            if prog is None or prog >= 99.95:
                continue
            if prog < NEW_MIN_PROGRESS or prog > NEW_MAX_PROGRESS or p["tx5"] < NEW_MIN_TX_5M:
                continue
            # Måste gå uppåt: priset stiger, fler köp än sälj, curven växer
            buy_ratio = p["buys5"] / p["tx5"] if p["tx5"] else 0
            if buy_ratio < NEW_MIN_BUY_RATIO:
                continue
            if p.get("chg5") is not None and p["chg5"] < NEW_MIN_PRICE_UP_5M:
                continue
            prev = state["history"].get(p["mint"])
            if prev and prog < prev[1]:
                continue  # curven har gått ner sedan förra kollen
            state["history"][p["mint"]] = [now, prog]
            p["_prog"] = prog
            # Poäng: köptryck × aktivitet × prisuppgång
            p["_score"] = buy_ratio * p["tx5"] * (1 + max(p.get("chg5") or 0, 0) / 100)
            new_cands.append(p)
        new_cands.sort(key=lambda p: p["_score"], reverse=True)
        for p in new_cands[:NEW_MAX_PER_SCAN]:
            fill_token_info(p)
            send(new_msg(p, p["_prog"]))
            state["new_alerted"][p["mint"]] = now
            new_count += 1
            log(f"NY COIN {p['symbol']} {p['_prog']:.1f}%")

    if ALERT_GRADUATION:
        watch = {v["pool"]: m for m, v in state["alerted"].items()
                 if m not in state["graduated"] and now - v.get("time", 0) < 6 * 3600 and v.get("pool")}
        if watch:
            for p in fetch_pools_multi(list(watch)):
                mint = watch.get(p["pool"]) or p["mint"]
                if mint and is_graduated(p):
                    send(grad_msg(p, state["alerted"][mint]))
                    state["graduated"][mint] = now
                    log(f"GRADUERAD {state['alerted'][mint].get('symbol')}")

    log(f"Skannade {len(pools)} pooler, {len(candidates)} graderings-larm, {new_count} nya coins")
    return pools


def main():
    if "--test" in sys.argv:
        send("✅ Pump.fun-botten kan skicka meddelanden.")
        return
    state = load_state()
    start = time.time()
    first = True
    while True:
        try:
            pools = scan(state)
            save_state(state)
            if first and os.getenv("SEND_STARTUP", "false").lower() == "true":
                if pools:
                    top = sorted((p for p in pools if p.get("_prog") is not None and p["_prog"] < 99.95 and not too_old(p)),
                                 key=lambda p: p["_prog"], reverse=True)[:3]
                    lines = "\n".join(f"• {esc(p['name'])} (${esc(p['symbol'])}): {p['_prog']:.1f}%"
                                      for p in top) or "inga just nu"
                    send(f"✅ <b>Pump.fun-botten är igång!</b> (GeckoTerminal)\n"
                         f"Larmar vid ≥{MIN_PROGRESS:.0f}%, coins max {MAX_AGE_DAYS:g} dagar gamla.\n"
                         f"🆕 Nya coins: max {NEW_MAX_AGE_MIN:g} min gamla, ≥{NEW_MIN_TX_5M} trades/5 min, {NEW_MIN_PROGRESS:g}–{NEW_MAX_PROGRESS:g}% curve.\n\nNärmast graduering just nu:\n{lines}")
                else:
                    send("⚠️ Botten startade men fick ingen data från GeckoTerminal. Kolla loggen.")
            first = False
        except Exception as e:
            log(f"Oväntat fel: {e}")
        if MAX_RUNTIME_SEC and time.time() - start + POLL_SEC > MAX_RUNTIME_SEC:
            break
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
