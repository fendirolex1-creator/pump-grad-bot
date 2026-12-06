"""
Pump.fun Graduation Bot
-----------------------
Bevakar pump.fun och skickar Telegram-larm när en memecoin:
  1) passerar MIN_PROGRESS % (standard 94 %) på bonding curve  -> "snart ute"
  2) når 100 % och graduerar till PumpSwap                      -> "nu handelbar i Phantom/Jupiter"

Datakälla: pump.funs publika frontend-API (gratis, ingen nyckel).
Körs i en loop i MAX_RUNTIME_SEC sekunder och sparar state i state.json,
så GitHub Actions kan starta om den var 5:e minut utan dubbla larm.
"""

import json
import os
import sys
import time
from datetime import datetime, timezone

import requests

# ---------- Inställningar (kan ändras via env / GitHub-variabler) ----------
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")

MIN_PROGRESS = float(os.getenv("MIN_PROGRESS", "94"))          # larmgräns i %
MIN_MCAP_USD = float(os.getenv("MIN_MCAP_USD", "0"))           # 0 = av
MAX_IDLE_MIN = float(os.getenv("MAX_IDLE_MIN", "15"))          # hoppa över coins utan trade senaste X min
INCLUDE_NSFW = os.getenv("INCLUDE_NSFW", "false").lower() == "true"
ALERT_GRADUATION = os.getenv("ALERT_GRADUATION", "true").lower() == "true"

POLL_SEC = int(os.getenv("POLL_SEC", "20"))                    # hur ofta pump.fun frågas
MAX_RUNTIME_SEC = int(os.getenv("MAX_RUNTIME_SEC", "270"))     # 0 = kör för evigt (lokalt/VPS)
SCAN_LIMIT = int(os.getenv("SCAN_LIMIT", "50"))                # antal coins (högst mcap) som skannas

STATE_FILE = os.getenv("STATE_FILE", "state.json")
API = "https://frontend-api-v3.pump.fun"

# pump.fun: 1 mdr tokens (6 decimaler), 793 100 000 säljs via bonding curve
INITIAL_REAL_TOKENS = 793_100_000 * 10**6

HEADERS = {
    "User-Agent": "Mozilla/5.0 (pump-grad-bot)",
    "Accept": "application/json",
    "Origin": "https://pump.fun",
    "Referer": "https://pump.fun/",
}


# ---------- Hjälpfunktioner ----------
def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("alerted", {})      # mint -> {progress, time, name, symbol}
    s.setdefault("graduated", {})    # mint -> time
    s.setdefault("history", {})      # mint -> [ts, progress]  (för fart)
    return s


def save_state(s):
    # Rensa gammalt (> 3 dygn) så filen inte växer
    cutoff = time.time() - 3 * 86400
    s["alerted"] = {k: v for k, v in s["alerted"].items() if v.get("time", 0) > cutoff}
    s["graduated"] = {k: v for k, v in s["graduated"].items() if v > cutoff}
    s["history"] = {k: v for k, v in s["history"].items() if v[0] > time.time() - 3600}
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


def progress_of(coin):
    """Bonding curve-progress i % (0-100)."""
    if coin.get("complete"):
        return 100.0
    real = coin.get("real_token_reserves")
    if real is None:
        return None
    try:
        p = 100.0 * (1 - float(real) / INITIAL_REAL_TOKENS)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(100.0, p))


def to_seconds(ts):
    """pump.fun-tidsstämplar är ibland i ms, ibland s."""
    if not ts:
        return None
    ts = float(ts)
    return ts / 1000 if ts > 1e12 else ts


def fmt_usd(x):
    if x is None:
        return "?"
    x = float(x)
    if x >= 1e6:
        return f"${x/1e6:.2f}M"
    if x >= 1e3:
        return f"${x/1e3:.1f}k"
    return f"${x:.0f}"


def fmt_age(sec):
    if sec is None:
        return "?"
    m = int(sec // 60)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min"
    return f"{h // 24} dagar"


def esc(t):
    return (str(t or "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def is_graduated(coin):
    return bool(coin.get("complete") or coin.get("pump_swap_pool") or coin.get("raydium_pool"))


# ---------- pump.fun ----------
def get_json(url, params=None):
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=15)
            if r.status_code == 200:
                return r.json()
            log(f"HTTP {r.status_code} från {url}: {r.text[:150]}")
        except Exception as e:
            log(f"Fel mot {url}: {e}")
        time.sleep(2 * (attempt + 1))
    return None


def fetch_near_graduation():
    """Coins som inte graduerat än, sorterade på market cap (= närmast 100 %)."""
    data = get_json(f"{API}/coins", {
        "offset": 0,
        "limit": SCAN_LIMIT,
        "sort": "market_cap",
        "order": "DESC",
        "includeNsfw": str(INCLUDE_NSFW).lower(),
        "complete": "false",
    })
    if isinstance(data, dict):  # vissa versioner wrappar i {"coins": [...]} / {"data": [...]}
        data = data.get("coins") or data.get("data") or []
    return data or []


def fetch_coin(mint):
    data = get_json(f"{API}/coins/{mint}")
    if isinstance(data, dict) and "data" in data and isinstance(data["data"], dict):
        data = data["data"]
    return data


# ---------- Telegram ----------
def send(text):
    if not TG_TOKEN or not TG_CHAT:
        log("(ingen Telegram-token satt) ->\n" + text)
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=15,
        )
        if r.status_code != 200:
            log(f"Telegram-fel {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log(f"Telegram-fel: {e}")


def links(mint):
    return (f'<a href="https://pump.fun/coin/{mint}">pump.fun</a> · '
            f'<a href="https://dexscreener.com/solana/{mint}">DexScreener</a> · '
            f'<a href="https://solscan.io/token/{mint}">Solscan</a>')


def socials(coin):
    out = []
    for key, label in (("twitter", "X"), ("telegram", "TG"), ("website", "Web")):
        url = coin.get(key)
        if url and str(url).startswith("http"):
            out.append(f'<a href="{esc(url)}">{label}</a>')
    return " · ".join(out) if out else "inga"


def near_msg(coin, prog, speed):
    mint = coin["mint"]
    now = time.time()
    created = to_seconds(coin.get("created_timestamp"))
    sol_in_curve = coin.get("real_sol_reserves")
    sol_txt = f"{float(sol_in_curve)/1e9:.1f} SOL" if sol_in_curve is not None else "?"
    speed_txt = f"{speed:+.2f} %/min" if speed is not None else "ny"
    return (
        f"🚀 <b>SNART GRADUERING – {prog:.1f}%</b>\n"
        f"<b>{esc(coin.get('name'))}</b> (${esc(coin.get('symbol'))})\n\n"
        f"📈 Bonding curve: <b>{prog:.1f}%</b>  ({speed_txt})\n"
        f"💰 Market cap: {fmt_usd(coin.get('usd_market_cap'))}\n"
        f"🏦 I curve: {sol_txt}\n"
        f"⏱ Ålder: {fmt_age(now - created if created else None)}\n"
        f"💬 Replies: {coin.get('reply_count', '?')}\n"
        f"🔗 Socials: {socials(coin)}\n\n"
        f"<code>{mint}</code>\n"
        f"{links(mint)}"
    )


def grad_msg(coin, info):
    mint = coin["mint"]
    took = ""
    if info and info.get("time"):
        took = f"\n⏱ {fmt_age(time.time() - info['time'])} efter {info.get('progress', MIN_PROGRESS):.0f}%-larmet"
    return (
        f"🎓 <b>GRADUERAD – nu på marknaden!</b>\n"
        f"<b>{esc(coin.get('name'))}</b> (${esc(coin.get('symbol'))})\n\n"
        f"Flyttad till PumpSwap → köpbar i Phantom / Jupiter / DEX:er.\n"
        f"💰 Market cap: {fmt_usd(coin.get('usd_market_cap'))}{took}\n\n"
        f"<code>{mint}</code>\n"
        f"{links(mint)}"
    )


# ---------- Huvudlogik ----------
def scan(state):
    now = time.time()
    coins = fetch_near_graduation()
    if not coins:
        log("Inga coins hämtade (API nere eller blockerat?)")
        return

    hits = 0
    for c in coins:
        mint = c.get("mint")
        if not mint:
            continue
        prog = progress_of(c)
        if prog is None:
            continue

        # Fart: % per minut sedan förra skanningen
        speed = None
        prev = state["history"].get(mint)
        if prev and now - prev[0] > 5:
            speed = (prog - prev[1]) / ((now - prev[0]) / 60)
        state["history"][mint] = [now, prog]

        if prog < MIN_PROGRESS or mint in state["alerted"]:
            continue
        if MIN_MCAP_USD and float(c.get("usd_market_cap") or 0) < MIN_MCAP_USD:
            continue
        last_trade = to_seconds(c.get("last_trade_timestamp"))
        if MAX_IDLE_MIN and last_trade and now - last_trade > MAX_IDLE_MIN * 60:
            continue  # gammal coin som fastnat nära 100 %

        send(near_msg(c, prog, speed))
        state["alerted"][mint] = {"progress": prog, "time": now,
                                  "name": c.get("name"), "symbol": c.get("symbol")}
        hits += 1
        log(f"LARM {c.get('symbol')} {prog:.1f}%")

    # Kolla om larmade coins har graduerat
    if ALERT_GRADUATION:
        for mint, info in list(state["alerted"].items()):
            if mint in state["graduated"] or now - info.get("time", 0) > 6 * 3600:
                continue
            coin = fetch_coin(mint)
            if coin and is_graduated(coin):
                coin.setdefault("mint", mint)
                send(grad_msg(coin, info))
                state["graduated"][mint] = now
                log(f"GRADUERAD {info.get('symbol')}")

    log(f"Skannade {len(coins)} coins, {hits} nya larm")


def main():
    if "--test" in sys.argv:
        send("✅ Pump.fun-botten är igång och kan skicka meddelanden.")
        return
    state = load_state()
    if os.getenv("SEND_STARTUP", "false").lower() == "true":
        coins = fetch_near_graduation()
        if coins:
            top = sorted(((progress_of(c) or 0, c) for c in coins if c.get("mint")),
                         key=lambda x: x[0], reverse=True)[:3]
            lines = "\n".join(f"• {esc(c.get('symbol'))}: {p:.1f}%" for p, c in top)
            send(f"✅ <b>Pump.fun-botten är igång!</b>\nLarmar vid ≥{MIN_PROGRESS:.0f}%.\n\n"
                 f"Närmast graduering just nu:\n{lines}")
        else:
            send("⚠️ Pump.fun-botten startade, men kunde inte hämta data från pump.fun "
                 "(API blockerat eller nere). Kolla loggen i GitHub Actions.")
    start = time.time()
    while True:
        try:
            scan(state)
            save_state(state)
        except Exception as e:
            log(f"Oväntat fel: {e}")
        if MAX_RUNTIME_SEC and time.time() - start + POLL_SEC > MAX_RUNTIME_SEC:
            break
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
