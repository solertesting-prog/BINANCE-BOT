"""Resumen semanal por Telegram.

Cada lunes a partir de las 9:00 (hora de Madrid) el panel envía al chat de los avisos un
resumen de los últimos 7 días: capital, resultado de la semana y desde el inicio, operaciones
cerradas y comparación con comprar y mantener BTC. También se puede pedir con /resumen.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

import requests

import bot
import config as C
import telegram_setup

log = logging.getLogger("bot")
SENT_FILE = C.ROOT / "resumen_enviado.txt"


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Madrid")
    except Exception:                       # Windows sin datos de zonas horarias
        return timezone(timedelta(hours=1))


def _ts(text: str) -> float:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _n(v, d=2):
    return f"{v:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _pct(v):
    return "—" if v is None else f"{v * 100:+.2f} %".replace(".", ",")


def btc_change(data_ex, quote: str, t0: float, t1: float):
    """Variación de BTC entre t0 y t1 (comprar y mantener)."""
    sym = f"BTC/{quote}"
    rows = bot.retry(data_ex.fetch_ohlcv, sym, "1h", since=int(t0 * 1000), limit=200)
    rows = [r for r in rows if r[0] / 1000 <= t1]
    return rows[-1][4] / rows[0][1] - 1 if len(rows) >= 2 else None


def texto(engine, data_ex=None, now: float = None, dias: int = 7) -> str:
    now = now or time.time()
    t0 = now - dias * 86400
    s = engine.snapshot()
    hist = engine.state.get("equity_history") or []
    antes = [v for t, v in hist if t <= t0]
    inicio_semana = antes[-1] if antes else (hist[0][1] if hist else None)
    semana = s["equity"] / inicio_semana - 1 if inicio_semana else None
    cerradas = [t for t in bot.read_trades(engine.files.trades) if _ts(t.get("salida")) >= t0]
    ganadas = sum(1 for t in cerradas if float(t.get("pnl_pct") or 0) > 0)
    resultado = sum(float(t.get("pnl_usdt") or 0) for t in cerradas)
    btc = None
    if data_ex is not None:
        try:
            btc = btc_change(data_ex, s["quote"], t0, now)
        except Exception as e:
            log.debug(f"Resumen: sin precio de BTC ({e})")
    modo = "simulado" if s["mode"] == "paper" else ("testnet" if s.get("testnet") else "REAL")
    q = s["quote"]
    lineas = [
        f"📊 Resumen de los últimos {dias} días · Valorize Bot ({modo})",
        f"Capital: {_n(s['equity'])} {q}",
        f"Esta semana: {_pct(semana)} · Desde el inicio: {_pct(s.get('pnl_total_pct'))}",
        f"Operaciones cerradas: {len(cerradas)}" + (f" ({ganadas} con beneficio) · {resultado:+.2f} {q}".replace(".", ",") if cerradas else ""),
        f"Posiciones abiertas: {len(s['positions'])}/{s['max_positions']}",
    ]
    if btc is not None:
        comp = ""
        if semana is not None:
            comp = " → el bot va por delante" if semana > btc else (" → BTC va por delante" if semana < btc else "")
        lineas.append(f"BTC (comprar y mantener): {_pct(btc)}{comp}")
    if s.get("halted"):
        lineas.append("⛔ El bot está detenido por seguridad.")
    elif not s.get("running"):
        lineas.append("⏸ El bot está parado.")
    return "\n".join(lineas)


def maybe_send(app, now: float = None) -> bool:
    """Envía el resumen una vez por semana: el lunes a partir de las 9:00 (Madrid)."""
    token, chat = telegram_setup.saved()
    if not (token and chat):
        return False
    dt = datetime.fromtimestamp(now or time.time(), _tz())
    if dt.weekday() != 0 or dt.hour < 9:
        return False
    semana = dt.strftime("%G-W%V")
    try:
        if SENT_FILE.read_text(encoding="utf-8").strip() == semana:
            return False
    except FileNotFoundError:
        pass
    msg = texto(app.engine, getattr(app, "data_ex", None), now=now)
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", data={"chat_id": chat, "text": msg}, timeout=15)
    if r.ok:
        SENT_FILE.write_text(semana, encoding="utf-8")
        log.info("Resumen semanal enviado por Telegram")
        return True
    log.warning(f"No se pudo enviar el resumen semanal: HTTP {r.status_code}")
    return False
