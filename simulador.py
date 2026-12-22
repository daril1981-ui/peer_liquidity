"""Simulador en vivo: LP de fin de semana en SPCXx/USDC (Raydium CLMM).
DINERO FICTICIO. No tiene wallet, no firma y no puede mover fondos.
Viernes 17h NY: abre. Cada hora: suma fees. Domingo 18h NY: cierra y resume.
"""
import json, os, sys, time, urllib.parse
from datetime import datetime, timedelta
import backtest as B

POOL = "AHNN6JmvaGG6XUoSg7sEr38gRYDB2jTbUvqXVuqaRHpq"
FEE = 0.008               # comision del pool
WIDTH = 0.01              # rango +/-1%
EMERGENCY = 0.05          # cierre si cae un 5% desde la entrada
SWAP_DEFAULT = 0.002      # si Jupiter no responde
TARGET = 6                # fines de semana normales antes de decidir
# Viernes festivos en la bolsa de EE. UU.: se simulan, pero no cuentan
HOLIDAYS = {"2026-12-25", "2027-01-01", "2027-03-26", "2027-06-18"}
STATE = os.getenv("STATE_FILE") or "simulador_estado.json"


def tg(text):
    print(text, flush=True)
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            B.http(f"https://api.telegram.org/bot{tok}/sendMessage",
                   {"chat_id": chat, "text": text, "disable_web_page_preview": True})
        except Exception:      # sin detalles: la URL lleva el token
            raise RuntimeError("Telegram no acepta el mensaje") from None


def load():
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    return {"cap": B.CAPITAL, "peak": B.CAPITAL, "stopped": False, "open": None, "hist": []}


def save(s):
    with open(STATE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1, ensure_ascii=False)
    os.replace(STATE + ".tmp", STATE)


def window(now):
    """(clave, inicio, fin) del fin de semana al que pertenece o que precede a now."""
    d = datetime.fromtimestamp(now, B.NY)
    fri = d.date() - timedelta((d.weekday() - 4) % 7)
    at = lambda k, h: int(datetime(*(fri + timedelta(k)).timetuple()[:3], h,
                                   tzinfo=B.NY).timestamp())
    return fri.isoformat(), at(0, 17), at(2, 18)


def swap_cost(token, usdc):
    """Coste real por cambio: la mitad de lo que se pierde en ida y vuelta."""
    def q(a, b, n):
        p = urllib.parse.urlencode({"inputMint": a, "outputMint": b,
                                    "amount": n, "slippageBps": 50})
        return int(B.http(f"https://api.jup.ag/swap/v1/quote?{p}")["outAmount"])
    try:
        n = int(usdc * 1e6)
        c = (1 - q(token, B.USDC, q(B.USDC, token, n)) / n) / 2
        if -0.002 < c < 0.05:
            return max(c, 0.0), True
    except Exception as e:
        print("Jupiter no disponible:", type(e).__name__)
    return SWAP_DEFAULT, False


def recent(token):
    q = urllib.parse.urlencode({"aggregate": 1, "limit": 100, "currency": "usd",
                                "token": token})
    r = B.http(f"{B.GT}/networks/solana/pools/{POOL}/ohlcv/hour?{q}")
    return sorted([float(x) for x in c] for c in r["data"]["attributes"]["ohlcv_list"])


def eur(x):
    return f"{x:.2f}".replace(".", ",")


def pct(x):
    return f"{x * 100:+.2f}%".replace(".", ",")


def accrue(o, rows, liq, until):
    """Suma fees de las velas ya cerradas; la primera, solo en su parte abierta."""
    for ts, _, hi, lo, _c, vol in rows:
        if ts + 3600 <= o["last"] or ts + 3600 > until:
            continue
        part = min(1.0, (ts + 3600 - o["last"]) / 3600)
        o["fees"] += (vol * part * B.inside(lo, hi, o["a"], o["b"]) * FEE * B.LP_SHARE
                      * o["L"] / (o["L"] + liq))
        o["last"] = int(ts + 3600)


def close(s, price, swap, live, why):
    o = s["open"]
    x, y = B.amounts(o["L"], price, o["a"], o["b"])
    final = x * price * (1 - swap) + y + o["fees"]
    ret = final / o["cap0"] - 1
    s["hist"].append({"fecha": o["key"], "ret": ret, "neto": final - o["cap0"],
                      "fees": o["fees"], "swap": (o["swap"] + swap) / 2,
                      "swap_real": bool(live and o["live"]),
                      "festivo": o["key"] in HOLIDAYS, "motivo": why})
    s["cap"], s["peak"], s["open"] = final, max(s["peak"], final), None
    s["stopped"] = final <= s["peak"] * (1 - B.MAX_DD)
    n = [h for h in s["hist"] if not h["festivo"]]
    msg = [f"SIMULACIÓN SPCXx · cierre ({why})", "",
           f"Resultado: {eur(final - o['cap0'])} USDC ({pct(ret)})",
           f"Fees: {eur(o['fees'])} USDC", f"Precio: {eur(o['p0'])} → {eur(price)}",
           f"Coste por cambio: {pct(swap)}" + ("" if live else " (supuesto)"),
           f"Capital ficticio: {eur(final)} USDC",
           f"Fines de semana válidos: {len(n)} de {TARGET}"]
    if o["key"] in HOLIDAYS:
        msg.append("Viernes festivo en EE. UU.: no cuenta para la decisión.")
    if s["stopped"]:
        msg += ["", "PARADA TOTAL: se alcanzó la caída máxima. No abrirá más."]
    elif len(n) == TARGET and o["key"] not in HOLIDAYS:
        r = sorted(h["ret"] for h in n)
        ok = (sum(r) > 0 and sum(r[:-1]) > 0 and
              sum(h["swap"] for h in n) / len(n) <= 0.003)
        verdict = "NO PASA" if not ok else "PASA" if all(h["swap_real"] for h in n) \
            else "NO CONCLUYENTE (faltan costes reales de cambio)"
        msg += ["", f"DECISIÓN: {verdict}. "
                f"Media {pct(sum(r) / len(r))}; sin el mejor, "
                f"{pct(sum(r[:-1]) / (len(r) - 1))}."]
    return "\n".join(msg)


def step(s, now):
    """Avanza la simulacion. Devuelve la lista de avisos."""
    key, start, end = window(now)
    o = s["open"]
    if not o and (s["stopped"] or not start <= now < end or s.get("last_key") == key):
        return []
    ps = B.pool_state(POOL)
    p, liq = ps["price"], ps["L"]
    if p <= 0 or liq <= 0:
        raise RuntimeError("Datos del pool incoherentes")
    if not o:
        swap, live = swap_cost(ps["token"], s["cap"] / 2)
        a, b = p / (1 + WIDTH), p * (1 + WIDTH)
        v = s["cap"] * (1 - swap / 2) - B.FIXED
        s["open"] = {"key": key, "p0": p, "a": a, "b": b, "L": v / B.value(1, p, a, b),
                     "cap0": s["cap"], "swap": swap, "live": live, "fees": 0.0,
                     "last": int(now), "end": end, "in": True}
        s["last_key"] = key
        return [f"SIMULACIÓN SPCXx · apertura\n\nPrecio {eur(p)}, rango {eur(a)}-{eur(b)}\n"
                f"Capital ficticio: {eur(s['cap'])} USDC\nCoste por cambio: {pct(swap)}"
                + ("" if live else " (supuesto: Jupiter no respondió)")]
    rows = recent(ps["token"])
    if not rows or abs(rows[-1][4] / p - 1) > 0.10:
        raise RuntimeError("Velas y precio en cadena no coinciden")
    accrue(o, rows, liq, min(now, o["end"]))
    late = now >= o["end"]
    if late or p <= o["p0"] * (1 - EMERGENCY):
        if late and now - o["end"] > 5400:    # ejecucion retrasada: precio de entonces
            prev = [r for r in rows if r[0] + 3600 <= o["end"]]
            p = prev[-1][4] if prev else p
        swap, live = swap_cost(ps["token"], s["cap"] / 2)
        return [close(s, p, swap, live, "fin de semana" if late else "EMERGENCIA -5%")]
    if o["in"] and not o["a"] <= p <= o["b"]:      # un solo aviso por fin de semana
        o["in"] = False
        return ["SIMULACIÓN SPCXx · fuera de rango (único aviso)\n\n"
                f"Precio {eur(p)}, rango {eur(o['a'])}-{eur(o['b'])}. "
                f"Fees hasta ahora: {eur(o['fees'])} USDC"]
    return []


def main():
    s = load()
    if os.getenv("TEST") == "true":
        ps = B.pool_state(POOL)
        c, live = swap_cost(ps["token"], s["cap"] / 2)
        rows = recent(ps["token"])
        tg(f"SIMULACIÓN SPCXx · prueba OK\n\nPrecio {eur(ps['price'])}\nVelas leídas: {len(rows)}\n"
           f"Coste por cambio: {pct(c)}" + ("" if live else " (supuesto: Jupiter no respondió)")
           + "\nDinero ficticio: no puede mover fondos.")
        return
    try:
        msgs = step(s, time.time())
    except Exception as e:
        s["errors"] = s.get("errors", 0) + 1
        save(s)
        if s["errors"] == 3:
            tg(f"SIMULACIÓN SPCXx · 3 fallos seguidos leyendo datos: {e}")
        print("ERROR:", e)
        sys.exit(1)
    s["errors"] = 0
    save(s)
    for m in msgs:
        tg(m)


if __name__ == "__main__":
    main()
