"""Backtest: LP de fin de semana en pools CLMM de Raydium (xStocks/USDC).
Solo LEE datos publicos. No usa wallet, no firma y no mueve dinero.
Uso: python backtest.py            Sin dependencias (Python 3.10+).
"""
import base64, csv, json, math, os, statistics as st, sys, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CAPITAL = float(os.getenv("CAPITAL") or 400)        # tratado como USDC
MAX_DD = float(os.getenv("MAX_DD") or 15) / 100     # parada total
# simbolo, comision esperada, direccion del pool (vacia = buscarla)
POOLS = [("SPCXx", 0.008, os.getenv("POOL_SPCX") or ""),
         ("TSLAx", 0.001, os.getenv("POOL_TSLA") or "")]
LP_SHARE = 0.84          # parte de la comision que cobra el LP en Raydium CLMM
FIXED = 0.30             # SUPUESTO: coste de red por ciclo, en USDC
WIDTHS = [0.005, 0.01, 0.02, 0.03, 0.05]            # rango +/-
EXITS = {"domingo 18h NY": (2, 18), "lunes 8h NY": (3, 8)}
POLICIES = ["aguantar", "cerrar si sale"]
MIN_TEST = 8             # fines de semana minimos en la prueba
NY = ZoneInfo("America/New_York")
GT = "https://api.geckoterminal.com/api/v2"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
A58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def http(url, body=None):
    data = json.dumps(body).encode() if body else None
    err = None
    for i in range(5):
        try:
            r = urllib.request.Request(url, data, {
                "Accept": "application/json", "Content-Type": "application/json",
                "User-Agent": "lp-backtest/1.0"})
            with urllib.request.urlopen(r, timeout=30) as f:
                return json.load(f)
        except urllib.error.HTTPError as e:
            err = e
            if e.code != 429 and e.code < 500:
                break
        except (OSError, ValueError) as e:
            err = e
        time.sleep(10 * (i + 1))
    raise RuntimeError(f"No se pudo leer {url.split('?')[0]}: {err}")


# ---------- datos ----------
def find_pool(sym, fee):
    q = urllib.parse.urlencode({"query": f"{sym} USDC", "network": "solana"})
    c = []
    for p in http(f"{GT}/search/pools?{q}").get("data", []):
        a = p["attributes"]
        dex = p["relationships"]["dex"]["data"]["id"]
        words = a["name"].replace("/", " ").split()
        if "raydium" in dex and "clmm" in dex and sym in words and "USDC" in words:
            match = any(w.endswith("%") and abs(float(w[:-1]) / 100 - fee) < 1e-6
                        for w in words)
            c.append((match, float(a.get("reserve_in_usd") or 0), a["address"], a["name"]))
    if not c:
        raise RuntimeError(f"No encuentro el pool CLMM {sym}/USDC; pon su direccion a mano")
    return max(c)[2]


def candles(addr, token):
    """Velas de 1 h: ts, open, high, low, close, volumen USD. Gratis: ~6 meses."""
    out, before = {}, int(time.time())
    for _ in range(6):
        q = urllib.parse.urlencode({"aggregate": 1, "limit": 1000, "currency": "usd",
                                    "token": token, "before_timestamp": before})
        try:
            rows = http(f"{GT}/networks/solana/pools/{addr}/ohlcv/hour?{q}")[
                "data"]["attributes"]["ohlcv_list"]
        except RuntimeError:
            if out:
                break        # limite de historico gratuito
            raise
        new = [r for r in rows if r[0] not in out]
        if not new:
            break
        out.update({r[0]: [float(x) for x in r] for r in new})
        before = min(r[0] for r in new) - 1
        time.sleep(3)
    return [out[k] for k in sorted(out)]


def b58(b):
    n, s = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        s = A58[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


def decode_pool(raw):
    """PoolState de raydium-clmm (repr C packed, 8 bytes de discriminador)."""
    m0, m1 = b58(raw[73:105]), b58(raw[105:137])
    d0, d1 = raw[233], raw[234]
    liq = int.from_bytes(raw[237:253], "little")
    sq = int.from_bytes(raw[253:269], "little") / 2 ** 64
    if USDC not in (m0, m1):
        raise RuntimeError("El pool no es contra USDC")
    p = sq * sq * 10 ** (d0 - d1)
    return {"token": m0 if m1 == USDC else m1, "price": p if m1 == USDC else 1 / p,
            "L": liq / 10 ** ((d0 + d1) / 2)}


def pool_state(addr):
    r = http(os.getenv("RPC_URL") or "https://api.mainnet-beta.solana.com",
             {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
              "params": [addr, {"encoding": "base64"}]})
    v = (r.get("result") or {}).get("value")
    if not v:
        raise RuntimeError(f"Solana no devuelve el pool {addr}")
    return decode_pool(base64.b64decode(v["data"][0]))


def fee_rate(addr):
    d = http(f"https://api-v3.raydium.io/pools/info/ids?ids={addr}")["data"][0]
    f = float(d["feeRate"])
    if not 0 < f < 0.1:
        raise RuntimeError(f"Comision inesperada: {f}")
    return f


# ---------- matematica CLMM (P = USDC por accion, y = USDC) ----------
def amounts(L, p, a, b):
    s = math.sqrt(min(max(p, a), b))
    return L * (1 / s - 1 / math.sqrt(b)), L * (s - math.sqrt(a))


def value(L, p, a, b):
    x, y = amounts(L, p, a, b)
    return x * p + y


def inside(lo, hi, a, b):
    """Fraccion de la vela dentro del rango."""
    if hi <= lo * (1 + 1e-12):
        return 1.0 if a <= lo <= b else 0.0
    return max(0.0, math.log(min(hi, b) / max(lo, a))) / math.log(hi / lo) \
        if min(hi, b) > max(lo, a) else 0.0


def weekends(rows):
    """Viernes 17h NY -> salida. Solo fines de semana completos y con datos."""
    if not rows:
        return []
    d = datetime.fromtimestamp(rows[0][0], NY).date()
    end, res = rows[-1][0] + 3600, []
    while True:
        if d.weekday() == 4:
            at = lambda k, h: int(datetime(*(d + timedelta(k)).timetuple()[:3], h,
                                           tzinfo=NY).timestamp())
            t0, t1 = at(0, 17), at(3, 8)
            if t1 > end:
                return res
            prev = [r for r in rows if t0 - 86400 <= r[0] < t0]
            seg = [r for r in rows if t0 <= r[0] < t1]
            if prev and len(seg) >= 12:
                res.append({"date": d.isoformat(), "p0": prev[-1][4], "seg": seg,
                            "ends": {n: at(k, h) for n, (k, h) in EXITS.items()}})
        d += timedelta(1)


def cycle(w, cap, width, exit_, policy, fee, swap, pool_L):
    p0 = w["p0"]
    a, b = p0 / (1 + width), p0 * (1 + width)
    v = cap * (1 - swap / 2) - FIXED          # se compra ~la mitad en acciones
    L = v / value(1, p0, a, b)
    fees, p = 0.0, p0
    for ts, _, hi, lo, c, vol in w["seg"]:
        if ts >= w["ends"][exit_]:
            break
        fees += vol * inside(lo, hi, a, b) * fee * LP_SHARE * L / (L + pool_L)
        p = c
        if policy == "cerrar si sale" and not a <= c <= b:
            break
    x, y = amounts(L, p, a, b)
    return x * p * (1 - swap) + y + fees, fees


def run(ws, prm, fee, swap, pool_L):
    cap = peak = CAPITAL
    rets, dd, fees, stop = [], 0.0, 0.0, False
    for w in ws:
        new, f = cycle(w, cap, *prm, fee, swap, pool_L)
        rets.append(new / cap - 1)
        cap, fees, peak = new, fees + f, max(peak, new)
        dd = max(dd, 1 - cap / peak)
        if dd >= MAX_DD:
            stop = True
            break
    return {"cap": cap, "rets": rets, "dd": dd, "fees": fees, "stop": stop}


def study(sym, rows, fee, pool_L):
    ws = weekends(rows)
    cut = int(len(ws) * 0.6)
    train, test = ws[:cut], ws[cut:]
    if len(train) < 5 or not test:
        return f"## {sym}/USDC\n\n**NO CONCLUYENTE**: solo hay {len(ws)} fines de semana.\n", []
    grid = [(w, e, p) for w in WIDTHS for e in EXITS for p in POLICIES]
    base = (fee, 0.002, pool_L)                    # swap por la mejor ruta
    hard = (fee, fee + 0.001, pool_L * 2)          # swap en el pool y doble competencia
    best = max(grid, key=lambda g: run(train, g, *base)["cap"])
    tr, te, bad = run(train, best, *base), run(test, best, *base), run(test, best, *hard)
    if st.mean(te["rets"]) > 0.05:
        verdict = "SOSPECHOSO: mas de un 5% por fin de semana no es creible, revisar datos"
    elif len(test) < MIN_TEST:
        verdict = "NO CONCLUYENTE: pocos fines de semana de prueba"
    elif te["cap"] > CAPITAL and bad["cap"] > CAPITAL and not (te["stop"] or bad["stop"]):
        verdict = "PASA a simulacion en vivo (todavia no a dinero real)"
    elif te["cap"] > CAPITAL and not te["stop"]:
        verdict = "DUDOSO: gana en el caso base y falla en el duro"
    else:
        verdict = "NO COMPENSA: mejor quedarse en USDC"

    def line(n, r):
        wins = sum(x > 0 for x in r["rets"])
        return (f"| {n} | {len(r['rets'])} | {r['cap'] - CAPITAL:+.2f} | {r['fees']:.2f} | "
                f"{st.mean(r['rets']) * 100:+.2f}% | {wins}/{len(r['rets'])} | "
                f"{min(r['rets']) * 100:+.2f}% | {r['dd'] * 100:.1f}%{' PARADA' if r['stop'] else ''} |")
    moves = [abs(w["seg"][-1][4] / w["p0"] - 1) * 100 for w in ws]
    md = [f"## {sym}/USDC", "", f"**{verdict}**", "",
          f"- Comision del pool: {fee * 100:.2f}%",
          f"- Fines de semana: {len(ws)} ({ws[0]['date']} a {ws[-1]['date']})",
          f"- Movimiento viernes-lunes: mediana {st.median(moves):.2f}%, maximo {max(moves):.2f}%",
          f"- Mejor ajuste en entrenamiento: rango +/-{best[0] * 100:g}%, salida {best[1]}, {best[2]}",
          "", "| Tramo | Ciclos | Neto USDC | Fees USDC | Media/ciclo | Ganadores | Peor | Caida max. |",
          "|---|---|---|---|---|---|---|---|",
          line("Entrenamiento", tr), line("Prueba, caso base", te), line("Prueba, caso duro", bad), ""]
    out = []
    for g in grid:
        r = run(test, g, *base)
        out.append([sym, g[0], g[1], g[2], len(r["rets"]), round(r["cap"] - CAPITAL, 2),
                    round(r["fees"], 2), round(r["dd"] * 100, 2)])
    return "\n".join(md), out


NOTES = """## Como leerlo

- Cuenta la **prueba**: esos fines de semana no se usaron para elegir el ajuste.
- La liquidez rival se lee ahora y se aplica a todo el historico. Es la mayor
  incertidumbre: ejecutalo tambien un sabado y compara.
- Se comprueba el precio con velas de 1 hora: dentro de la hora puede ser peor.
- El coste de red (0,30 USDC por ciclo) y el del cambio son supuestos.
- No incluye impuestos, incentivos en RAY ni fallos del protocolo o del emisor.
- Un resultado pasado no garantiza el futuro.
"""


def main():
    parts = [f"# Backtest LP de fin de semana\n\n{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. "
             f"Capital {CAPITAL:g} USDC, parada al {MAX_DD * 100:g}% de caida.\n"]
    table, failed = [], False
    for sym, fee, addr in POOLS:
        try:
            addr = addr or find_pool(sym, fee)
            s = pool_state(addr)
            fee = fee_rate(addr)
            rows = candles(addr, s["token"])
            if not rows:
                raise RuntimeError("Sin velas")
            if s["L"] <= 0 or abs(rows[-1][4] / s["price"] - 1) > 0.10:
                raise RuntimeError(f"Datos incoherentes: velas {rows[-1][4]:.2f}, "
                                   f"cadena {s['price']:.2f}, L {s['L']:.2f}")
            md, t = study(sym, rows, fee, s["L"])
            parts.append(md + f"\nPool: `{addr}`\n")
            table += t
        except Exception as e:
            failed = True
            parts.append(f"## {sym}/USDC\n\n**ERROR, sin resultado**: {e}\n")
    rep = "\n".join(parts + [NOTES])
    open("informe.md", "w", encoding="utf-8").write(rep)
    with open("detalle.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([["pool", "rango", "salida", "politica", "ciclos",
                                  "neto_usdc", "fees_usdc", "caida_max_pct"]] + table)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8").write(rep)
    print(rep)
    return failed


if __name__ == "__main__":
    sys.exit(main())
