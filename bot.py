"""Valorize Bot - motor de trading (mercado spot de cualquier exchange compatible; solo compras en largo).

Normalmente se usa desde el PANEL (doble clic en el icono del escritorio o en panel.bat).
También funciona en la consola:

    python bot.py             # arranca el bot en esta ventana
    python bot.py --status    # muestra el estado guardado sin conectarse

Qué hace en cada ciclo (cada `poll_seconds`):
  1. Lee los precios y comprueba el interruptor de seguridad (drawdown máximo).
  2. Para cada moneda con compra abierta: comprueba si saltó el stop en el exchange, el stop
     o el take profit; si no, sube el stop dinámico (y lo actualiza en el exchange).
  3. Al cerrar cada vela, calcula la señal (misma lógica que el backtest) y compra o vende.

Robustez:
  - En modo real deja una orden stop loss en el exchange (si lo permite): protege aunque el PC
    se apague.
    El bot vigila además el precio por su cuenta (doble protección).
  - Al arrancar comprueba que su estado cuadra con la cuenta (reconciliación).
  - Reintenta las consultas si falla la red; las órdenes NUNCA se reintentan a ciegas.
  - Guarda el estado en state.json de forma atómica y lo recupera al reiniciar.
"""
import argparse
import csv
import json
import logging
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

import exchange as xch
import licensing
from config import CONFIG
from strategy import (add_signals, describe, entry_kind, exit_levels, explain, initial_stop, market_ok,
                      market_reference, position_spend, should_exit, warmup_candles, open_risk, cap_by_portfolio_risk,
                      rs_allowed)

STATE_FILE = Path("state.json")
TRADES_FILE = Path("trades_log.csv")
LOG_FILE = Path("bot.log")
TRADE_FIELDS = ["entrada", "salida", "par", "precio_entrada", "precio_salida", "cantidad",
                "motivo", "pnl_pct", "pnl_usdt", "modo"]
log = logging.getLogger("bot")


# ---------- utilidades ----------
def setup_logging(console: bool = True):
    handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
    if console and sys.stderr:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers, force=True)
    for noisy in ("urllib3", "ccxt"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


_TELEGRAM = None          # (token, chat_id) cambiados desde el panel sin reiniciar


def set_telegram(token: str, chat_id: str):
    global _TELEGRAM
    _TELEGRAM = (token or "", chat_id or "")


def notify(msg: str, cfg=CONFIG, logger=None, own_telegram: bool = False):
    """Registra el mensaje y lo envía por Telegram. `own_telegram`: usar siempre el Telegram de
    `cfg` (plataforma multiusuario: cada usuario el suyo), sin el ajuste global del panel."""
    (logger or log).info(msg)
    token, chat = (_TELEGRAM if _TELEGRAM is not None and not own_telegram
                   else (cfg.telegram_token, cfg.telegram_chat_id))
    if token and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": msg}, timeout=10)
        except Exception as e:
            (logger or log).warning(f"No se pudo enviar a Telegram: {e}")


def _retryable_errors() -> tuple:
    try:
        import ccxt
        err = getattr(ccxt, "NetworkError", None)
        return (err,) if isinstance(err, type) else ()
    except ImportError:
        return ()


def retry(fn, *args, tries: int = 3, **kwargs):
    """Repite una CONSULTA si falla la red. No usar con órdenes (podrían duplicarse)."""
    errors = _retryable_errors()
    for i in range(tries):
        try:
            return fn(*args, **kwargs)
        except errors as e:
            if i == tries - 1:
                raise
            log.warning(f"Fallo de red ({e}); reintentando en {2 * (i + 1)} s...")
            time.sleep(2 * (i + 1))


# ---------- estado ----------
def new_state(cfg) -> dict:
    return {"version": 2, "positions": {}, "last_candle": {}, "paper_usdt": cfg.paper_balance,
            "start_equity": None, "halted": False, "last_summary": None, "running": False,
            "equity_history": []}


def load_state(cfg=CONFIG, path: Path = None) -> dict:
    path = path or STATE_FILE
    s = new_state(cfg)
    if not path.exists():
        return s
    old = json.loads(path.read_text(encoding="utf-8"))
    if "positions" in old:
        s.update(old)
        return s
    # Estado de la versión anterior (una sola moneda): se migra
    sym = cfg.symbols[0]
    if old.get("in_position"):
        s["positions"][sym] = {"qty": old["qty"], "entry": old["entry"],
                               "peak": old.get("peak") or old["entry"], "atr": 0.0,
                               "entry_time": old.get("entry_time"), "spent": old["qty"] * old["entry"],
                               "stop_order": None}
    for k in ("paper_usdt", "start_equity", "halted", "last_summary"):
        if old.get(k) is not None:
            s[k] = old[k]
    if old.get("last_candle"):
        s["last_candle"][sym] = old["last_candle"]
    return s


def save_state(s: dict, path: Path = None):
    path = path or STATE_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2), encoding="utf-8")
    tmp.replace(path)                      # escritura atómica: nunca queda a medias


def read_trades(path: Path = None) -> list:
    path = path or TRADES_FILE
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def export_trades_csv(path: Path = None) -> bytes:
    """Historial listo para abrir con Excel en español (punto y coma, coma decimal, UTF-8 con BOM)."""
    import io
    cols = [("entrada", "Entrada (UTC)"), ("salida", "Salida (UTC)"), ("par", "Par"),
            ("precio_entrada", "Precio de entrada"), ("precio_salida", "Precio de salida"),
            ("cantidad", "Cantidad"), ("importe_entrada", "Importe de compra"), ("importe_salida", "Importe de venta"),
            ("pnl_usdt", "Resultado"), ("pnl_pct", "Resultado %"), ("motivo", "Motivo"), ("modo", "Modo")]
    num = lambda v: "" if v in (None, "") else str(v).replace(".", ",")
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow([label for _, label in cols])
    for t in read_trades(path):
        try:
            qty, pin, pout = float(t["cantidad"]), float(t["precio_entrada"]), float(t["precio_salida"])
            t = {**t, "importe_entrada": round(qty * pin, 2), "importe_salida": round(qty * pout, 2),
                 "pnl_pct": round(float(t["pnl_pct"]) * 100, 3)}
        except (TypeError, ValueError, KeyError):
            pass
        w.writerow([num(t.get(k)) if k not in ("entrada", "salida", "par", "motivo", "modo") else t.get(k, "")
                    for k, _ in cols])
    return ("\ufeff" + out.getvalue()).encode("utf-8")


def append_trade(row: dict, path: Path = None):
    path = path or TRADES_FILE
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


# ---------- brokers ----------
class PaperBroker:
    """Simulado: precios reales, dinero ficticio."""
    live = False

    def __init__(self, ex, state, cfg):
        self.ex, self.s, self.cfg = ex, state, cfg

    def cash(self) -> float:
        return self.s["paper_usdt"]

    def equity(self, prices: dict) -> float:
        return self.s["paper_usdt"] + sum(p["qty"] * prices.get(sym, p["entry"])
                                          for sym, p in self.s["positions"].items())

    def buy(self, sym, spend, price):
        # Deslizamiento: en real se compra algo más caro que el último precio.
        fill = price * (1 + getattr(self.cfg, "slippage", 0))
        self.s["paper_usdt"] -= spend
        return spend * (1 - self.cfg.fee) / fill, fill

    def sell(self, sym, pos, price):
        fill = price * (1 - getattr(self.cfg, "slippage", 0))
        self.s["paper_usdt"] += pos["qty"] * fill * (1 - self.cfg.fee)
        return fill

    def place_stop(self, sym, qty, stop):
        return None

    def update_stop(self, sym, pos, stop):
        return None

    def cancel_stop(self, sym, pos):
        pos["stop_order"] = None

    def stop_fill(self, sym, pos):
        return None

    def base_total(self, sym):
        pos = self.s["positions"].get(sym)
        return pos["qty"] if pos else 0.0


class LiveBroker(PaperBroker):
    """Real (o testnet): órdenes de verdad en el exchange."""
    live = True

    def _balance(self):
        return retry(self.ex.fetch_balance)

    def _free(self, asset):
        return float(self._balance()["free"].get(asset) or 0)

    def quote(self):
        return self.cfg.symbols[0].split("/")[1]

    def cash(self):
        return self._free(self.quote())

    def equity(self, prices):
        quote_total = float(self._balance()["total"].get(self.quote()) or 0)
        # solo cuenta lo que ha comprado el bot, no el resto de tus monedas
        return quote_total + sum(p["qty"] * prices.get(sym, p["entry"])
                                 for sym, p in self.s["positions"].items())

    def base_total(self, sym):
        return float(self._balance()["total"].get(sym.split("/")[0]) or 0)

    def buy(self, sym, spend, price):
        base = sym.split("/")[0]
        before = self._free(base)
        if self.ex.has.get("createMarketBuyOrderWithCost"):
            order = self.ex.create_market_buy_order_with_cost(sym, spend)
        else:
            amount = float(self.ex.amount_to_precision(sym, spend / price))
            order = self.ex.create_market_buy_order(sym, amount)
        fill = float(order.get("average") or price)
        got = self._free(base) - before                # lo que ha llegado de verdad (sin comisión)
        qty = got if got > 0 else float(order.get("filled") or spend / fill) * (1 - self.cfg.fee)
        return qty, fill

    def sell(self, sym, pos, price):
        self.cancel_stop(sym, pos)                     # libera las monedas bloqueadas por el stop
        qty = min(pos["qty"], self._free(sym.split("/")[0]))
        if qty <= pos["qty"] * 0.01:                   # ya no están: las vendió el stop del exchange
            log.warning(f"{sym}: no quedan monedas para vender (¿ya se ejecutó el stop?)")
            return price
        amount = float(self.ex.amount_to_precision(sym, qty))
        order = self.ex.create_market_sell_order(sym, amount)
        return float(order.get("average") or price)

    def _create_stop(self, sym, amount, stop_p, limit_p):
        ex = self.ex
        if ex.id.startswith("binance"):
            return ex.create_order(sym, "STOP_LOSS_LIMIT", "sell", amount, limit_p, {"stopPrice": stop_p})
        if ex.has.get("createStopLossOrder"):
            return ex.create_stop_loss_order(sym, "limit", "sell", amount, limit_p, stop_p)
        if ex.has.get("createTriggerOrder"):
            return ex.create_trigger_order(sym, "limit", "sell", amount, limit_p, stop_p)
        return ex.create_stop_order(sym, "limit", "sell", amount, limit_p, stop_p)

    def place_stop(self, sym, qty, stop):
        if not self.cfg.exchange_stops or not stop or not xch.supports_exchange_stops(self.ex):
            return None
        try:
            amount = float(self.ex.amount_to_precision(sym, min(qty, self._free(sym.split("/")[0]))))
            stop_p = float(self.ex.price_to_precision(sym, stop))
            limit_p = float(self.ex.price_to_precision(sym, stop * (1 - self.cfg.stop_limit_gap)))
            o = self._create_stop(sym, amount, stop_p, limit_p)
            log.info(f"Stop colocado en {self.ex.name} para {sym}: {stop_p}")
            return {"id": o["id"], "stop": stop_p}
        except Exception as e:
            notify(f"⚠️ No se pudo colocar el stop en {self.ex.name} para {sym} ({e}). "
                   f"El bot sigue vigilando el precio por su cuenta.", self.cfg)
            return None

    def _order_call(self, method, so, sym):
        """cancel/fetch de órdenes stop: algunos exchanges las guardan aparte (trigger/stop)."""
        last = None
        for params in ({}, {"trigger": True}, {"stop": True}):
            try:
                return method(so["id"], sym, params) if params else method(so["id"], sym)
            except Exception as e:
                last = e
                if self.ex.id.startswith("binance"):
                    break
        raise last

    def update_stop(self, sym, pos, stop):
        cur = pos.get("stop_order")
        if cur and stop <= cur["stop"] * 1.003:        # solo si sube algo (evita mover órdenes sin parar)
            return cur
        self.cancel_stop(sym, pos)
        return self.place_stop(sym, pos["qty"], stop)

    def cancel_stop(self, sym, pos):
        so = pos.get("stop_order")
        if so:
            try:
                self._order_call(self.ex.cancel_order, so, sym)
            except Exception as e:                     # puede que ya se haya ejecutado
                log.warning(f"No se pudo cancelar el stop {so['id']} de {sym}: {e}")
        pos["stop_order"] = None

    def stop_fill(self, sym, pos):
        """Precio de venta si el stop del exchange se ejecutó; None si sigue pendiente."""
        so = pos.get("stop_order")
        if not so:
            return None
        try:
            o = self._order_call(lambda *a: retry(self.ex.fetch_order, *a), so, sym)
        except Exception as e:
            log.warning(f"No se pudo consultar el stop de {sym}: {e}")
            return None
        status = o.get("status")
        if status == "closed":
            return float(o.get("average") or o.get("price") or so["stop"])
        if status in ("canceled", "expired", "rejected"):
            log.warning(f"El stop de {sym} en el exchange está '{status}'; se volverá a colocar.")
            pos["stop_order"] = None
        return None


# ---------- motor ----------
class Files:
    """Dónde guarda un motor su estado, operaciones y registro. Por defecto, los archivos de
    siempre (un solo usuario); la plataforma multiusuario da a cada usuario su carpeta."""
    def __init__(self, folder: Path = None, logger=None):
        self.folder, self.logger = folder, logger

    def _p(self, name, default):
        return self.folder / name if self.folder else default

    state = property(lambda s: s._p("state.json", STATE_FILE))
    trades = property(lambda s: s._p("trades_log.csv", TRADES_FILE))
    log_file = property(lambda s: s._p("bot.log", LOG_FILE))
    log = property(lambda s: s.logger or log)


class Engine:
    def __init__(self, cfg=CONFIG, ex=None, files: Files = None):
        self.cfg = cfg
        self.files = files or Files()
        self.ex = ex
        self.broker = None
        self.state = load_state(cfg, self.files.state)
        self.lock = threading.RLock()
        self.thread = None
        self._stop_event = threading.Event()
        self.prices, self.frames, self.signals = {}, {}, {}
        self._market_cache = {}
        self._rs_cache = (None, {})
        self.regimes, self.explain = {}, {}
        self.last_cycle_ts, self.started_ts = None, None
        self.last_error, self.last_cycle, self.last_equity = None, None, None

    @property
    def log(self):
        return self.files.log

    def notify(self, msg, cfg=None):
        notify(msg, cfg or self.cfg, self.files.logger, own_telegram=self.files.folder is not None)

    def _append_trade(self, row):
        append_trade(row, self.files.trades)

    # --- conexión ---
    def connect(self):
        cfg = self.cfg
        if cfg.mode not in ("paper", "live"):
            raise SystemExit("MODE debe ser 'paper' o 'live' en el archivo .env")
        if len({s.split("/")[1] for s in cfg.symbols}) > 1:
            raise SystemExit("Todas las monedas deben cotizar contra lo mismo (p. ej. todas /USDT o todas /EUR)")
        if self.ex is None:
            self.ex = xch.make_exchange(cfg, private=(cfg.mode == "live"))
        if hasattr(self.ex, "load_markets"):
            retry(self.ex.load_markets)
        missing = [s for s in cfg.symbols if s not in getattr(self.ex, "markets", {s: 1 for s in cfg.symbols})]
        if missing:
            raise SystemExit(f"{getattr(self.ex, 'name', cfg.exchange)} no tiene estos pares: {', '.join(missing)}")
        self.broker = (LiveBroker if cfg.mode == "live" else PaperBroker)(self.ex, self.state, cfg)

    def min_cost(self, sym) -> float:
        """Importe mínimo de una orden en ese mercado (según el exchange)."""
        m = getattr(self.ex, "markets", {}).get(sym) or {}
        limits = m.get("limits") or {}
        cost = (limits.get("cost") or {}).get("min")
        if cost:
            return float(cost)
        amount = (limits.get("amount") or {}).get("min")
        return float(amount) * self.prices.get(sym, 0) if amount else 0.0

    # --- operaciones ---
    def _close(self, sym, price, reason, already_sold=False):
        pos = self.state["positions"].pop(sym)
        fill = price if already_sold else self.broker.sell(sym, pos, price)
        pnl_pct = (fill / pos["entry"]) * (1 - self.cfg.fee) ** 2 - 1
        pnl_usdt = pos["qty"] * fill * (1 - self.cfg.fee) - pos.get("spent", pos["qty"] * pos["entry"])
        self._append_trade({"entrada": pos.get("entry_time"), "salida": now_iso(), "par": sym,
                      "precio_entrada": round(pos["entry"], 8), "precio_salida": round(fill, 8),
                      "cantidad": pos["qty"], "motivo": reason, "pnl_pct": round(pnl_pct, 5),
                      "pnl_usdt": round(pnl_usdt, 2), "modo": self.cfg.mode})
        self.notify(f"🔴 VENTA {sym} {pos['qty']:.6f} a {fill:.2f} | {reason} | {pnl_pct:+.2%} "
               f"({pnl_usdt:+.2f} {self.cfg.quote}) [{self.cfg.mode}]", self.cfg)

    def _open(self, sym, price, atr_value, kind="trend"):
        cfg, b, s = self.cfg, self.broker, self.state
        if len(s["positions"]) >= cfg.max_open_positions:
            self.log.info(f"Señal de compra en {sym} ignorada: ya hay {len(s['positions'])} posiciones abiertas")
            return
        stop0 = initial_stop(price, atr_value, cfg, kind)
        equity = b.equity(self.prices)
        spend = position_spend(equity, b.cash(), price, stop0, cfg)
        # Riesgo de cartera: las monedas suelen caer a la vez, así que se limita el total abierto.
        risk_now = open_risk(s["positions"], self.prices, cfg)
        capped = cap_by_portfolio_risk(spend, price, stop0, equity, risk_now, cfg)
        if capped < spend:
            if capped <= 0 or capped < self.min_cost(sym):
                self.log.info(f"Señal de compra en {sym} ignorada: el riesgo abierto ({risk_now:.2f} {cfg.quote}) "
                              f"ya llega al máximo de la cartera ({cfg.max_portfolio_risk:.0%} del capital)")
                return
            self.log.info(f"Compra de {sym} reducida de {spend:.2f} a {capped:.2f} {cfg.quote} por el límite "
                          f"de riesgo de la cartera ({cfg.max_portfolio_risk:.0%})")
            spend = capped
        if spend < self.min_cost(sym):
            self.notify(f"Saldo insuficiente para comprar {sym} ({spend:.2f} < mínimo {self.min_cost(sym):g})", cfg)
            return
        qty, fill = b.buy(sym, spend, price)
        pos = {"qty": qty, "entry": fill, "peak": fill, "atr": atr_value, "entry_time": now_iso(),
               "spent": spend, "stop_order": None, "kind": kind}
        s["positions"][sym] = pos
        stop, _, _ = exit_levels(fill, fill, atr_value, cfg, kind)
        pos["stop_order"] = b.place_stop(sym, qty, stop)
        why = "rebote en mercado lateral" if kind == "range" else "cruce alcista"
        self.notify(f"🟢 COMPRA {sym} {qty:.6f} a {fill:.2f} ({spend:.2f} {cfg.quote}) | {why} | stop {stop:.2f} "
                    f"[{cfg.mode}]" if stop else f"🟢 COMPRA {sym} {qty:.6f} a {fill:.2f} | {why} [{cfg.mode}]", cfg)

    def _manage(self, sym, price):
        cfg, b, s = self.cfg, self.broker, self.state
        pos, exited = s["positions"].get(sym), False

        # 1) Salidas por precio
        if pos:
            fill = b.stop_fill(sym, pos)
            if fill:
                self._close(sym, fill, "stop loss (exchange)", already_sold=True)
                pos, exited = None, True
            else:
                stop, tp, kind = exit_levels(pos["entry"], pos["peak"], pos["atr"], cfg, pos.get("kind", "trend"))
                if stop and price <= stop:
                    self._close(sym, price, kind)
                    pos, exited = None, True
                elif tp and price >= tp:
                    self._close(sym, price, "take profit")
                    pos, exited = None, True
                else:
                    pos["peak"] = max(pos["peak"], price)
                    new_stop, _, _ = exit_levels(pos["entry"], pos["peak"], pos["atr"], cfg, pos.get("kind", "trend"))
                    if b.live and cfg.exchange_stops and new_stop:
                        pos["stop_order"] = (b.update_stop(sym, pos, new_stop) if pos.get("stop_order")
                                             else b.place_stop(sym, pos["qty"], new_stop))

        # 2) Señal de la estrategia: una vez por vela cerrada
        df = xch.fetch_closed_candles(self.ex, sym, cfg.timeframe, warmup_candles(cfg))
        last_ts = int(df["ts"].iloc[-1])
        if s["last_candle"].get(sym) == last_ts:
            if sym not in self.explain:        # tras un reinicio: explica sin volver a operar
                self._explain(sym, add_signals(df, cfg, self._market(sym, last_ts), self._rs(sym, last_ts)))
            return
        s["last_candle"][sym] = last_ts
        sig_df = add_signals(df, cfg, self._market(sym, last_ts), self._rs(sym, last_ts))
        self.frames[sym] = sig_df
        sig = int(sig_df["signal"].iloc[-1])
        self.signals[sym] = sig
        self.log.info(f"{sym} vela {df.index[-1]:%Y-%m-%d %H:%M} cerrada | precio {price:.2f} | señal {sig}")

        kind = entry_kind(sig)
        if kind and not pos and not exited:
            atr_v = sig_df["atr"].iloc[-1]
            self._open(sym, price, float(atr_v) if atr_v == atr_v else 0.0, kind)
        elif pos:
            reason = should_exit(pos.get("kind", "trend"), sig_df.iloc[-1])
            if not reason and pos.get("kind") == "range" and cfg.range_max_bars:
                pos["bars"] = pos.get("bars", 0) + 1          # velas cerradas desde la compra
                if pos["bars"] >= cfg.range_max_bars:
                    reason = "tiempo máximo"
            if reason:
                self._close(sym, price, reason)
        self._explain(sym, sig_df)

    def _explain(self, sym, sig_df):
        """Guarda, para el panel y Telegram, el tipo de mercado y qué piensa el bot de la moneda."""
        try:
            pos = self.state["positions"].get(sym)
            stop = exit_levels(pos["entry"], pos["peak"], pos["atr"], self.cfg, pos.get("kind", "trend"))[0] if pos else None
            self.regimes[sym] = str(sig_df["regime"].iloc[-1])
            self.explain[sym] = explain(sig_df, self.cfg, pos, stop)
        except Exception as e:                 # una explicación nunca debe parar el bot
            self.log.warning(f"No se pudo explicar {sym}: {e}")

    def _rs(self, sym, last_ts):
        """Rotación por fuerza relativa: serie de rs_allowed() para `sym`, o None si está desactivada.
        Se calcula una vez por vela con los cierres de todas las monedas de la lista."""
        cfg = self.cfg
        if not cfg.rs_top or cfg.rs_top >= len(cfg.symbols):
            return None
        ts, table = self._rs_cache
        if ts != last_ts:
            closes = {}
            for other in cfg.symbols:
                try:
                    closes[other] = xch.fetch_closed_candles(self.ex, other, cfg.timeframe,
                                                             cfg.rs_period + 5)["close"]
                except Exception as e:         # una moneda sin datos no entra en el grupo
                    self.log.warning(f"Sin velas de {other} para la rotación por fuerza: {e}")
            table = rs_allowed(closes, cfg) if closes else {}
            self._rs_cache = (last_ts, table)
            top = [k for k, v in table.items() if len(v) and bool(v.iloc[-1])]
            self.log.info(f"Rotación: las {cfg.rs_top} monedas con más fuerza ahora son {', '.join(top) or '—'}")
        return table.get(sym, pd.Series(dtype=bool))

    def _market(self, sym, last_ts):
        """Filtro de mercado para `sym` (velas de la moneda de referencia), o None si no aplica."""
        ref = market_reference(sym, self.cfg)
        if not ref or ref not in getattr(self.ex, "markets", {ref: 1}):
            return None
        cached = self._market_cache.get(ref)
        if cached and cached[0] == last_ts:
            return cached[1]
        try:
            rdf = xch.fetch_closed_candles(self.ex, ref, self.cfg.timeframe, warmup_candles(self.cfg))
        except Exception as e:                 # sin datos de la referencia: mejor no comprar
            self.log.warning(f"No se pudieron leer las velas de {ref} para el filtro de mercado: {e}")
            return pd.Series(dtype=bool)
        ok = market_ok(rdf, self.cfg)
        self._market_cache[ref] = (int(rdf["ts"].iloc[-1]), ok)
        if not bool(ok.iloc[-1]):
            self.log.info(f"Filtro de mercado: {ref} está bajo su media de {self.cfg.market_filter_ma} velas; "
                     f"no se abren compras en otras monedas.")
        return ok

    def step(self):
        cfg, s, b = self.cfg, self.state, self.broker
        self.prices = {sym: float(retry(self.ex.fetch_ticker, sym)["last"]) for sym in cfg.symbols}

        eq = b.equity(self.prices)
        if s["start_equity"] is None:
            s["start_equity"] = eq
        if cfg.max_drawdown and eq < s["start_equity"] * (1 - cfg.max_drawdown):
            for sym in list(s["positions"]):
                self._close(sym, self.prices[sym], "interruptor de drawdown")
            s["halted"], s["running"] = True, False
            self.notify(f"⛔ Capital {eq:.2f} por debajo del límite de seguridad. Bot detenido. "
                   f"Revisa qué ha pasado antes de reactivarlo.", cfg)
            return

        for sym in cfg.symbols:
            self._manage(sym, self.prices[sym])

        eq = self.last_equity = b.equity(self.prices)
        hist = s["equity_history"]
        if not hist or time.time() - hist[-1][0] >= 3600:
            hist.append([int(time.time()), round(eq, 2)])
            del hist[:-2000]
        self._daily_summary(eq)
        self.last_cycle, self.last_error = now_iso(), None
        self.last_cycle_ts = time.time()

    def _daily_summary(self, eq):
        s = self.state
        today = datetime.now(timezone.utc).date().isoformat()
        if s["last_summary"] == today:
            return
        s["last_summary"] = today
        pos = ", ".join(f"{sym} {self.prices[sym] / p['entry'] - 1:+.2%}" for sym, p in s["positions"].items())
        self.notify(f"📊 Resumen diario | capital {eq:.2f} ({eq / s['start_equity'] - 1:+.2%} desde el inicio) | "
               f"{'posiciones: ' + pos if pos else 'sin posiciones'}", self.cfg)

    def reconcile(self):
        """Al arrancar en real: comprueba que lo que cree el bot coincide con la cuenta."""
        b, s = self.broker, self.state
        if not b.live:
            return
        for sym, pos in list(s["positions"].items()):
            fill = b.stop_fill(sym, pos)
            if fill:
                self._close(sym, fill, "stop loss (exchange, con el bot parado)", already_sold=True)
            elif b.base_total(sym) < pos["qty"] * 0.5:
                price = float(retry(self.ex.fetch_ticker, sym)["last"])
                s["positions"].pop(sym)
                self._append_trade({"entrada": pos.get("entry_time"), "salida": now_iso(), "par": sym,
                              "precio_entrada": pos["entry"], "precio_salida": price, "cantidad": pos["qty"],
                              "motivo": "cerrada fuera del bot", "pnl_pct": round(price / pos["entry"] - 1, 5),
                              "pnl_usdt": round(pos["qty"] * (price - pos["entry"]), 2), "modo": self.cfg.mode})
                self.notify(f"⚠️ La posición de {sym} ya no está en la cuenta (¿vendida a mano?). "
                       f"Se da por cerrada.", self.cfg)
            elif self.cfg.exchange_stops and not pos.get("stop_order"):
                stop, _, _ = exit_levels(pos["entry"], pos["peak"], pos["atr"], self.cfg, pos.get("kind", "trend"))
                pos["stop_order"] = b.place_stop(sym, pos["qty"], stop)

    # --- control (panel / consola) ---
    def is_running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self, background: bool = True):
        with self.lock:
            if self.is_running():
                return
            if self.state["halted"]:
                raise RuntimeError("El bot está detenido por el interruptor de seguridad. Reactívalo primero.")
            licensing.require(self.cfg.mode, self.cfg.testnet)
            if self.broker is None:
                self.connect()
            self.reconcile()
            self.state["running"] = True
            save_state(self.state, self.files.state)
            self._stop_event = threading.Event()
        self.notify(f"🤖 Valorize Bot iniciado | {getattr(self.ex, 'name', self.cfg.exchange)} | {', '.join(self.cfg.symbols)} {self.cfg.timeframe} | {describe(self.cfg)} | "
               f"modo {self.cfg.mode}{' (testnet)' if self.cfg.testnet else ''}", self.cfg)
        self.started_ts = time.time()
        if background:
            self.thread = threading.Thread(target=self._loop, name="bot", daemon=True)
            self.thread.start()
        else:
            self.thread = threading.current_thread()
            self._loop()

    def _loop(self):
        while not self._stop_event.is_set() and not self.state["halted"]:
            with self.lock:
                try:
                    self.step()
                except Exception as e:      # errores de red, etc.: se registra y se reintenta
                    self.last_error = f"{type(e).__name__}: {e}"
                    self.log.exception(f"Error en el ciclo: {e}")
                save_state(self.state, self.files.state)
            self._stop_event.wait(self.cfg.poll_seconds)

    def stop(self, notify_user: bool = True):
        self._stop_event.set()
        with self.lock:
            self.state["running"] = False
            save_state(self.state, self.files.state)
        if notify_user:
            self.notify("■ Valorize Bot parado.", self.cfg)

    def close_position(self, sym):
        with self.lock:
            if sym not in self.state["positions"]:
                raise ValueError(f"No hay posición abierta en {sym}")
            if self.broker is None:
                self.connect()
            price = float(retry(self.ex.fetch_ticker, sym)["last"])
            self._close(sym, price, "cierre manual")
            save_state(self.state, self.files.state)

    def resume_after_halt(self):
        with self.lock:
            self.state["halted"] = False
            self.state["start_equity"] = None      # el nuevo punto de partida es el capital actual
            save_state(self.state, self.files.state)
        self.notify("Interruptor de seguridad reactivado manualmente.", self.cfg)

    # --- información para el panel ---
    def refresh_prices(self):
        """Actualiza precios aunque el bot esté parado (para el panel)."""
        with self.lock:
            if self.broker is None:
                self.connect()
            self.prices = {sym: float(retry(self.ex.fetch_ticker, sym)["last"]) for sym in self.cfg.symbols}
            self.last_equity = self.broker.equity(self.prices)

    def snapshot(self) -> dict:
        cfg, s = self.cfg, self.state
        positions = []
        for sym, p in s["positions"].items():
            price = self.prices.get(sym, p["entry"])
            stop, tp, kind = exit_levels(p["entry"], max(p["peak"], price), p["atr"], cfg, p.get("kind", "trend"))
            value = p["qty"] * price * (1 - cfg.fee)
            positions.append({"symbol": sym, "qty": p["qty"], "entry": p["entry"], "price": price,
                              "pnl_pct": price / p["entry"] - 1, "pnl_usdt": value - p.get("spent", p["qty"] * p["entry"]),
                              "stop": stop, "stop_kind": kind, "tp": tp, "entry_time": p.get("entry_time"),
                              "exchange_stop": bool(p.get("stop_order"))})
        cash = s["paper_usdt"] if cfg.mode == "paper" else None
        equity = None
        if cfg.mode == "paper":
            equity = cash + sum(x["qty"] * x["price"] for x in positions)
        else:
            equity = self.last_equity or (s["equity_history"][-1][1] if s["equity_history"] else None)
        trades = read_trades(self.files.trades)
        pnl_closed = sum(float(t["pnl_usdt"] or 0) for t in trades)
        wins = sum(1 for t in trades if float(t["pnl_pct"] or 0) > 0)
        start = s["start_equity"] or (cfg.paper_balance if cfg.mode == "paper" else None)
        return {
            "mode": cfg.mode, "testnet": cfg.testnet, "running": self.is_running(), "halted": s["halted"],
            "exchange": cfg.exchange, "exchange_name": getattr(self.ex, "name", None) or cfg.exchange,
            "quote": cfg.quote,
            "exchange_stops_supported": bool(self.ex is not None and xch.supports_exchange_stops(self.ex)),
            "symbols": list(cfg.symbols), "timeframe": cfg.timeframe, "strategy": describe(cfg),
            "equity": equity, "start_equity": start,
            "pnl_total_pct": (equity / start - 1) if equity and start else None,
            "cash": cash, "positions": positions, "max_positions": cfg.max_open_positions,
            "trades_count": len(trades), "win_rate": wins / len(trades) if trades else None,
            "pnl_closed": pnl_closed, "prices": self.prices, "signals": self.signals,
            "regimes": self.regimes, "explain": self.explain,
            "last_cycle": self.last_cycle, "last_error": self.last_error,
            "equity_history": s["equity_history"][-500:], "now": now_iso(),
            "license": licensing.status(),
            "settings": {"risk_per_trade": cfg.risk_per_trade, "max_drawdown": cfg.max_drawdown,
                         "exchange_stops": cfg.exchange_stops, "poll_seconds": cfg.poll_seconds},
        }


# ---------- consola ----------
def show_status(cfg=CONFIG):
    s = load_state(cfg)
    print(f"Configuración: {cfg.exchange} | {', '.join(cfg.symbols)} {cfg.timeframe} | {describe(cfg)} | modo {cfg.mode}")
    if s["halted"]:
        print("⛔ DETENIDO por el interruptor de seguridad (reactívalo desde el panel)")
    if not s["positions"]:
        print("Sin posiciones abiertas")
    for sym, p in s["positions"].items():
        stop, tp, kind = exit_levels(p["entry"], p["peak"], p["atr"], cfg, p.get("kind", "trend"))
        print(f"Posición {sym}: {p['qty']:.6f} desde {p['entry']:.2f} (máx. {p['peak']:.2f}) "
              f"abierta {p.get('entry_time')} UTC" + (f" | {kind}: {stop:.2f}" if stop else ""))
    if cfg.mode == "paper":
        print(f"Saldo simulado disponible: {s['paper_usdt']:.2f} {cfg.quote}")
    trades = read_trades()
    if trades:
        wins = sum(1 for t in trades if float(t["pnl_pct"]) > 0)
        total = sum(float(t["pnl_usdt"]) for t in trades)
        print(f"Operaciones cerradas: {len(trades)} | acierto {wins / len(trades):.0%} | resultado {total:+.2f} {cfg.quote}")
        print("\nÚltimas operaciones:")
        print(f"  {'salida (UTC)':<17} {'par':<10} {'entrada':>10} {'salida':>10}  {'motivo':<20} {'resultado':>9} {cfg.quote:>8}")
        for t in trades[-5:]:
            print(f"  {t['salida'][:16]:<17} {t['par']:<10} {float(t['precio_entrada']):>10.2f} "
                  f"{float(t['precio_salida']):>10.2f}  {t['motivo'][:20]:<20} {float(t['pnl_pct']):>+9.2%} "
                  f"{float(t['pnl_usdt']):>+8.2f}")


def main():
    p = argparse.ArgumentParser(description="Valorize Bot (consola)")
    p.add_argument("--status", action="store_true", help="muestra el estado y sale")
    if p.parse_args().status:
        return show_status()
    setup_logging()
    engine = Engine()
    try:
        engine.start(background=False)
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:
        raise SystemExit(str(e))
    finally:
        if engine.broker is not None:
            engine.stop()


if __name__ == "__main__":
    main()
