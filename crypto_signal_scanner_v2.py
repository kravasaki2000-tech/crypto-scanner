#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сигнальный сканер v2 — двухэтапные уведомления + историческая справка + предупреждения календаря.
Пары: BTC, ETH, SOL, XRP, DOGE, BNB, ADA, LINK, AVAX, DOT (TON исключён — отсутствует на OKX).
ТФ: 1ч. Стратегия: двойной экстремум + RSI-дивергенция + CCI-подтверждение + объём + уровень.

Фазы уведомлений:
  [НАБЛЮДЕНИЕ]  цена вошла в зону уровня: уровень, касания, RSI/CCI, последний лоу/хай.
                Повтор — при обновлении экстремума (не чаще 1/ч) или повторном заходе (1/6ч).
  [ФОРМИРУЕТСЯ] наметился LL/HL (или HH/LH) в RSI-зоне, но CCI/объём/подтверждение не сошлись:
                пишет, чего именно ждёт. Не чаще 1 раза в 2ч на пару-сторону.
  [СИГНАЛ]      всё сошлось: LONG/SHORT, вход, стоп (за выносом −0.25 ATR), тейк (2R лонг /
                3R шорт) и цель EMA20 1ч. Риск/маржу не пишет.
  [ИСТОРИЯ]     к каждому сигналу бот подбирает аналогичные сетапы за год истории этой пары
                и даёт статистику: сколько, сколько тейков/стопов, средний R, последний пример.
  КАЛЕНДАРЬ     перед каждым сообщением проверяется ForexFactory: если в окне −1ч/+1.5ч есть
                событие High impact (USD/ALL), в конец добавляется предупреждение «воздержаться».

Запуск:
  python crypto_signal_scanner_v2.py           # один скан
  python crypto_signal_scanner_v2.py --loop    # цикл каждые 300 сек
  python crypto_signal_scanner_v2.py --test    # один скан с подробным выводом

Telegram: env-переменные TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID (вписывает пользователь).
Без них — только консоль и signals.log. Файлы рядом со скриптом:
scanner_state.json (память), signals.log (лог), history_cache/ (кэш истории, 12ч),
econ_cache.json (кэш календаря, 1ч).
"""

import os, sys, json, time, ssl, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "scanner_state.json")
LOG_FILE = os.path.join(BASE_DIR, "signals.log")
CACHE_DIR = os.path.join(BASE_DIR, "history_cache")

PAIRS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "LINK", "AVAX", "DOT"]

OKNO_CH = 42
FRESH_BARS = 10
RSI_LO, RSI_HI = 38.0, 62.0
VOL_K = 1.15
LEVEL_TOL = 0.012
CLUSTER_TOL = 0.008
MIN_TOUCH = 2
STOP_BUF_ATR = 0.25
TAKE_R = {"long": 2.0, "short": 3.0}
PIVOT_K = 3
SCAN_INTERVAL = 300
OBS_REPEAT_H = 6
EXT_UPDATE_H = 1
FORMING_REPEAT_H = 2
HISTORY_BARS = 8760
HISTORY_CACHE_TTL = 12 * 3600
MAX_BARS_TO_EXIT = 200

MSK = timezone(timedelta(hours=3))

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def now():
    return time.time()

def fmt_ts(ms):
    return datetime.fromtimestamp(int(ms) / 1000, MSK).strftime("%d.%m %H:%M")

def fnum(p):
    if p is None:
        return "—"
    digits = 5 if p < 1 else (4 if p < 10 else (2 if p < 1000 else 1))
    return f"{p:,.{digits}f}".replace(",", " ")

def log(msg):
    line = datetime.now(MSK).strftime("%d.%m %H:%M:%S") + "  " + msg
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

# ---------------- Экономический календарь (ForexFactory, без ключей) ----------------
ECON_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "econ_cache.json")

def _ms_now():
    return int(time.time() * 1000)

def econ_events():
    """Список важных (High impact) событий недели. Кэш на 1 час."""
    try:
        data = None
        try:
            with open(ECON_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
            if _ms_now() - cache.get("t", 0) < 3600 * 1000:
                data = cache.get("ev", [])
        except Exception:
            pass
        if data is None:
            url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=20).read()
            arr = json.loads(raw)
            ev = []
            for it in arr:
                try:
                    if it.get("impact") != "High":
                        continue
                    if it.get("country") not in ("USD", "US", "ALL"):
                        continue
                    dt = datetime.fromisoformat(it["date"].replace("Z", "+00:00"))
                    ev.append({"t": int(dt.timestamp() * 1000),
                               "title": it.get("title", "?"),
                               "country": it.get("country", "")})
                except Exception:
                    continue
            data = ev
            try:
                with open(ECON_CACHE_FILE, "w", encoding="utf-8") as f:
                    json.dump({"t": _ms_now(), "ev": ev}, f, ensure_ascii=False)
            except Exception:
                pass
        return data
    except Exception:
        return []

def econ_warning():
    """Предупреждение, если близко важное макро-событие (за 1.5 ч до и 1 ч после)."""
    try:
        tnow = _ms_now()
        for ev in econ_events():
            delta_min = (ev["t"] - tnow) / 60000.0
            if -60 <= delta_min <= 90:
                tm = datetime.fromtimestamp(ev["t"] / 1000, MSK)
                if delta_min >= 0:
                    return ("⚠ ВАЖНОЕ СОБЫТИЕ через {:.0f} мин: {} ({} {:02d}:{:02d} МСК) — "
                            "лучше воздержаться от входов".format(
                                delta_min, ev["title"], ev["country"], tm.hour, tm.minute))
                else:
                    return ("⚠ ТОЛЬКО ЧТО прошло важное событие: {} — "
                            "рынок нестабилен, лучше воздержаться от входов".format(ev["title"]))
    except Exception:
        pass
    return None

def tg_send(text):
    _warn = econ_warning()
    if _warn:
        text = text + "\n\n" + _warn
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            url = ("https://api.telegram.org/bot" + token +
                   "/sendMessage?chat_id=" + urllib.parse.quote(chat) +
                   "&text=" + urllib.parse.quote(text))
            http_json(url)
            log("  -> Telegram: отправлено")
        except Exception as e:
            log("  -> Telegram: ОШИБКА " + repr(e))
    else:
        log("  -> Telegram не настроен (env), сообщение — консоль/лог")

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(st):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception as e:
        log("  !! не удалось сохранить state: " + repr(e))


# ---------------- HTTP / OKX ----------------
def http_json(url, retries=3, timeout=25):
    last = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            time.sleep(1.5)
    raise last

def okx_candles(inst, limit=300, after=None, bar="1H"):
    url = ("https://www.okx.com/api/v5/market/candles?instId=" + inst +
           "&bar=" + bar + "&limit=" + str(limit))
    if after is not None:
        url += "&after=" + str(after)
    d = http_json(url)
    if d.get("code") != "0":
        raise RuntimeError("OKX: " + json.dumps(d)[:200])
    return d["data"]

def fetch_recent(inst, limit=300):
    rows = okx_candles(inst, limit=limit)
    rows = list(reversed(rows))
    return {
        "ts": [int(r[0]) for r in rows],
        "o": [float(r[1]) for r in rows],
        "h": [float(r[2]) for r in rows],
        "l": [float(r[3]) for r in rows],
        "c": [float(r[4]) for r in rows],
        "v": [float(r[5]) for r in rows],
    }

def fetch_history(inst, bars=HISTORY_BARS):
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(CACHE_DIR, inst.replace("/", "_") + ".json")
    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                blob = json.load(f)
            if now() - blob.get("ts", 0) < HISTORY_CACHE_TTL:
                return blob["data"]
        except Exception:
            pass
    out = []
    after = None
    while len(out) < bars:
        rows = okx_candles(inst, limit=300, after=after)
        if not rows:
            break
        out = rows + out
        oldest = int(rows[-1][0])
        if after is not None and oldest >= after:
            break
        after = oldest
        time.sleep(0.15)
    out = out[-bars:]
    rows = list(reversed(out))
    data = {
        "ts": [int(r[0]) for r in rows],
        "o": [float(r[1]) for r in rows],
        "h": [float(r[2]) for r in rows],
        "l": [float(r[3]) for r in rows],
        "c": [float(r[4]) for r in rows],
        "v": [float(r[5]) for r in rows],
    }
    try:
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump({"ts": now(), "data": data}, f)
    except Exception:
        pass
    return data


# ---------------- индикаторы (чистый Python) ----------------
def rsi_series(c, n=14):
    out = [None] * len(c)
    up = dn = 0.0
    for i in range(1, len(c)):
        ch = c[i] - c[i - 1]
        up = (up * (n - 1) + max(ch, 0.0)) / n
        dn = (dn * (n - 1) + max(-ch, 0.0)) / n
        out[i] = 100.0 if dn == 0 else 100.0 - 100.0 / (1.0 + up / dn)
    return out

def cci_series(h, l, c, n=20):
    tp = [(h[i] + l[i] + c[i]) / 3.0 for i in range(len(c))]
    out = [None] * len(c)
    for i in range(n - 1, len(c)):
        b = tp[i - n + 1:i + 1]
        m = sum(b) / n
        md = sum(abs(x - m) for x in b) / n
        out[i] = 0.0 if md == 0 else (tp[i] - m) / (0.015 * md)
    return out

def atr_series(h, l, c, n=14):
    out = [None] * len(c)
    if len(c) <= n:
        return out
    tr = []
    for i in range(1, len(c)):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    for i in range(n, len(c)):
        out[i] = sum(tr[i - n:i]) / n
    return out

def ema_series(vals, n):
    out = [None] * len(vals)
    k = 2.0 / (n + 1)
    e = vals[0]
    for i, v in enumerate(vals):
        e = v * k + e * (1 - k)
        out[i] = e
    return out

def sma_series(vals, n):
    out = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


# ---------------- пивоты и уровни ----------------
def pivots(c, k=PIVOT_K):
    lows, highs = [], []
    for i in range(k, len(c) - k):
        w = c[i - k:i + k + 1]
        if c[i] == min(w):
            lows.append(i)
        if c[i] == max(w):
            highs.append(i)
    return lows, highs

def build_clusters(prices, tol=CLUSTER_TOL):
    cls = []
    for p in sorted(prices):
        if cls and abs(p - cls[-1]["mid"]) / p < tol:
            cls[-1]["vals"].append(p)
            cls[-1]["mid"] = sum(cls[-1]["vals"]) / len(cls[-1]["vals"])
        else:
            cls.append({"vals": [p], "mid": p})
    out = []
    for x in cls:
        if len(x["vals"]) >= MIN_TOUCH:
            out.append({"lo": min(x["vals"]), "hi": max(x["vals"]), "touch": len(x["vals"])})
    return out

def nearest_level(price, clusters):
    best = None
    for x in clusters:
        inside = x["lo"] <= price <= x["hi"]
        d = 0.0 if inside else min(abs(price - x["lo"]), abs(price - x["hi"])) / price
        if d <= LEVEL_TOL:
            if best is None or d < best["d"]:
                best = {"d": d, "cl": x, "inside": inside}
    return best


# ---------------- детекция паттернов ----------------
def find_states(c, rsi, cci, av, vv, lows, highs, sup_clusters, res_clusters):
    """Возвращает (signals, forming). signals — полные сетапы, forming — недосборные."""
    n = len(c)
    signals, forming = [], []

    def scan(px, side):
        pl = [i for i in px if rsi[i] is not None and av[i] is not None and
              (rsi[i] < RSI_LO if side == "long" else rsi[i] > RSI_HI)]
        for a in range(1, len(pl)):
            i2, i1 = pl[a], pl[a - 1]
            if i2 - i1 > OKNO_CH:
                continue
            if side == "long":
                ext_ok = c[i2] < c[i1]          # LL
                rsi_ok = rsi[i2] > rsi[i1]      # HL
                clusters = sup_clusters
            else:
                ext_ok = c[i2] > c[i1]          # HH
                rsi_ok = rsi[i2] < rsi[i1]      # LH
                clusters = res_clusters
            if not (ext_ok and rsi_ok):
                continue
            cci_ok = (cci[i2] is not None and cci[i1] is not None and
                      (cci[i2] > cci[i1] if side == "long" else cci[i2] < cci[i1]))
            vol_ok = (av[i2] is not None and vv[i2] >= VOL_K * av[i2])
            entry_i = i2 + PIVOT_K
            confirmed = entry_i <= n - 1
            fresh = confirmed and (n - 1 - entry_i) <= FRESH_BARS
            lv = nearest_level(c[i2], clusters)
            rec = {"side": side, "i1": i1, "i2": i2, "entry_i": entry_i,
                   "confirmed": confirmed, "cci_ok": cci_ok, "vol_ok": vol_ok,
                   "level": lv, "near": lv is not None}
            if confirmed and fresh and cci_ok and vol_ok and lv is not None:
                signals.append(rec)
            elif lv is not None and (not confirmed or (fresh and (not cci_ok or not vol_ok))):
                forming.append(rec)

    scan(lows, "long")
    scan(highs, "short")
    return signals, forming


# ---------------- историческая справка ----------------
def history_stats(data, side):
    """Находит в истории аналогичные сетапы и моделирует исходы. Возвращает строку-справку."""
    c = data["c"]; h = data["h"]; l = data["l"]; v = data["v"]; ts = data["ts"]
    n = len(c)
    if n < 300:
        return None
    rsi = rsi_series(c)
    cci = cci_series(h, l, c)
    av = sma_series(v, 100)
    atr = atr_series(h, l, c)
    lows, highs = pivots(c, PIVOT_K)
    px = lows if side == "long" else highs
    zone_ok = (lambda x: x < RSI_LO) if side == "long" else (lambda x: x > RSI_HI)
    pl = [i for i in px if rsi[i] is not None and av[i] is not None and zone_ok(rsi[i])]
    results = []
    for a in range(1, len(pl)):
        i2, i1 = pl[a], pl[a - 1]
        if i2 - i1 > OKNO_CH:
            continue
        if side == "long":
            if not (c[i2] < c[i1] and rsi[i2] > rsi[i1]):
                continue
            cci_ok = (cci[i2] is not None and cci[i1] is not None and cci[i2] > cci[i1])
        else:
            if not (c[i2] > c[i1] and rsi[i2] < rsi[i1]):
                continue
            cci_ok = (cci[i2] is not None and cci[i1] is not None and cci[i2] < cci[i1])
        if not cci_ok:
            continue
        if av[i2] is None or v[i2] < VOL_K * av[i2]:
            continue
        entry_i = i2 + PIVOT_K
        if entry_i >= n:
            continue
        entry = c[entry_i]
        if side == "long":
            stop = min(l[i1], l[i2]) - STOP_BUF_ATR * (atr[entry_i] or 0)
            risk = entry - stop
            if risk <= 0:
                continue
            take = entry + TAKE_R["long"] * risk
        else:
            stop = max(h[i1], h[i2]) + STOP_BUF_ATR * (atr[entry_i] or 0)
            risk = stop - entry
            if risk <= 0:
                continue
            take = entry - TAKE_R["short"] * risk
        is_long = side == "long"
        outcome = None
        for j in range(entry_i + 1, min(n, entry_i + MAX_BARS_TO_EXIT)):
            if is_long:
                if l[j] <= stop:
                    outcome = (-1.0, "стоп", j); break
                if h[j] >= take:
                    outcome = (TAKE_R["long"], "тейк", j); break
            else:
                if h[j] >= stop:
                    outcome = (-1.0, "стоп", j); break
                if l[j] <= take:
                    outcome = (TAKE_R["short"], "тейк", j); break
        if outcome is None:
            if n - 1 > entry_i:
                pnl = (c[-1] - entry) / risk if is_long else (entry - c[-1]) / risk
                outcome = (round(pnl, 2), "открыт на конце истории", entry_i)
            else:
                continue
        results.append({"t": ts[entry_i], "entry": entry, "out": outcome})
    if not results:
        return ("История за год: аналогичных сетапов не найдено (этот сигнал редкий — "
                "к относительной новизне относись внимательнее).")
    wins = [r for r in results if r["out"][0] > 0]
    losses = [r for r in results if r["out"][1] == "стоп"]
    avg = sum(r["out"][0] for r in results) / len(results)
    last = results[-1]
    dt = fmt_ts(last["t"])
    lines = [f"История за год ({n} ч-баров): аналогичных сетапов {len(results)} | "
             f"тейк {len(wins)} / стоп {len(losses)} | средний {avg:+.2f}R",
             f"Последний пример: {dt} {side.upper()} вход {fnum(last['entry'])} → "
             f"{last['out'][1]} ({last['out'][0]:+.2f}R)"]
    return "\n".join(lines)


def check_15m(inst, side):
    """Проверка 15м-подтверждения: тот же тип сетапа (двойной экстремум + RSI-дивергенция)
    за последние 2 часа на 15м. Возвращает текст статуса."""
    try:
        d = okx_candles(inst, bar="15m", limit=200)
    except Exception as e:
        return "15м-подтверждение: НЕ ОПРЕДЕЛЕНО (нет данных)"
    rows = list(reversed(d))
    c = [float(r[4]) for r in rows]
    h = [float(r[2]) for r in rows]
    l = [float(r[3]) for r in rows]
    ts = [int(r[0]) for r in rows]
    n = len(c)
    if n < 60:
        return "15м-подтверждение: НЕ ОПРЕДЕЛЕНО (мало данных)"
    rsi15 = rsi_series(c)
    cci15 = cci_series(h, l, c)
    lows, highs = pivots(c, 3)
    px = lows if side == "long" else highs
    zone_ok = (lambda x: x < 40.0) if side == "long" else (lambda x: x > 60.0)
    found = None
    for a in range(len(px) - 1, 0, -1):
        i2, i1 = px[a], px[a - 1]
        if i2 - i1 > 16:          # окно 4 часа на 15м
            continue
        if rsi15[i1] is None or rsi15[i2] is None:
            continue
        if not zone_ok(rsi15[i1]):
            continue
        if side == "long":
            if not (c[i2] < c[i1] and rsi15[i2] > rsi15[i1]):
                continue
        else:
            if not (c[i2] > c[i1] and rsi15[i2] < rsi15[i1]):
                continue
        if n - 1 - i2 <= 8:        # свежесть: экстремум не старше 2 часов
            found = (i1, i2)
            break
    if found:
        i1, i2 = found
        if side == "long":
            trend = "растёт" if (rsi15[-1] is not None and rsi15[-1] > rsi15[i2]) else "стоит/затухает"
        else:
            trend = "падает" if (rsi15[-1] is not None and rsi15[-1] < rsi15[i2]) else "стоит/затухает"
        kind = "минимум" if side == "long" else "вершина"
        return (f"15м-подтверждение: ЕСТЬ — двойной {kind} {fnum(c[i1])}→{fnum(c[i2])} "
                f"({fmt_ts(ts[i2])}), RSI 15м {rsi15[i1]:.1f}→{rsi15[i2]:.1f}, сейчас {rsi15[-1]:.1f} ({trend})")
    return "15м-подтверждение: НЕТ (за последние 2ч аналогичного сетапа на 15м не видно)"

# ---------------- сообщения ----------------
def msg_observation(pair, price, lv, rsi_now, cci_now, ext_txt, side_hint):
    cl = lv["cl"]
    typ = "ПОДДЕРЖКА" if side_hint == "long" else "СОПРОТИВЛЕНИЕ"
    if side_hint == "long":
        zone_hint = (f"RSI {rsi_now:.1f} — в зоне перепроданности (<{RSI_LO:.0f}), подход для лонг-сетапа"
                     if rsi_now is not None and rsi_now < RSI_LO else
                     f"RSI {rsi_now:.1f} — вне зоны (ждём <{RSI_LO:.0f} для лонга)")
    else:
        zone_hint = (f"RSI {rsi_now:.1f} — в зоне перекупленности (>{RSI_HI:.0f}), подход для шорт-сетапа"
                     if rsi_now is not None and rsi_now > RSI_HI else
                     f"RSI {rsi_now:.1f} — вне зоны (ждём >{RSI_HI:.0f} для шорта)")
    cci_txt = f"{cci_now:+.0f}" if cci_now is not None else "—"
    return (f"[НАБЛЮДЕНИЕ] {pair} 1ч — цена у уровня\n"
            f"Цена: {fnum(price)}\n"
            f"Уровень ({typ}): {fnum(cl['lo'])}–{fnum(cl['hi'])} ({cl['touch']} касаний)\n"
            f"RSI 1ч: {zone_hint}\n"
            f"CCI 1ч: {cci_txt}\n"
            f"{ext_txt}\n"
            f"Следю за дивергенцией RSI + CCI + объёмом. При сборке сетапа пришлю сигнал.")

def msg_forming(pair, rec, c, rsi, cci, vv, av, ts):
    i1, i2 = rec["i1"], rec["i2"]
    side = rec["side"]
    dirn = "LONG" if side == "long" else "SHORT"
    e1, e2 = c[i1], c[i2]
    ext1 = "лоу" if side == "long" else "хай"
    ext2 = "новый лоу" if side == "long" else "новый хай"
    rsi1, rsi2 = rsi[i1], rsi[i2]
    cci1, cci2 = cci[i1], cci[i2]
    missing = []
    if not rec["confirmed"]:
        missing.append("подтверждение пивота (ждём закрытия 3 баров)")
    if not rec["cci_ok"]:
        missing.append("подтверждение CCI (рост/падение)")
    if not rec["vol_ok"]:
        v_ratio = f"{vv[i2]/av[i2]:.2f}x" if av[i2] else "—"
        missing.append(f"объём (сейчас {v_ratio}, нужно ≥{VOL_K:.2f}x среднего)")
    why = "; ".join(missing) if missing else "подтверждение свежести"
    cci1_txt = f"{cci1:+.0f}" if cci1 is not None else "—"
    cci2_txt = f"{cci2:+.0f}" if cci2 is not None else "—"
    return (f"[ФОРМИРУЕТСЯ] {pair} 1ч — {dirn}-сетап (пока НЕ подтверждён)\n"
            f"{ext1.capitalize()}: {fnum(e1)} ({fmt_ts(ts[i1])}) → {ext2} {fnum(e2)} ({fmt_ts(ts[i2])})\n"
            f"RSI: {rsi1:.1f} → {rsi2:.1f} ({'HL, растёт' if side=='long' else 'LH, падает'}) — дивергенция RSI есть\n"
            f"CCI: {cci1_txt} → {cci2_txt}\n"
            f"Не хватает: {why}\n"
            f"Как только сошлётся — пришлю полный сигнал (вход/стоп/тейк).")

def msg_signal(pair, rec, data_full, ind, inst=""):
    c = data_full["c"]; ts = data_full["ts"]
    i1, i2, entry_i = rec["i1"], rec["i2"], rec["entry_i"]
    side = rec["side"]
    dirn = "ЛОНГ" if side == "long" else "ШОРТ"
    price_now = c[-1]
    atr = ind["atr"]
    if side == "long":
        stop = min(data_full["l"][i1], data_full["l"][i2]) - STOP_BUF_ATR * (atr[entry_i] or 0)
        risk = price_now - stop
        take = price_now + TAKE_R["long"] * risk if risk > 0 else None
        e1, e2 = data_full["l"][i1], data_full["l"][i2]
        extn = "лоу"
    else:
        stop = max(data_full["h"][i1], data_full["h"][i2]) + STOP_BUF_ATR * (atr[entry_i] or 0)
        risk = stop - price_now
        take = price_now - TAKE_R["short"] * risk if risk > 0 else None
        e1, e2 = data_full["h"][i1], data_full["h"][i2]
        extn = "хай"
    rsi1, rsi2 = ind["rsi"][i1], ind["rsi"][i2]
    cci1, cci2 = ind["cci"][i1], ind["cci"][i2]
    vol_ratio = f"{data_full['v'][i2]/ind['av'][i2]:.2f}x" if ind["av"][i2] else "—"
    lv = rec["level"]
    cl = lv["cl"] if lv else None
    hist = history_stats(data_full, side)
    lines = [f"[СИГНАЛ] {pair} 1ч — {dirn}",
             f"Вход (текущая цена): {fnum(price_now)}"]
    if take is not None:
        lines.append(f"Стоп: {fnum(stop)} (за {extn} выноса {fnum(e2)}, −0.25 ATR)")
        lines.append(f"Тейк: ~{TAKE_R[side]:.0f}R = {fnum(take)} | EMA20 1ч: {fnum(ind['ema20'][-1])} (альтернатива)")
    else:
        lines.append(f"Стоп: {fnum(stop)} (за {extn} выноса {fnum(e2)}, −0.25 ATR)")
    lines.append("Что увидел:")
    lines.append(f"• {extn.capitalize()}: {fnum(e1)} ({fmt_ts(ts[i1])}) → {fnum(e2)} ({fmt_ts(ts[i2])}) — "
                 f"{'новый лоу' if side=='long' else 'новый хай'}")
    lines.append(f"• RSI: {rsi1:.1f} → {rsi2:.1f} ({'HL' if side=='long' else 'LH'}) — дивергенция RSI ок")
    lines.append(f"• CCI: {cci1:+.0f} → {cci2:+.0f} — {'подтверждает' if rec['cci_ok'] else 'НЕ подтверждает'}")
    lines.append(f"• Объём: {vol_ratio} среднего — {'ок' if rec['vol_ok'] else 'слабый'}")
    if inst:
        m15 = check_15m(inst, side)
        lines.append("• " + m15)
        if side == "short" and "ЕСТЬ" not in m15:
            lines.append("⚠ По бэктесту шорт без 15м-подтверждения не торговать (жди ретест или пропусти).")
    if cl:
        typ = "поддержки" if side == "long" else "сопротивления"
        lines.append(f"• Экстремум у уровня {typ} {fnum(cl['lo'])}–{fnum(cl['hi'])} ({cl['touch']} касаний)")
    if hist:
        lines.append(hist)
    return "\n".join(lines)


# ---------------- основной скан ----------------
def scan_once(verbose=False):
    st = load_state()
    changed = False
    for pair in PAIRS:
        inst = pair + "-USDT-SWAP"
        try:
            d = fetch_recent(inst, 300)
        except Exception as e:
            log(f"!! {pair}: не удалось получить данные: {repr(e)}")
            continue
        c, h, l, v, ts = d["c"], d["h"], d["l"], d["v"], d["ts"]
        n = len(c)
        if n < 120:
            log(f"!! {pair}: мало данных ({n})")
            continue
        rsi = rsi_series(c)
        cci = cci_series(h, l, c)
        atr = atr_series(h, l, c)
        av = sma_series(v, 100)
        ema20 = ema_series(c, 20)
        ind = {"rsi": rsi, "cci": cci, "atr": atr, "av": av, "ema20": ema20}
        lows, highs = pivots(c)
        sup_clusters = build_clusters([l[i] for i in lows])
        res_clusters = build_clusters([h[i] for i in highs])
        price = c[-1]
        st.setdefault(pair, {"near": {}, "forming": {}, "signals": {}})
        pstate = st[pair]

        # --- Фаза 1: наблюдение у уровня ---
        for side_hint, clusters in (("long", sup_clusters), ("short", res_clusters)):
            lv = nearest_level(price, clusters)
            if lv is None:
                # ушли из зоны — чистим ключи этого типа
                for key in [k for k in list(pstate["near"].keys()) if k.startswith(side_hint + ":")]:
                    del pstate["near"][key]
                    changed = True
                continue
            cl = lv["cl"]
            key = (side_hint + ":" + f"{cl['lo']:.6g}-{cl['hi']:.6g}")
            if side_hint == "long":
                ext_now = min(l[-24:])
                ext_name, cmp_new, cmp_old = "лоу", ext_now, pstate["near"].get(key, {}).get("ext")
                zone_hint = "RSI %s — %s" % (
                    f"{rsi[-1]:.1f}",
                    ("в зоне перепроданности (<38) — подход для лонг-сетапа" if rsi[-1] < RSI_LO
                     else f"вне зоны (нужно <{RSI_LO:.0f})"))
            else:
                ext_now = max(h[-24:])
                ext_name, cmp_new, cmp_old = "хай", ext_now, pstate["near"].get(key, {}).get("ext")
                zone_hint = "RSI %s — %s" % (
                    f"{rsi[-1]:.1f}",
                    ("в зоне перекупленности (>62) — подход для шорт-сетапа" if rsi[-1] > RSI_HI
                     else f"вне зоны (нужно >{RSI_HI:.0f})"))
            ext_txt = f"Последний {ext_name} (24ч): {fnum(ext_now)}"
            if cmp_old is not None and ((side_hint == "long" and ext_now < cmp_old) or
                                        (side_hint == "short" and ext_now > cmp_old)):
                ext_txt += f" (обновлён, было {fnum(cmp_old)})"
            rec_prev = pstate["near"].get(key)
            allow = False
            if rec_prev is None:
                allow = True
            else:
                age_h = (now() - rec_prev.get("sent", 0)) / 3600.0
                ext_new = ((side_hint == "long" and ext_now < rec_prev.get("ext", 1e18)) or
                           (side_hint == "short" and ext_now > rec_prev.get("ext", -1e18)))
                if (ext_new and age_h >= EXT_UPDATE_H) or age_h >= OBS_REPEAT_H:
                    allow = True
            if allow:
                txt = msg_observation(pair, price, lv, rsi[-1], cci[-1], ext_txt, side_hint)
                log(txt.replace("\n", " | "))
                tg_send(txt)
                pstate["near"][key] = {"sent": now(), "ext": ext_now}
                changed = True

        # --- Фазы 2-3: формирующиеся и полные сигналы ---
        signals, forming = find_states(c, rsi, cci, av, v, lows, highs, sup_clusters, res_clusters)
        for rec in forming:
            key = f'{rec["side"]}:{ts[rec["i2"]]}'
            prev = pstate["forming"].get(key)
            if prev is None or (now() - prev) / 3600.0 >= FORMING_REPEAT_H:
                txt = msg_forming(pair, rec, c, rsi, cci, v, av, ts)
                log(txt.replace("\n", " | "))
                tg_send(txt)
                pstate["forming"][key] = now()
                changed = True
        # чистим старые forming (старше 3 суток)
        for key in list(pstate["forming"].keys()):
            if now() - pstate["forming"][key] > 3 * 86400:
                del pstate["forming"][key]
                changed = True
        for rec in signals:
            key = f'{rec["side"]}:{ts[rec["i2"]]}'
            if key in pstate["signals"]:
                continue
            try:
                txt = msg_signal(pair, rec, d, ind, inst)
                log(txt.replace("\n", " | "))
                tg_send(txt)
            except Exception as e:
                log(f"!! {pair}: ошибка построения сигнала: {repr(e)}")
            pstate["signals"][key] = now()
            changed = True
    if changed:
        save_state(st)
    return st


def main():
    args = sys.argv[1:]
    loop = "--loop" in args
    test = "--test" in args
    log("Старт сканера v2" + (" (--loop)" if loop else "") + (" (--test)" if test else ""))
    while True:
        try:
            scan_once(verbose=test)
        except Exception as e:
            log("!! Ошибка скана: " + repr(e))
        if not loop:
            break
        time.sleep(SCAN_INTERVAL)

if __name__ == "__main__":
    main()
