"""Validación walk-forward de toda la cartera: ¿alguna variante es mejor DE VERDAD que la actual?

`optimize.py` valida una moneda cada vez y a mano. Esto valida las 10 monedas a la vez y compara,
siempre fuera de muestra (en datos que la variante no ha visto), estas alternativas:

  - Tu estrategia actual (la de settings.json / config.py).
  - Las variantes del laboratorio (más riesgo, medias distintas, filtro de fuerza, filtro de BTC,
    adaptativa...).
  - "Reoptimizada": en cada tramo busca los mejores parámetros con los datos anteriores y los
    aplica sin tocarlos al tramo siguiente. Es lo que pasaría si reajustaras el bot cada pocos meses.

Cómo se reparte el histórico (por defecto 3 años en velas de la config):
  la primera mitad solo sirve para entrenar; la segunda mitad se divide en --folds tramos de prueba.

Una variante solo se RECOMIENDA si, frente a la actual:
  - gana de media en las monedas,
  - gana en al menos el 60 % de los pares moneda×tramo,
  - y su caída máxima media no es más de un 50 % peor.
Aun así: no cambia nada solo. Decides tú (el laboratorio en vivo es la segunda prueba).

Uso:
    python validacion.py                    # cartera configurada, 3 años, 3 tramos
    python validacion.py --days 730 --folds 4
    python validacion.py --telegram         # además manda el resumen por Telegram
    python validacion.py --experimento rango   # compara versiones de la estrategia de rebotes
El resultado queda en data/validacion.json (lo lee el comando /validacion de Telegram).
"""
import argparse
import json
import math
import os
import time
from dataclasses import replace
from datetime import datetime, timezone
from multiprocessing import Pool
from pathlib import Path

from backtest import load_data, run_backtest
from config import load_config
from optimize import QUICK_GRID, combos, score
from strategy import describe, market_reference, rs_allowed

OUT = Path("data") / "validacion.json"
MIN_WIN_SHARE = 0.6        # % de pares moneda×tramo que debe ganar a la actual
MAX_DD_WORSE = 1.5         # caída media como mucho 1,5 veces la de la actual


def candidates(cfg) -> list:
    """(id, nombre, cambios) a comparar. Reutiliza las variantes del laboratorio."""
    try:
        from lab import variants
        out = [(v[0], v[1], v[3]) for v in variants(cfg)]
    except Exception:                     # sin dependencias del bot en marcha: solo la actual
        out = [("actual", "Tu estrategia actual", {})]
    return out + [("reoptimizada", "Reoptimizada en cada tramo", None)]


def candidates_rango(cfg) -> list:
    """Experimento: versiones de la estrategia de rebotes en mercado lateral (modo adaptativo)."""
    a = {"strategy_mode": "adaptive"}
    full = {**a, "range_confirm": True, "range_stop_mult": 1.5, "range_max_bars": 12}
    return [
        ("actual", "Tu estrategia actual", {}),
        ("adapt", "Adaptativa tal cual", a),
        ("adapt_conf", "+ confirmación de giro", {**a, "range_confirm": True}),
        ("adapt_stop", "+ stop propio 1,5×ATR", {**a, "range_stop_mult": 1.5}),
        ("adapt_tiempo", "+ máximo 12 velas", {**a, "range_max_bars": 12}),
        ("adapt_todo", "Confirmación + stop + tiempo", full),
        ("adapt_todo_rsi30", "Todo, con RSI < 30", {**full, "rsi_buy": 30}),
        ("adapt_todo_btc", "Todo, con filtro de BTC", {**full, "market_filter": "BTC"}),
        ("adapt_todo_stop1", "Todo, con stop 1×ATR", {**full, "range_stop_mult": 1.0}),
    ]


def candidates_fuerza(cfg) -> list:
    """Experimento: rotación por fuerza relativa (y combinada con el semáforo de BTC)."""
    out = [("actual", "Tu estrategia actual", {})]
    for top in (3, 5):
        for per in (42, 90, 180):
            out.append((f"top{top}_{per}", f"Top {top}, fuerza de {per} velas", {"rs_top": top, "rs_period": per}))
    out += [
        ("top3_90_salida", "Top 3/90 + vende al salir", {"rs_top": 3, "rs_period": 90, "rs_exit": True}),
        ("top5_90_salida", "Top 5/90 + vende al salir", {"rs_top": 5, "rs_period": 90, "rs_exit": True}),
        ("top3_90_btc", "Top 3/90 + semáforo BTC", {"rs_top": 3, "rs_period": 90, "market_filter": "BTC"}),
        ("top5_90_btc", "Top 5/90 + semáforo BTC", {"rs_top": 5, "rs_period": 90, "market_filter": "BTC"}),
    ]
    return out


# ---------- trabajo en paralelo ----------
_D = {}


def _init(data):
    global _D
    _D = data
    _RS.clear()


_RS = {}


def _rs_for(sym, cfg):
    """Rotación por fuerza relativa con las monedas de la validación (se calcula una vez por ajuste)."""
    if not getattr(cfg, "rs_top", 0):
        return None
    key = (cfg.rs_top, cfg.rs_period)
    if key not in _RS:
        _RS[key] = rs_allowed({s: v[0]["close"] for s, v in _D.items()}, cfg)
    return _RS[key].get(sym)


def _bt(job):
    """job = (símbolo, cambios, inicio, fin). Devuelve métricas o None."""
    sym, changes, start, end = job
    df, mdf, base = _D[sym]
    cfg = replace(base, symbols=(sym,), **changes)
    try:
        r = run_backtest(df, cfg, start=start, end=end,
                         market_df=mdf if market_reference(sym, cfg) else None, rs=_rs_for(sym, cfg))
    except ValueError:
        return None
    return {k: float(r[k]) for k in ("rentabilidad", "buy_and_hold", "max_drawdown", "operaciones", "ret_dd")}


def folds_of(index, n: int) -> list:
    """[(fin_entrenamiento, inicio_prueba, fin_prueba)] con la primera mitad solo para entrenar."""
    half = len(index) // 2
    b = [half + round(i * (len(index) - half) / n) for i in range(n + 1)]
    return [(index[b[f] - 1], index[b[f]], index[b[f + 1] - 1]) for f in range(n) if b[f + 1] - b[f] >= 2]


def run(cfg=None, days: int = 1095, folds: int = 3, symbols=None, data=None, procs: int = None,
        cands: list = None, reoptimize: bool = True) -> dict:
    """Ejecuta la validación. `data` = {símbolo: (df, df_btc)} para no descargar (tests)."""
    cfg = cfg or load_config()
    symbols = list(symbols or cfg.symbols)
    t0 = time.time()
    if data is None:
        data = {}
        ref_cache = {}
        for sym in symbols:
            df = load_data(sym, cfg.timeframe, days)
            ref = market_reference(sym, replace(cfg, market_filter=cfg.market_filter or "BTC"))
            if ref and ref not in ref_cache:
                ref_cache[ref] = load_data(ref, cfg.timeframe, days)
            data[sym] = (df, ref_cache.get(ref) if ref else None)
    shared = {s: (df, mdf, cfg) for s, (df, mdf) in data.items()}
    cands = cands or candidates(cfg)
    if not reoptimize:
        cands = [c for c in cands if c[2] is not None]
    grid = list(combos(QUICK_GRID)) if reoptimize else []

    # resultados[id][símbolo] = lista de métricas por tramo
    res = {c[0]: {s: [] for s in data} for c in cands}
    elegidos = {s: [] for s in data}
    with Pool(procs or os.cpu_count() or 1, initializer=_init, initargs=(shared,)) as pool:
        _init(shared)
        for sym, (df, _) in data.items():
            for train_end, test_start, test_end in folds_of(df.index, folds):
                fixed = [c for c in cands if c[2] is not None]
                outs = pool.map(_bt, [(sym, c[2], test_start, test_end) for c in fixed])
                for c, m in zip(fixed, outs):
                    res[c[0]][sym].append(m)
                if not reoptimize:
                    continue
                train = pool.map(_bt, [(sym, p, None, train_end) for p in grid], chunksize=4)
                best = max(zip(grid, train), key=lambda x: score(x[1]))
                if score(best[1]) == -math.inf:          # ninguna con operaciones suficientes
                    best = ({}, None)
                elegidos[sym].append(describe(replace(cfg, **best[0])))
                res["reoptimizada"][sym].append(_bt((sym, best[0], test_start, test_end)))

    return summarize(cfg, cands, res, elegidos, days, folds, time.time() - t0)


def _compound(ms) -> float:
    v = 1.0
    for m in ms:
        v *= 1 + (m["rentabilidad"] if m else 0.0)
    return v - 1


def summarize(cfg, cands, res, elegidos, days, folds, secs) -> dict:
    base = res["actual"]
    rows = []
    for cid, name, changes in cands:
        per_coin = {s: _compound(ms) for s, ms in res[cid].items()}
        dds = [m["max_drawdown"] for ms in res[cid].values() for m in ms if m]
        ops = sum(int(m["operaciones"]) for ms in res[cid].values() for m in ms if m)
        pairs = wins = 0
        for s, ms in res[cid].items():
            for m, b in zip(ms, base[s]):
                if m is None or b is None:
                    continue
                pairs += 1
                wins += m["rentabilidad"] > b["rentabilidad"] + 1e-9
        rows.append({
            "id": cid, "nombre": name,
            "cambios": changes if changes is not None else "parámetros elegidos en cada tramo",
            "rentabilidad_media": sum(per_coin.values()) / len(per_coin) if per_coin else 0.0,
            "monedas_positivas": sum(v > 0 for v in per_coin.values()),
            "monedas": len(per_coin),
            "caida_media": sum(dds) / len(dds) if dds else 0.0,
            "operaciones": ops,
            "gana_a_actual": wins / pairs if pairs and cid != "actual" else None,
            "por_moneda": {s: round(v, 5) for s, v in per_coin.items()},
        })
    actual = next(r for r in rows if r["id"] == "actual")
    for r in rows:
        r["recomendada"] = bool(
            r["id"] != "actual"
            and r["rentabilidad_media"] > actual["rentabilidad_media"]
            and (r["gana_a_actual"] or 0) >= MIN_WIN_SHARE
            and abs(r["caida_media"]) <= abs(actual["caida_media"]) * MAX_DD_WORSE + 0.005)
    rows.sort(key=lambda r: r["rentabilidad_media"], reverse=True)
    bh = {}
    for s, ms in base.items():
        v = 1.0
        for m in ms:
            v *= 1 + (m["buy_and_hold"] if m else 0.0)
        bh[s] = v - 1
    return {
        "fecha": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": describe(cfg), "timeframe": cfg.timeframe, "dias": days, "tramos": folds,
        "segundos": round(secs),
        "comprar_y_mantener_media": sum(bh.values()) / len(bh) if bh else 0.0,
        "variantes": rows,
        "reoptimizada_elegidos": elegidos,
        "recomendadas": [r["id"] for r in rows if r["recomendada"]],
    }


# ---------- presentación ----------
def _p(v) -> str:
    return f"{v * 100:+.1f}%".replace(".", ",")


def texto(r: dict) -> str:
    """Resumen corto (Telegram)."""
    if not r:
        return "Todavía no hay ninguna validación. Se ejecuta sola una vez al mes."
    fecha = r["fecha"][:10]
    lines = [f"🔬 Validación fuera de muestra · {fecha}",
             f"{r['dias']} días · {r['tramos']} tramos · {len(r['variantes'][0]['por_moneda'])} monedas",
             f"Comprar y mantener: {_p(r['comprar_y_mantener_media'])} de media", ""]
    for v in r["variantes"]:
        mark = "✅ " if v["recomendada"] else ("▶️ " if v["id"] == "actual" else "• ")
        gana = f" · gana {v['gana_a_actual'] * 100:.0f}% de las veces" if v["gana_a_actual"] is not None else ""
        lines.append(f"{mark}{v['nombre']}: {_p(v['rentabilidad_media'])} "
                     f"(caída {_p(v['caida_media'])}, {v['monedas_positivas']}/{v['monedas']} en positivo){gana}")
    lines.append("")
    if r["recomendadas"]:
        names = [v["nombre"] for v in r["variantes"] if v["recomendada"]]
        lines.append("Mejora clara frente a la actual: " + ", ".join(names) +
                     ". Antes de cambiar, comprueba que también va bien en el laboratorio en vivo.")
    else:
        lines.append("Ninguna variante mejora de forma clara a la actual: no hace falta cambiar nada.")
    return "\n".join(lines)


def load(path: Path = OUT) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save(r: dict, path: Path = OUT):
    path = Path(path)
    path.parent.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(r, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


def send_telegram(msg: str) -> bool:
    import requests
    import telegram_setup
    token, chat = telegram_setup.saved()
    if not (token and chat):
        return False
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": msg}, timeout=15)
    return r.ok


def main():
    p = argparse.ArgumentParser(description="Validación walk-forward de toda la cartera")
    p.add_argument("--days", type=int, default=1095)
    p.add_argument("--folds", type=int, default=3)
    p.add_argument("--telegram", action="store_true", help="manda el resumen por Telegram")
    p.add_argument("--experimento", choices=["rango", "fuerza"], help="compara versiones de la estrategia de rebotes "
                   "(no sustituye a la validación mensual guardada)")
    a = p.parse_args()
    if a.experimento:
        cfg = load_config()
        cands = candidates_rango(cfg) if a.experimento == "rango" else candidates_fuerza(cfg)
        r = run(cfg, days=a.days, folds=a.folds, cands=cands, reoptimize=False)
        save(r, OUT.with_name(f"experimento_{a.experimento}.json"))
    else:
        r = run(days=a.days, folds=a.folds)
        save(r)
    msg = texto(r)
    print(msg)
    print(f"\n(Detalle en {OUT}; {r['segundos']} s)")
    if a.telegram:
        print("Telegram:", "enviado" if send_telegram(msg) else "no configurado o error")


if __name__ == "__main__":
    main()
