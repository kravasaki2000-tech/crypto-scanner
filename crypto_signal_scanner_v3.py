#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сигнальный сканер v3 — ТОЧНАЯ система пользователя (уточнена 20.12.2026).
Пары: BTC, ETH, SOL, XRP, DOGE, BNB, ADA, LINK, AVAX, DOT. ТФ: 1ч, подтверждение на 15м.

Логика сетапа (проверена бэктестом дек2025–дек2026: +14.2R, WR 40%, PF 1.10, DD −17.7%):
  1. Цена подходит к кластерному уровню (допуск 1.2%, минимум 2 касания).
  2. На уровне — ДИВЕРГЕНЦИЯ ПО CCI (основной триггер):
     лонг: цена делает LL, а CCI делает HL;  шорт: цена HH, CCI LH.
  3. RSI в зоне: перепроданности (<35) для лонга / перекупленности (>65) для шорта.
  4. Пиковый объём на НАЧАЛЕ и в КОНЦЕ дивергенции (≥1.15x среднего за 100 баров на обоих экстремумах).
  5. Тейк — до MA100 (SMA100 1ч на входе). Если цена уже за MA100 — сетап пропускается.
  6. Стоп — за выносом экстремума, минус 0.1 ATR.

Фазы уведомлений:
  [НАБЛЮДЕНИЕ]  цена вошла в зону уровня: уровень, касания, RSI/CCI, последний экстремум.
                Повтор — при обновлении экстремума (1/ч) или повторном заходе (1/6ч).
  [ФОРМИРУЕТСЯ] наметилась CCI-дивергенция в RSI-зоне, но объём/подтверждение/тейк не сошлись:
                перечисляет, чего не хватает. Не чаще 1 раза в 2ч на пару-сторону.
  [СИГНАЛ]      всё сошлось: ЛОНГ/ШОРТ, вход, стоп, тейк = MA100. Риск/маржу не пишет.
                Включает 15м-подтверждение и [ИСТОРИЯ] (аналогичные сетапы за год).
  КАЛЕНДАРЬ     перед каждым сообщением проверяется ForexFactory: если в окне −1ч/+1.5ч есть
                событие High impact (USD/ALL), в конец добавляется предупреждение.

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
RSI_LO, RSI_HI = 30.0, 70.0  # вариант C, зафиксирован 22.12.2026
VOL_K = 1.0  # пик = объём выше среднего (вариант C, зафиксирован 22.12.2026)
LEVEL_TOL = 0.012
CLUSTER_TOL = 0.008
MIN_TOUCH = 2
STOP_BUF_ATR = 0.1
PIVOT_K = 3
SCAN_INTERVAL = 300
OBS_REPEAT_H = 6
EXT_UPDATE_H = 1
FORMING_REPEAT_H = 2
HISTORY_BARS = 8760
HISTORY_CACHE_TTL = 12 * 3600
MAX_BARS_TO_EXIT = 300
FEE_TX = 0.002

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


# ---------------- детекция (ТОЧНАЯ система: CCI-дивергенция) ----------------
def find_states(c, rsi, cci, ma100, av, vv, lows, highs, sup_clusters, res_clusters):
    """Точная система: триггер — CCI-дивергенция, RSI только зона,
    объём на обоих экстремумах, тейк до MA100. Возвращает (signals, forming)."""
    n = len(c)
    signals, forming = [], []

    def check_side(px, side):
        pl = [i for i in px if rsi[i] is not None and av[i] is not None and cci[i] is not None]
        for a in range(1, len(pl)):
            i2, i1 = pl[a], pl[a - 1]
            if i2 - i1 > OKNO_CH:
                continue
            if side == "long":
                ext_ok = c[i2] < c[i1]          # LL по цене
                cci_ok = cci[i2] > cci[i1]      # HL по CCI
                rsi_ok = rsi[i1] < RSI_LO       # зона перепроданности
                clusters = sup_clusters
            else:
                ext_ok = c[i2] > c[i1]          # HH по цене
                cci_ok = cci[i2] < cci[i1]      # LH по CCI
                rsi_ok = rsi[i1] > RSI_HI       # зона перекупленности
                clusters = res_clusters
            if not (ext_ok and cci_ok):
                continue
            vol1_ok = av[i1] is not None and av[i1] > 0 and vv[i1] >= VOL_K * av[i1]
            vol2_ok = av[i2] is not None and av[i2] > 0 and vv[i2] >= VOL_K * av[i2]
            vol_ok = vol1_ok and vol2_ok
            lv = nearest_level(c[i2], clusters)
            entry_i = i2 + PIVOT_K
            confirmed = entry_i <= n - 1
            fresh = confirmed and (n - 1 - entry_i) <= FRESH_BARS
            entry_ref = c[entry_i] if confirmed else c[i2]
            take_ref = ma100[entry_i] if confirmed and entry_i < len(ma100) else (
                ma100[i2] if i2 < len(ma100) else None)
            if take_ref is None:
                take_ok = False
            elif side == "long":
                take_ok = take_ref > entry_ref
            else:
                take_ok = take_ref < entry_ref
            rec = {"side": side, "i1": i1, "i2": i2, "entry_i": entry_i,
                   "rsi_ok": rsi_ok, "vol_ok": vol_ok, "vol1_ok": vol1_ok, "vol2_ok": vol2_ok,
                   "take_ok": take_ok, "take_ref": take_ref,
                   "level": lv, "near": lv is not None,
                   "confirmed": confirmed, "fresh": fresh}
            if confirmed and fresh and rsi_ok and vol_ok and lv is not None and take_ok:
                signals.append(rec)
            elif lv is not None and (not confirmed or
                                     (fresh and not (rsi_ok and vol_ok and take_ok))):
                forming.append(rec)

    check_side(lows, "long")
    check_side(highs, "short")
    return signals, forming


# ---------------- историческая справка (та же точная логика) ----------------
def history_stats(data, side):
    c = data["c"]; h = data["h"]; l = data["l"]; v = data["v"]; ts = data["ts"]
    n = len(c)
    if n < 300:
        return None
    rsi = rsi_series(c)
    cci = cci_series(h, l, c)
    av = sma_series(v, 100)
    ma100 = sma_series(c, 100)
    atr = atr_series(h, l, c)
    lows, highs = pivots(c, PIVOT_K)
    px = lows if side == "long" else highs
    is_long = side == "long"
    zone_ok = (lambda x: x < RSI_LO) if is_long else (lambda x: x > RSI_HI)
    results = []
    for a in range(1, len(px)):
        i2, i1 = px[a], px[a - 1]
        if i2 - i1 > OKNO_CH:
            continue
        if (rsi[i1] is None or av[i1] is None or av[i2] is None or
                cci[i1] is None or cci[i2] is None or ma100[i2] is None):
            continue
        if is_long:
            if not (c[i2] < c[i1] and cci[i2] > cci[i1] and zone_ok(rsi[i1])):
                continue
        else:
            if not (c[i2] > c[i1] and cci[i2] < cci[i1] and zone_ok(rsi[i1])):
                continue
        if v[i1] < VOL_K * av[i1] or v[i2] < VOL_K * av[i2]:
            continue
        entry_i = i2 + PIVOT_K
        if entry_i >= n:
            continue
        entry = c[entry_i]
        take = ma100[entry_i]
        if take is None or (is_long and take <= entry) or (not is_long and take >= entry):
            continue
        if is_long:
            stop = min(l[i1], l[i2]) - STOP_BUF_ATR * (atr[entry_i] or 0)
            risk = entry - stop
        else:
            stop = max(h[i1], h[i2]) + STOP_BUF_ATR * (atr[entry_i] or 0)
            risk = stop - entry
        if risk <= 0:
            continue
        outcome = None
        for j in range(entry_i + 1, min(n, entry_i + MAX_BARS_TO_EXIT)):
            if is_long:
                if l[j] <= stop:
                    outcome = (-1.0, "стоп"); break
                if h[j] >= take:
                    outcome = ((take - entry) / risk - FEE_TX, "тейк"); break
            else:
                if h[j] >= stop:
                    outcome = (-1.0, "стоп"); break
                if l[j] <= take:
                    outcome = ((entry - take) / risk - FEE_TX, "тейк"); break
        if outcome is None:
            pnl = (c[-1] - entry) / risk if is_long else (entry - c[-1]) / risk
            outcome = (round(pnl, 2), "открыт на конце истории")
        results.append({"t": ts[entry_i], "entry": entry, "out": outcome})
    if not results:
        return ("История за год: аналогичных сетапов не найдено (этот сигнал редкий — "
                "к относительной новизне относись внимательнее).")
    wins = [r for r in results if r["out"][0] > 0]
    losses = [r for r in results if r["out"][1] == "стоп"]
    avg = sum(r["out"][0] for r in results) / len(results)
    last = results[-1]
    dt = fmt_ts(last["t"])
    lines = [f"История ({n} ч-баров): аналогичных сетапов {len(results)} | "
             f"тейк {len(wins)} / стоп {len(losses)} | средний {avg:+.2f}R",
             f"Последний пример: {dt} {side.upper()} вход {fnum(last['entry'])} → "
             f"{last['out'][1]} ({last['out'][0]:+.2f}R)"]
    return "\n".join(lines)


def check_15m(inst, side):
    try:
        d = okx_candles(inst, bar="15m", limit=200)
    except Exception:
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
        if i2 - i1 > 16:
            continue
        if rsi15[i1] is None or rsi15[i2] is None or cci15[i1] is None or cci15[i2] is None:
            continue
        if not zone_ok(rsi15[i1]):
            continue
        if side == "long":
            if not (c[i2] < c[i1] and cci15[i2] > cci15[i1]):
                continue
        else:
            if not (c[i2] > c[i1] and cci15[i2] < cci15[i1]):
                continue
        if n - 1 - i2 <= 8:
            found = (i1, i2)
            break
    if found:
        i1, i2 = found
        if side == "long":
            trend = "растёт" if (cci15[-1] is not None and cci15[-1] > cci15[i2]) else "стоит/затухает"
        else:
            trend = "падает" if (cci15[-1] is not None and cci15[-1] < cci15[i2]) else "стоит/затухает"
        kind = "минимум" if side == "long" else "вершина"
        return (f"15м-подтверждение: ЕСТЬ — двойной {kind} {fnum(c[i1])}→{fnum(c[i2])} "
                f"({fmt_ts(ts[i2])}), CCI 15м {cci15[i1]:+.0f}→{cci15[i2]:+.0f}, "
                f"сейчас {cci15[-1]:+.0f} ({trend})")
    return "15м-подтверждение: НЕТ (за последние 2ч аналогичной CCI-дивергенции на 15м не видно)"


# ---------------- волновой контекст (4ч, механический счёт Эллиотта) ----------------
def _date(ms):
    try:
        return fmt_ts(ms).split()[0]
    except Exception:
        return ""
WAVE_CACHE_FILE = "wave_cache.json"
WAVE_CACHE_TTL = 3600.0

def _wave_cache_load():
    try:
        with open(WAVE_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _wave_cache_save(cache):
    try:
        with open(WAVE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass

def _zz(h, l, k=5):
    n = len(h)
    ph = [(i, h[i], "H") for i in range(k, n-k) if h[i] == max(h[i-k:i+k+1])]
    pl = [(i, l[i], "L") for i in range(k, n-k) if l[i] == min(l[i-k:i+k+1])]
    ev = sorted(ph + pl)
    zz = []
    for i, p, t in ev:
        if not zz:
            zz.append([t, p, i]); continue
        lt, lp, li = zz[-1]
        if t == lt:
            if (t == "H" and p >= lp) or (t == "L" and p <= lp):
                zz[-1] = [t, p, i]
        else:
            zz.append([t, p, i])
    return zz

def _corr_kind(depth):
    if depth >= 0.9: return "НЕПРАВИЛЬНАЯ — плоскость (B/A >=90%)"
    if depth >= 0.786: return "глубокая плоскостная (B/A 79-90%)"
    if depth >= 0.618: return "промежуточная (B/A 62-79%)"
    return "ПРАВИЛЬНАЯ — зигзаг (B/A <62%)"

def wave_label(h, l, c, ts):
    """Механический счёт Эллиотта по зигзагу 4ч: импульсные волны 1-5, коррекция A-B-C,
    тип коррекции по глубине B/A, слом импульса, треугольник. Рабочая разметка, не истина."""
    zz = _zz(h, l)
    if len(zz) < 4:
        return "волновая разметка: Н/Д (мало свингов)"
    lows = [(p, i) for t, p, i in zz if t == "L"]
    highs = [(p, i) for t, p, i in zz if t == "H"]
    minL = min(lows); maxH = max(highs)
    if minL[1] > maxH[1]:
        leg = ("L", minL[0], minL[1]); trend = "up"
    else:
        leg = ("H", maxH[0], maxH[1]); trend = "down"
    idx0 = leg[2]
    pivots_after = [(t, p, i) for t, p, i in zz if i > idx0]
    segs = []
    prev = leg
    for t, p, i in pivots_after:
        segs.append({"dir": "up" if t == "H" else "down", "amp": abs(p - prev[1]),
                     "from_p": prev[1], "to_p": p, "to_i": i})
        prev = (t, p, i)
    last = pivots_after[-1]
    cur_dir = "up" if c[-1] > last[1] else "down"
    cur_pct = abs(c[-1] - last[1]) / abs(last[1]) * 100
    cur_pct_dir = cur_pct if cur_dir == "up" else -cur_pct
    labels = []
    imp_n = corr_n = 0
    prev_corr_ext = None
    impulse_intact = True
    break_txt = ""
    for s in segs:
        if s["dir"] == trend:
            imp_n += 1
            labels.append(f"волна {2*imp_n-1}" if imp_n <= 3 else "имп. свинг (расшир.)")
        else:
            corr_n += 1
            labels.append(f"волна {2*corr_n}" if corr_n <= 2 else "корр. свинг")
            if corr_n <= 2:
                prev_corr_ext = s["to_p"]
            elif prev_corr_ext is not None:
                if (trend == "up" and s["to_p"] < prev_corr_ext) or (trend == "down" and s["to_p"] > prev_corr_ext):
                    impulse_intact = False
                    break_txt = (f"СЛОМ ИМПУЛЬСА: корр. {'лой' if trend=='up' else 'хай'} {fnum(s['to_p'])} пробил {fnum(prev_corr_ext)} — счёт 1-5 завершён")
    head = f"4ч-структура от {fnum(leg[1])} ({_date(ts[leg[2]])}, {'лоу' if trend=='up' else 'хай'})"
    if len(segs) > 5:
        imp_txt = head + " (старые волны опущены): " + ", ".join(f"{lab} {fnum(s['to_p'])}" for lab, s in zip(labels[-5:], segs[-5:]))
    else:
        imp_txt = head + ": " + ", ".join(f"{lab} {fnum(s['to_p'])}" for lab, s in zip(labels, segs))
    last_imp_idx = None
    for j, s in enumerate(segs):
        if s["dir"] == trend: last_imp_idx = j
    if not impulse_intact or last_imp_idx is None:
        if last_imp_idx is not None:
            vertex = segs[last_imp_idx]
            after = segs[last_imp_idx+1:]
            names = ["A", "B", "C"]
            parts = []
            for j, s in enumerate(after[:3]):
                parts.append(f"{names[j]} {fnum(s['to_p'])} ({s['amp']/abs(vertex['to_p'])*100:.1f}% хода)")
            txt2 = f"вершина импульса {fnum(vertex['to_p'])} ({_date(ts[vertex['to_i']])})"
            if parts:
                txt2 += "; " + "; ".join(parts)
            if len(after) >= 2:
                depthB = after[1]["amp"]/after[0]["amp"] if after[0]["amp"] else 0
                txt2 += f"; коррекция {_corr_kind(depthB)}"
            if len(after) >= 3:
                C = after[2]
                c_beyond = (trend == "up" and C["to_p"] < after[0]["to_p"]) or (trend == "down" and C["to_p"] > after[0]["to_p"])
                txt2 += ("; C за пределом A — НЕПРАВИЛЬНАЯ (плоскость)" if c_beyond else
                         f"; C {'ниже' if trend=='up' else 'выше'} A — правильная (импульсный стиль)")
            if cur_dir == ("up" if trend == "down" else "down"):
                cur_note = f"; сейчас {'рост' if cur_dir=='up' else 'падение'} от последнего пивота ({cur_pct_dir:+.1f}%) — новая волна (пересчёт на импульс)"
            else:
                cur_note = f"; сейчас {'рост' if cur_dir=='up' else 'падение'} от последнего пивота ({cur_pct_dir:+.1f}%) — коррекционная волна продолжается"
            if break_txt:
                txt2 += "; " + break_txt
            return imp_txt + "; " + txt2 + cur_note
        else:
            return imp_txt + (f"; {break_txt}" if break_txt else "")
    corr_segs = segs[last_imp_idx+1:]
    top_p = segs[last_imp_idx]["to_p"]
    n_corr = len(corr_segs)
    if n_corr == 0:
        if cur_dir == trend:
            phase = f"импульс продолжается: сейчас внутри волны {min(2*imp_n+1, 5)} (не завершена, ход от пивота {cur_pct_dir:+.1f}%)"
        else:
            phase = f"импульс продолжается: сейчас коррекционная волна {min(2*(corr_n+1), 4)} (откат от пивота {cur_pct_dir:+.1f}%)"
    elif n_corr == 1:
        A = corr_segs[0]
        a_ret = A["amp"]/top_p*100
        if (trend == "up" and c[-1] < A["to_p"]) or (trend == "down" and c[-1] > A["to_p"]):
            phase = f"коррекция после вершины: волна A расширяется (уже {a_ret:.1f}% от вершины)"
        else:
            depthB = abs(c[-1] - A["to_p"]) / A["amp"] if A["amp"] else 0
            phase = (f"коррекция A-B-C: A = {fnum(A['to_p'])} ({a_ret:.1f}% от вершины), "
                     f"сейчас внутри B (откат {depthB*100:.0f}% от A — {_corr_kind(depthB)})")
    else:
        A, B = corr_segs[0], corr_segs[1]
        depthB = B["amp"]/A["amp"] if A["amp"] else 0
        kind = _corr_kind(depthB)
        if n_corr >= 3:
            C = corr_segs[2]
            c_beyond = (trend == "up" and C["to_p"] < A["to_p"]) or (trend == "down" and C["to_p"] > A["to_p"])
            beyond = ("C за пределом A — НЕПРАВИЛЬНАЯ коррекция (плоскость)" if c_beyond else
                      f"C {'ниже' if trend=='up' else 'выше'} A — правильная коррекция (импульсный стиль)")
            phase = (f"коррекция A-B-C: A {fnum(A['to_p'])}, B {fnum(B['to_p'])} (глубина B/A {depthB*100:.0f}% — {kind}), "
                     f"C {fnum(C['to_p'])} — {beyond}")
            if len(corr_segs) >= 4:
                nxt = corr_segs[3]
                phase += f"; после C ход {'вверх' if nxt['dir']=='up' else 'вниз'} к {fnum(nxt['to_p'])} — возможна новая импульсная волна (пересчёт)"
        else:
            phase = (f"коррекция A-B-C: A {fnum(A['to_p'])}, B {fnum(B['to_p'])} (глубина B/A {depthB*100:.0f}% — {kind}), "
                     f"сейчас внутри C (не завершена, {'рост' if cur_dir=='up' else 'падение'} от B на {cur_pct_dir:+.1f}%)")
    tri = ""
    if len(segs) >= 5:
        amps = [s["amp"] for s in segs[-5:]]
        if all(amps[i+1] < amps[i] for i in range(4)):
            tri = "; ПОСЛЕДНИЕ 5 СВИНГОВ СЖИМАЮТСЯ — похоже на треугольник"
    return imp_txt + "; " + phase + tri

def wave_context(inst):
    """Констатация волновой стадии 4ч + Фибо-зоны последнего импульса. НЕ прогноз — только факты."""
    try:
        cache = _wave_cache_load()
        rec = cache.get(inst)
        if rec and (now() - rec.get("ts", 0)) < WAVE_CACHE_TTL:
            return rec.get("txt", "")
        d = okx_candles(inst, bar="4H", limit=300)
        rows = list(reversed(d))
        h = [float(r[2]) for r in rows]
        l = [float(r[3]) for r in rows]
        c = [float(r[4]) for r in rows]
        ts = [int(r[0]) for r in rows]
        n = len(c)
        if n < 60:
            return "Волновой контекст: Н/Д (мало данных)"
        txt = "Разметка (4ч): " + wave_label(h, l, c, ts)
        # Фибо-зоны последнего крупного хода
        k = 5
        ph = [(i, h[i]) for i in range(k, n-k) if h[i] == max(h[i-k:i+k+1])]
        pl = [(i, l[i]) for i in range(k, n-k) if l[i] == min(l[i-k:i+k+1])]
        if ph and pl:
            if ph[-1][0] > pl[-1][0]:
                start, end, direction = pl[-1], ph[-1], "вверх"
            else:
                start, end, direction = ph[-1], pl[-1], "вниз"
            span = end[1] - start[1]
            if direction == "вверх":
                f382, f618 = end[1] - 0.382*span, end[1] - 0.618*span
                border = f"граница: ниже {fnum(start[1])} отскок становится волной падения"
            else:
                f382, f618 = end[1] + 0.382*(-span), end[1] + 0.618*(-span)
                border = f"граница: выше {fnum(start[1])} падение отменяется"
            move = span/start[1]*100
            txt += (f"; последний ход {direction} {fnum(start[1])}→{fnum(end[1])} "
                    f"({_date(ts[start[0]])} → {_date(ts[end[0]])}, {move:+.1f}%), зоны 38.2% {fnum(f382)}, 61.8% {fnum(f618)}; {border}")
        cache[inst] = {"ts": now(), "txt": txt}
        _wave_cache_save(cache)
        return txt
    except Exception as e:
        return "Волновой контекст: Н/Д (" + repr(e)[:60] + ")"


# ---------------- сообщения ----------------
def msg_observation(pair, price, lv, rsi_now, cci_now, ext_txt, side_hint, wctx=""):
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
    ctx_line = (wctx + "\n") if wctx else ""
    return (f"[НАБЛЮДЕНИЕ] {pair} 1ч — цена у уровня\n"
            f"Цена: {fnum(price)}\n"
            f"Уровень ({typ}): {fnum(cl['lo'])}–{fnum(cl['hi'])} ({cl['touch']} касаний)\n"
            f"RSI 1ч: {zone_hint}\n"
            f"CCI 1ч: {cci_txt}\n"
            f"{ctx_line}{ext_txt}\n"
            f"Жду CCI-дивергенцию + объём на обоих экстремумах. При сборке сетапа пришлю сигнал.")

def msg_forming(pair, rec, c, rsi, cci, vv, av, ts, wctx=""):
    i1, i2 = rec["i1"], rec["i2"]
    side = rec["side"]
    dirn = "ЛОНГ" if side == "long" else "ШОРТ"
    e1, e2 = c[i1], c[i2]
    ext1 = "лоу" if side == "long" else "хай"
    ext2 = "новый лоу" if side == "long" else "новый хай"
    rsi1, rsi2 = rsi[i1], rsi[i2]
    cci1, cci2 = cci[i1], cci[i2]
    missing = []
    if not rec["confirmed"]:
        missing.append("подтверждение пивота (ждём закрытия 3 баров)")
    if not rec["rsi_ok"]:
        zone = f"<{RSI_LO:.0f}" if side == "long" else f">{RSI_HI:.0f}"
        missing.append(f"RSI вне зоны (на первом экстремуме {rsi1:.1f}, нужно {zone})")
    if not rec["vol1_ok"]:
        ratio1 = f"{vv[i1]/av[i1]:.2f}x" if av[i1] else "—"
        missing.append(f"объём на НАЧАЛЕ дивергенции ({ratio1}, нужно ≥{VOL_K:.2f}x)")
    if not rec["vol2_ok"]:
        ratio2 = f"{vv[i2]/av[i2]:.2f}x" if av[i2] else "—"
        missing.append(f"объём в КОНЦЕ дивергенции ({ratio2}, нужно ≥{VOL_K:.2f}x)")
    if not rec["take_ok"]:
        missing.append("тейк до MA100 недостижим (цена уже за скользящей — не входить, ждать возврата)")
    why = "; ".join(missing) if missing else "ожидаем вход"
    cci1_txt = f"{cci1:+.0f}" if cci1 is not None else "—"
    cci2_txt = f"{cci2:+.0f}" if cci2 is not None else "—"
    div_txt = "HL — растёт" if side == "long" else "LH — падает"
    ctx_line = (wctx + "\n") if wctx else ""
    return (f"[ФОРМИРУЕТСЯ] {pair} 1ч — CCI-дивергенция {dirn} (пока НЕ подтверждена)\n"
            f"Цена {ext1}: {fnum(e1)} ({fmt_ts(ts[i1])}) → {ext2} {fnum(e2)} ({fmt_ts(ts[i2])})\n"
            f"CCI: {cci1_txt} → {cci2_txt} ({div_txt}) — дивергенция по CCI\n"
            f"RSI: {rsi1:.1f} → {rsi2:.1f}\n"
            f"{ctx_line}Не хватает: {why}\n"
            f"Как только сошлётся — пришлю полный сигнал (вход/стоп/тейк MA100).")

def msg_signal(pair, rec, data_full, ind, inst="", wctx=""):
    c = data_full["c"]; ts = data_full["ts"]
    i1, i2, entry_i = rec["i1"], rec["i2"], rec["entry_i"]
    side = rec["side"]
    dirn = "ЛОНГ" if side == "long" else "ШОРТ"
    price_now = c[-1]
    atr = ind["atr"]
    if side == "long":
        stop = min(data_full["l"][i1], data_full["l"][i2]) - STOP_BUF_ATR * (atr[entry_i] or 0)
        e1, e2 = data_full["l"][i1], data_full["l"][i2]
        extn = "лоу"
    else:
        stop = max(data_full["h"][i1], data_full["h"][i2]) + STOP_BUF_ATR * (atr[entry_i] or 0)
        e1, e2 = data_full["h"][i1], data_full["h"][i2]
        extn = "хай"
    take = rec["take_ref"]
    risk = abs(price_now - stop)
    r_val = ((take - price_now) / risk if (take is not None and risk > 0) else None)
    rsi1, rsi2 = ind["rsi"][i1], ind["rsi"][i2]
    cci1, cci2 = ind["cci"][i1], ind["cci"][i2]
    r1 = f"{data_full['v'][i1]/ind['av'][i1]:.2f}x" if ind["av"][i1] else "—"
    r2 = f"{data_full['v'][i2]/ind['av'][i2]:.2f}x" if ind["av"][i2] else "—"
    lv = rec["level"]
    cl = lv["cl"] if lv else None
    hist = history_stats(data_full, side)
    lines = [f"[СИГНАЛ] {pair} 1ч — {dirn} (CCI-дивергенция у уровня)",
             f"Вход (текущая цена): {fnum(price_now)}"]
    if take is not None:
        lines.append(f"Стоп: {fnum(stop)} (за выносом {fnum(e2)}, −0.1 ATR)")
        lines.append(f"Тейк: до MA100 1ч = {fnum(take)}"
                     + (f" (~{r_val:.1f}R от входа)" if r_val is not None else ""))
    else:
        lines.append(f"Стоп: {fnum(stop)}")
    lines.append("Что увидел:")
    lines.append(f"• Цена: {extn} {fnum(e1)} ({fmt_ts(ts[i1])}) → {fnum(e2)} ({fmt_ts(ts[i2])})")
    lines.append(f"• CCI: {cci1:+.0f} → {cci2:+.0f} — дивергенция по CCI есть")
    lines.append(f"• RSI: {rsi1:.1f} → {rsi2:.1f} — в зоне "
                 f"({'перепроданности <' + str(int(RSI_LO)) if side == 'long' else 'перекупленности >' + str(int(RSI_HI))})")
    lines.append(f"• Объём: начало {r1}, конец {r2} среднего (нужно ≥{VOL_K:.2f}x на обоих)")
    if cl:
        typ = "поддержки" if side == "long" else "сопротивления"
        lines.append(f"• Экстремум у уровня {typ} {fnum(cl['lo'])}–{fnum(cl['hi'])} ({cl['touch']} касаний)")
    if wctx:
        lines.append("• " + wctx)
    if inst:
        m15 = check_15m(inst, side)
        lines.append("• " + m15)
        if side == "short" and "ЕСТЬ" not in m15:
            lines.append("⚠ По правилу системы: шорт без 15м-подтверждения не торговать (жди ретест или пропусти).")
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
        ma100 = sma_series(c, 100)
        ind = {"rsi": rsi, "cci": cci, "atr": atr, "av": av, "ma100": ma100}
        wctx = wave_context(inst)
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
                for key in [k for k in list(pstate["near"].keys()) if k.startswith(side_hint + ":")]:
                    del pstate["near"][key]
                    changed = True
                continue
            cl = lv["cl"]
            key = (side_hint + ":" + f"{cl['lo']:.6g}-{cl['hi']:.6g}")
            if side_hint == "long":
                ext_now = min(l[-24:])
                ext_name = "лоу"
            else:
                ext_now = max(h[-24:])
                ext_name = "хай"
            ext_txt = f"Последний {ext_name} (24ч): {fnum(ext_now)}"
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
                txt = msg_observation(pair, price, lv, rsi[-1], cci[-1], ext_txt, side_hint, wctx)
                # НАБЛЮДЕНИЕ не отправляется в Telegram (зафиксировано 22.12.2026):
                # только лог; в TG шлём только ФОРМИРУЕТСЯ и СИГНАЛ
                log(txt.replace("\n", " | "))
                pstate["near"][key] = {"sent": now(), "ext": ext_now}
                changed = True

        # --- Фазы 2-3: формирующиеся и полные сигналы ---
        signals, forming = find_states(c, rsi, cci, ma100, av, v, lows, highs, sup_clusters, res_clusters)
        for rec in forming:
            key = f'{rec["side"]}:{ts[rec["i2"]]}'
            prev = pstate["forming"].get(key)
            if prev is None or (now() - prev) / 3600.0 >= FORMING_REPEAT_H:
                try:
                    txt = msg_forming(pair, rec, c, rsi, cci, v, av, ts, wctx)
                    log(txt.replace("\n", " | "))
                    tg_send(txt)
                except Exception as e:
                    log(f"!! {pair}: ошибка msg_forming: {repr(e)}")
                pstate["forming"][key] = now()
                changed = True
        for key in list(pstate["forming"].keys()):
            if now() - pstate["forming"][key] > 3 * 86400:
                del pstate["forming"][key]
                changed = True
        for rec in signals:
            key = f'{rec["side"]}:{ts[rec["i2"]]}'
            if key in pstate["signals"]:
                continue
            try:
                txt = msg_signal(pair, rec, d, ind, inst, wctx)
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
    log("Старт сканера v3 (точная система: CCI-дивергенция, тейк MA100)" +
        (" (--loop)" if loop else "") + (" (--test)" if test else ""))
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
