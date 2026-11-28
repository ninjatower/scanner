#!/usr/bin/env python3
"""Master Carits 24/7 setup-scanner.

Leder efter præcis denne kæde på 5-minutters candles:
  1. Liquidity sweep af en top/bund, der er ramt mindst 2 gange
  2. Break of structure (luk gennem seneste swing) efter sweepet
  3. Fair value gap i bevægelsen, der brød strukturen
  4. Retest af FVG'en  ->  SETUP (entry midt i FVG)

Sender Telegram-besked (og evt. Telegram-opkald via CallMeBot), når alle 4 trin er opfyldt.
Kun standardbiblioteket bruges, så der skal ikke installeres noget.
Ikke finansiel rådgivning: scanneren finder mønstre, den handler ikke.
"""
import json, os, sys, time, traceback, urllib.parse, urllib.request
import datetime as dt
try:
    from zoneinfo import ZoneInfo
    CPH, NY = ZoneInfo("Europe/Copenhagen"), ZoneInfo("America/New_York")
except Exception:  # meget gammel Python: brug UTC-tilnærmelse
    CPH = NY = dt.timezone.utc

# ---------------- konfiguration (fra miljøvariabler / /etc/scanner.env) ----------------
TD_KEY = os.environ.get("TD_KEY", "").strip()
TG_TOKEN = os.environ.get("TG_TOKEN", "").strip()
TG_CHAT = os.environ.get("TG_CHAT", "").strip()
CALL_USER = os.environ.get("CALL_USER", "").strip()          # fx @ditbrugernavn (tom = ingen opkald)
CALL_LANG = os.environ.get("CALL_LANG", "da-DK-Standard-A").strip()
STATE_DIR = os.environ.get("STATE_DIRECTORY", os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(STATE_DIR, "state.json")
HEARTBEAT_HOUR = int(os.environ.get("HEARTBEAT_HOUR", "7"))  # dansk tid

SYMBOLS = [
    {"sym": "XAU/USD", "name": "Guld (XAUUSD)", "src": "td", "hours": "fx"},
    {"sym": "EUR/USD", "name": "EUR/USD", "src": "td", "hours": "fx_day"},
    {"sym": "QQQ", "name": "Nasdaq-100 (QQQ)", "src": "td", "hours": "ny"},
    {"sym": "BTCUSDT", "name": "Bitcoin", "src": "bn", "hours": "24"},
    {"sym": "ETHUSDT", "name": "Ethereum", "src": "bn", "hours": "24"},
]
BAR = 300          # 5 minutter i sekunder
SW = 5             # swing-styrke for likviditetsniveauer (5 candles på hver side)
MIN_TOUCH = 2      # niveauet skal være ramt mindst 2 gange
FRESH_BARS = int(os.environ.get("FRESH_BARS", "2"))  # alarm kun hvis retesten er så mange candles gammel eller nyere

def log(*a):
    print(dt.datetime.now(CPH).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)

# ---------------- netværk ----------------
def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "carit-scanner/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")

def http_post(url, data, timeout=20):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": "carit-scanner/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")

def tg_send(text, chat=None):
    chat = chat or STATE.get("chat") or TG_CHAT
    if not (TG_TOKEN and chat):
        log("Telegram ikke sat op – besked:", text.replace("\n", " | "))
        return False
    try:
        http_post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                  {"chat_id": chat, "text": text, "disable_web_page_preview": "true"})
        return True
    except Exception as e:
        log("Telegram-fejl:", e)
        return False

def tg_call(text):
    if not CALL_USER:
        return
    try:
        q = urllib.parse.urlencode({"user": CALL_USER, "text": text[:250], "lang": CALL_LANG, "rpt": "2"})
        http_get("https://api.callmebot.com/start.php?" + q, timeout=40)
        log("Opkald sendt via CallMeBot")
    except Exception as e:
        log("Opkald-fejl:", e)

# ---------------- data ----------------
def ts_utc(s):
    return int(dt.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp())

def fetch_td(sym):
    q = urllib.parse.urlencode({"symbol": sym, "interval": "5min", "outputsize": 400,
                                "timezone": "UTC", "apikey": TD_KEY})
    d = json.loads(http_get("https://api.twelvedata.com/time_series?" + q))
    if d.get("status") == "error" or "values" not in d:
        raise RuntimeError(d.get("message", "ukendt Twelve Data-fejl"))
    c = [{"t": ts_utc(v["datetime"]), "o": float(v["open"]), "h": float(v["high"]),
          "l": float(v["low"]), "c": float(v["close"])} for v in d["values"]]
    c.sort(key=lambda k: k["t"])
    if c and c[-1]["t"] + BAR > time.time():   # dropper candlen, der stadig er i gang
        c.pop()
    return c

def fetch_bn(sym):
    last = None
    for host in ("https://api.binance.com", "https://data-api.binance.vision"):
        try:
            rows = json.loads(http_get(f"{host}/api/v3/klines?symbol={sym}&interval=5m&limit=400"))
            now_ms = time.time() * 1000
            return [{"t": int(r[0] // 1000), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
                     "c": float(r[4])} for r in rows if r[6] < now_ms]
        except Exception as e:
            last = e
    kr = {"BTCUSDT": "XBTUSD", "ETHUSDT": "ETHUSD"}.get(sym)
    if kr:
        try:
            d = json.loads(http_get(f"https://api.kraken.com/0/public/OHLC?pair={kr}&interval=5"))
            if d.get("error"):
                raise RuntimeError(d["error"])
            rows = next(v for k, v in d["result"].items() if k != "last")
            c = [{"t": int(r[0]), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4])} for r in rows]
            if c and c[-1]["t"] + BAR > time.time():
                c.pop()
            return c[-400:]
        except Exception as e:
            last = e
    raise RuntimeError(f"Kryptodata utilgængelig: {last}")

def market_open(hours, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    wd, h = now.weekday(), now.hour          # mandag=0 ... søndag=6
    if hours == "24":
        return True
    if hours in ("fx", "fx_day"):
        if wd == 5 or (wd == 6 and h < 22) or (wd == 4 and h >= 22):
            return False
        return True if hours == "fx" else (wd < 5 and 6 <= h < 21)
    if hours == "ny":
        n = now.astimezone(NY)
        m = n.hour * 60 + n.minute
        return n.weekday() < 5 and 570 <= m < 960
    return True

# ---------------- analyse ----------------
def atr(c, n=14):
    s = k = 0
    for i in range(max(1, len(c) - n * 3), len(c)):
        s += max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"]))
        k += 1
    return s / k if k else 0.0

def swings(c, L):
    hi, lo = [], []
    for i in range(L, len(c) - L):
        isH = all(c[j]["h"] < c[i]["h"] for j in range(i - L, i + L + 1) if j != i)
        isL = all(c[j]["l"] > c[i]["l"] for j in range(i - L, i + L + 1) if j != i)
        if isH: hi.append(i)
        if isL: lo.append(i)
    return hi, lo

def ema(v, n):
    k, e, out = 2 / (n + 1), v[0], []
    for x in v:
        e = x * k + e * (1 - k)
        out.append(e)
    return out

def agg(c, minutes):
    out, step = [], minutes * 60
    for k in c:
        key = k["t"] // step * step
        if out and out[-1]["t"] == key:
            b = out[-1]; b["h"] = max(b["h"], k["h"]); b["l"] = min(b["l"], k["l"]); b["c"] = k["c"]
        else:
            out.append({"t": key, "o": k["o"], "h": k["h"], "l": k["l"], "c": k["c"]})
    return out

def levels(c, A):
    hi, lo = swings(c, SW)
    raw = []
    for typ, idx in (("high", hi), ("low", lo)):
        for i in idx:
            raw.append({"type": typ, "p": c[i]["h"] if typ == "high" else c[i]["l"], "t": c[i]["t"],
                        "confT": c[min(i + SW, len(c) - 1)]["t"] + BAR, "touches": 1})
    raw.sort(key=lambda x: x["t"])
    merged = []
    for L in raw:
        m = next((x for x in merged if not x.get("dead") and x["type"] == L["type"]
                  and abs(x["p"] - L["p"]) <= 0.3 * A), None)
        beyond = m is not None and (L["p"] > m["p"] + 0.1 * A if L["type"] == "high" else L["p"] < m["p"] - 0.1 * A)
        if m is not None and not beyond:
            m["touches"] += 1
            m["p"] = max(m["p"], L["p"]) if L["type"] == "high" else min(m["p"], L["p"])
            m["t"], m["confT"] = L["t"], max(m["confT"], L["confT"])
        else:
            if m is not None:
                m["dead"] = True
            merged.append(dict(L))
    for L in merged:
        L["swept"] = any(k["t"] > L["confT"] and (k["h"] > L["p"] if L["type"] == "high" else k["l"] < L["p"]) for k in c)
    return merged

def bias(c):
    if len(c) < 25:
        return "neutral"
    cl = [k["c"] for k in c]
    e20, e50, n = ema(cl, 20), ema(cl, min(50, len(c) - 1)), len(c) - 1
    hi, lo = swings(c, 2)
    sc = (1 if cl[n] > e20[n] else -1) + (1 if e20[n] > e50[n] else -1)
    if len(hi) >= 2: sc += 1 if c[hi[-1]]["h"] > c[hi[-2]]["h"] else -1
    if len(lo) >= 2: sc += 1 if c[lo[-1]]["l"] > c[lo[-2]]["l"] else -1
    return "bull" if sc >= 3 else "bear" if sc <= -3 else "neutral"

def detect(c, lv, A, direction, sw5):
    n, up = len(c), direction == "bull"
    best = None
    i = n - 1
    while i >= max(5, n - 96) and best is None:
        for L in lv:
            if L["type"] != ("low" if up else "high") or L["confT"] >= c[i]["t"] or L["touches"] < MIN_TOUCH:
                continue
            p = L["p"]
            if not (c[i]["l"] < p if up else c[i]["h"] > p):
                continue
            nxt = c[i + 1]["c"] if i + 1 < n else None
            if not ((c[i]["c"] > p or (nxt is not None and nxt > p)) if up else (c[i]["c"] < p or (nxt is not None and nxt < p))):
                continue
            clean, k = True, i - 1
            while k >= 0 and c[k]["t"] > L["confT"]:
                if (c[k]["l"] < p) if up else (c[k]["h"] > p):
                    clean = False; break
                k -= 1
            if clean and (best is None or L["touches"] > best[1]["touches"]):
                best = (i, L)
        i -= 1
    if best is None:
        return None
    i, L = best
    p = L["p"]
    ext = min(c[k]["l"] for k in range(i, min(n, i + 3))) if up else max(c[k]["h"] for k in range(i, min(n, i + 3)))
    r = {"dir": direction, "stage": 1, "sweep": {"i": i, "t": c[i]["t"], "p": p, "ext": ext, "touches": L["touches"]},
         "age": n - 1 - i}
    hi, lo = sw5
    ref = None
    for x in reversed(hi if up else lo):
        if i - 40 <= x < i:
            rp = c[x]["h"] if up else c[x]["l"]
            if (rp > p) if up else (rp < p):
                ref = {"i": x, "p": rp}; break
    if ref is None:
        x = max(0, i - 12)
        for k in range(x, i):
            if (c[k]["h"] > c[x]["h"]) if up else (c[k]["l"] < c[x]["l"]):
                x = k
        ref = {"i": x, "p": c[x]["h"] if up else c[x]["l"]}
    j = -1
    for k in range(i + 1, min(n, i + 41)):
        if (c[k]["c"] < ext) if up else (c[k]["c"] > ext):
            r["dead"] = True; return r
        if (c[k]["c"] > ref["p"]) if up else (c[k]["c"] < ref["p"]):
            j = k; break
    r["bos"] = {"ref": ref, "i": j}
    if j < 0:
        if r["age"] > 40: r["dead"] = True
        return r
    r["stage"], r["age"] = 2, n - 1 - j
    fvgs = []
    for k in range(i + 2, min(n, j + 5)):
        g = (c[k]["l"] - c[k - 2]["h"]) if up else (c[k - 2]["l"] - c[k]["h"])
        if g >= 0.06 * A:
            fvgs.append({"k": k, "g": g, "lo": c[k - 2]["h"] if up else c[k]["h"], "hi": c[k]["l"] if up else c[k - 2]["l"]})
    if not fvgs:
        if r["age"] > 36: r["dead"] = True
        return r
    valid = []
    for fv in fvgs:                       # en FVG er ugyldig, hvis prisen lukker igennem den
        m, dead = -1, False
        for k in range(fv["k"] + 1, n):
            if (c[k]["c"] < fv["lo"]) if up else (c[k]["c"] > fv["hi"]):
                dead = True; break
            if m < 0 and ((c[k]["l"] <= fv["hi"]) if up else (c[k]["h"] >= fv["lo"])):
                m = k
        if not dead:
            valid.append((fv, m))
    if not valid:
        r["dead"] = True; return r
    tested = [x for x in valid if x[1] >= 0]
    if tested:
        fv, m = max(tested, key=lambda x: (x[1], x[0]["hi"] if up else -x[0]["lo"]))
    else:
        fv, m = max(valid, key=lambda x: x[0]["hi"] if up else -x[0]["lo"])
    r["stage"], r["fvg"], r["age"] = 3, fv, n - 1 - fv["k"]
    entry = (fv["lo"] + fv["hi"]) / 2
    sl = ext - 0.15 * A if up else ext + 0.15 * A
    risk = abs(entry - sl)
    opp = [x for x in lv if x["type"] == ("high" if up else "low") and not x["swept"]
           and ((x["p"] > entry + 1.5 * risk) if up else (x["p"] < entry - 1.5 * risk))]
    if opp:
        tp = (min if up else max)(x["p"] for x in opp); src = "næste likviditet"
    else:
        tp = entry + 2 * risk if up else entry - 2 * risk; src = "2R"
    r["plan"] = {"entry": entry, "sl": sl, "tp": tp, "rr": abs(tp - entry) / risk if risk else 0, "src": src}
    if m < 0:
        if r["age"] > 48: r["dead"] = True
        return r
    r["stage"], r["retest_t"], r["age"] = 4, c[m]["t"], n - 1 - m
    for k in range(m, n):
        if (c[k]["l"] <= sl) if up else (c[k]["h"] >= sl):
            r["outcome"] = "SL ramt"; break
        if (c[k]["h"] >= tp) if up else (c[k]["l"] <= tp):
            r["outcome"] = "TP ramt"; break
    return r

def analyze(c):
    if len(c) < 60:
        return None
    A = atr(c)
    lv = levels(c, A)
    sw5 = swings(c, 2)
    cands = [x for x in (detect(c, lv, A, d, sw5) for d in ("bull", "bear")) if x and not x.get("dead")]
    live = sorted([x for x in cands if not x.get("outcome")], key=lambda x: (-x["stage"], x["age"]))
    u = live[0] if live else None
    b1 = bias(agg(c, 60))
    if u and u.get("plan"):
        pts = (b1 == u["dir"]) + (u["sweep"]["touches"] >= 2) + (u["plan"]["rr"] >= 2)
        u["grade"] = "A" if pts >= 3 else "B" if pts == 2 else "C"
    return {"setup": u, "bias": b1, "last": c[-1]["c"], "A": A}

# ---------------- tilstand ----------------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def save_state():
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(STATE, f)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log("Kunne ikke gemme tilstand:", e)

STATE = load_state()
STATE.setdefault("seen", {}); STATE.setdefault("errors", {}); STATE.setdefault("today", {})
LAST = {}   # seneste analyse pr. symbol (til /status)

def fmt(p, ref):
    d = 5 if ref < 20 else 2
    return f"{p:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")

def cph(t):
    return dt.datetime.fromtimestamp(t, CPH).strftime("%H:%M")

def alert(s, an):
    u, ref = an["setup"], an["last"]
    up = u["dir"] == "bull"
    pl = u["plan"]
    side = "sell-side (under bunde)" if up else "buy-side (over toppe)"
    trend = {"bull": "op", "bear": "ned"}.get(an["bias"], "neutral")
    msg = (f"{'🟢' if up else '🔴'} SETUP: {s['name']} {'LONG' if up else 'SHORT'}\n"
           f"Alle 4 trin opfyldt på 5m:\n"
           f"1. Sweep af {side} ved {fmt(u['sweep']['p'], ref)} (ramt {u['sweep']['touches']}×)\n"
           f"2. BOS {'over' if up else 'under'} {fmt(u['bos']['ref']['p'], ref)}\n"
           f"3. {'Bullish' if up else 'Bearish'} FVG {fmt(u['fvg']['lo'], ref)} – {fmt(u['fvg']['hi'], ref)}\n"
           f"4. Retest af FVG ✓ (kl. {cph(u['retest_t'])})\n\n"
           f"Entry (midt i FVG): {fmt(pl['entry'], ref)}\n"
           f"Stop loss: {fmt(pl['sl'], ref)}\n"
           f"Take profit ({pl['src']}): {fmt(pl['tp'], ref)}\n"
           f"R:R 1:{pl['rr']:.1f} · Kvalitet {u.get('grade', '–')} · Trend 1t: {trend}\n"
           f"Pris nu: {fmt(ref, ref)}\n\n"
           f"Ikke finansiel rådgivning – du beslutter selv.")
    tg_send(msg)
    tg_call(f"Master Carit. Setup på {s['name']}. {'Long' if up else 'Short'}. "
            f"Entry {fmt(pl['entry'], ref)}. Stop {fmt(pl['sl'], ref)}. Kvalitet {u.get('grade', '')}.")
    day = dt.datetime.now(CPH).strftime("%Y-%m-%d")
    STATE["today"][day] = STATE["today"].get(day, 0) + 1

def scan_symbol(s):
    c = fetch_td(s["sym"]) if s["src"] == "td" else fetch_bn(s["sym"])
    an = analyze(c)
    if an is None:
        return
    LAST[s["sym"]] = an
    u = an["setup"]
    if u and u["stage"] == 4 and not u.get("outcome") and u["age"] < FRESH_BARS:
        key = f"{s['sym']}|{u['dir']}|{u['sweep']['t']}"
        if key not in STATE["seen"]:
            STATE["seen"][key] = int(time.time())
            log("SETUP", s["sym"], u["dir"], u["plan"])
            alert(s, an)

def note_error(s, e):
    err = STATE["errors"].setdefault(s["sym"], {"since": int(time.time()), "told": False})
    if not err["told"] and time.time() - err["since"] > 3600:
        tg_send(f"⚠️ {s['name']}: kunne ikke hente data i over en time.\nFejl: {str(e)[:200]}")
        err["told"] = True

def clear_error(s):
    err = STATE["errors"].pop(s["sym"], None)
    if err and err.get("told"):
        tg_send(f"✅ {s['name']}: data virker igen.")

# ---------------- Telegram-kommandoer ----------------
def status_text():
    lines = ["📊 Status (5m-scanner):"]
    stg = ["intet setup", "sweep", "BOS", "FVG – venter retest", "SETUP"]
    for s in SYMBOLS:
        an = LAST.get(s["sym"])
        if not market_open(s["hours"]):
            lines.append(f"• {s['name']}: lukket"); continue
        if not an:
            lines.append(f"• {s['name']}: venter på data"); continue
        u = an["setup"]
        st = stg[u["stage"]] if u else stg[0]
        d = (" long" if u["dir"] == "bull" else " short") if u else ""
        lines.append(f"• {s['name']}: {fmt(an['last'], an['last'])} – {st}{d}")
    day = dt.datetime.now(CPH).strftime("%Y-%m-%d")
    lines.append(f"\nSetups i dag: {STATE['today'].get(day, 0)}")
    return "\n".join(lines)

def poll_commands():
    if not TG_TOKEN:
        return
    try:
        q = urllib.parse.urlencode({"timeout": 0, "offset": STATE.get("offset", 0)})
        d = json.loads(http_get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates?{q}"))
    except Exception as e:
        log("getUpdates-fejl:", e); return
    for upd in d.get("result", []):
        STATE["offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip().lower()
        if not chat:
            continue
        allowed = TG_CHAT or STATE.get("chat")
        if not allowed:                          # første besked binder botten til dig
            STATE["chat"] = chat
            tg_send("✅ Forbundet, Master Carit. Jeg sender dine setups her.\n"
                    "Kommandoer: /status · /test · /opkald\n(Din chat-id er " + chat + ")", chat)
            continue
        if chat != str(allowed):
            continue                             # ignorerer alle andre
        if text.startswith("/status"):
            tg_send(status_text())
        elif text.startswith("/test"):
            tg_send("🧪 Test: scanneren kører, og beskeder virker.")
        elif text.startswith("/opkald"):
            if CALL_USER:
                tg_send("📞 Ringer til dig nu via CallMeBot…")
                tg_call("Hej Master Carit. Dette er en test af din trading scanner. Opkald virker.")
            else:
                tg_send("Opkald er ikke slået til (CALL_USER mangler i opsætningen).")

def heartbeat():
    now = dt.datetime.now(CPH)
    day = now.strftime("%Y-%m-%d")
    if now.hour >= HEARTBEAT_HOUR and STATE.get("hb") != day:
        STATE["hb"] = day
        y = (now - dt.timedelta(days=1)).strftime("%Y-%m-%d")
        tg_send(f"☀️ God morgen Master Carit – scanneren kører.\nSetups i går: {STATE['today'].get(y, 0)}\n\n" + status_text())

def prune():
    cut = time.time() - 4 * 86400
    STATE["seen"] = {k: v for k, v in STATE["seen"].items() if v > cut}
    keep = sorted(STATE["today"])[-7:]
    STATE["today"] = {k: STATE["today"][k] for k in keep}

# ---------------- hovedløkke ----------------
def cycle():
    for s in SYMBOLS:
        if not market_open(s["hours"]):
            continue
        if s["src"] == "td" and not TD_KEY:
            continue
        try:
            scan_symbol(s)
            clear_error(s)
        except Exception as e:
            log("Fejl", s["sym"], e)
            note_error(s, e)
        time.sleep(1.5)
    heartbeat()
    prune()
    save_state()

def main():
    if "--once" in sys.argv:                      # GitHub-tilstand: én kørsel hvert 5. minut
        poll_commands()
        if not STATE.get("started") and (STATE.get("chat") or TG_CHAT):
            STATE["started"] = 1
            tg_send("🚀 Scanneren kører nu på GitHub.\nJeg tjekker cirka hvert 5. minut: sweep → BOS → FVG → retest (5m).\n"
                    "Skriv /status for at se markederne (svar kan tage op til 5-10 min).")
        cycle(); print(status_text()); return
    log("Scanner starter")
    if not TD_KEY:
        log("ADVARSEL: TD_KEY mangler – guld, EUR/USD og Nasdaq scannes ikke.")
    tg_send("🚀 Scanneren er startet på serveren.\nJeg tjekker hvert 5. minut: sweep → BOS → FVG → retest (5m).\n"
            "Skriv /status for at se markederne.") if (STATE.get("chat") or TG_CHAT) else \
        log("Skriv /start til din Telegram-bot for at forbinde den.")
    while True:
        try:
            poll_commands()
            now = time.time()
            nxt = (int(now) // BAR + 1) * BAR + 20     # 20 sek. efter hver 5m-candle lukker
            while time.time() < nxt:
                time.sleep(min(10, max(0.5, nxt - time.time())))
                poll_commands()
            cycle()
        except KeyboardInterrupt:
            break
        except Exception:
            log("Uventet fejl:\n" + traceback.format_exc())
            time.sleep(30)

if __name__ == "__main__":
    main()
