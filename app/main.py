"""Public read-only dashboard; automated PAPER trading only. No wallet or order endpoints."""
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app.integrations.gmgn import fetch_rank, fetch_token_price, fetch_token_market_cap, fetch_market_observation
from app.trading.paper import PaperAccount
from app.trading.adaptive import evaluate as evaluate_learning
from app.trading.spot_monitor import record as record_spot, analyze as analyze_spot
from app.integrations.candles import fetch_minute_candles, classify as classify_candles, ohlcv_metrics

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="GMGN Trader Paper", docs_url=None, redoc_url=None, openapi_url=None)
BASE = Path(__file__).resolve().parent
app.mount("/assets", StaticFiles(directory=BASE / "static"), name="assets")
LOCK = threading.RLock()
ACCOUNT = PaperAccount()
PAPER_SETTINGS = {"operation_usd":20.0,"stop_pct":0.0,"target_pct":0.0}
INITIAL_CAPITAL = 100.0
EXTERNAL_FUNDING = 0.0
STATE_FILE = Path(os.getenv("PAPER_STATE_FILE", "/tmp/gmgn_paper_state.json"))
MARKET = {"connected": False, "last_check": None, "last_success": None, "errors": {},
          "tokens": [], "cycles": 0, "phase": "iniciando", "chain_status": {}, "paper_enabled": True, "paper_note": "Simulação com preços indicativos, taxas e slippage estimados."}
LAST_PRICES = {}
EXIT_PRIORITY = threading.Event()
EXIT_QUOTE_FAILURE = threading.Event()
LAST_MARKET_CAPS = {}
RADAR_PROCESS = None
RADAR_SIGNAL_FILE = Path(os.getenv('RADAR_SIGNAL_FILE','/tmp/gmgn_radar_signals.jsonl'))
RADAR_SIGNAL_OFFSET = 0
SIGNAL_STATS = {"received":0,"bought":0,"skipped":0,"last_error":None,"last_signal":None}


def valid_price(v):
    try:
        f = float(v)
        return f if 0 < f < 1e12 and f == f else None
    except (ValueError, TypeError, OverflowError):
        return None

def restore():
    """Restore a conservative journal snapshot when present; no secrets stored."""
    try:
        from app.trading.paper import Position
        d = json.loads(STATE_FILE.read_text())
        global INITIAL_CAPITAL, EXTERNAL_FUNDING
        # Legacy snapshots increased initial_capital on automatic deposits.
        EXTERNAL_FUNDING = float(d.get("external_funding_usd", max(0.0, float(d.get("initial_capital", 100.0)) - 100.0)))
        INITIAL_CAPITAL = 100.0
        if "operation_usd" in d.get("paper_settings", {}):
            PAPER_SETTINGS["operation_usd"] = float(d["paper_settings"]["operation_usd"])
        ACCOUNT.cash_usd = float(d["cash"])
        ACCOUNT.positions = {k: Position(**v) for k, v in d["positions"].items()}
        ACCOUNT.events = d["events"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.warning("Paper snapshot restore unavailable: %s; path=%s", type(exc).__name__, STATE_FILE)
    else:
        logging.info("Paper snapshot restored positions=%s events=%s", len(ACCOUNT.positions), len(ACCOUNT.events))

def save():
    from dataclasses import asdict
    data = {"initial_capital": INITIAL_CAPITAL, "external_funding_usd": EXTERNAL_FUNDING, "cash": ACCOUNT.cash_usd,
            "positions": {k: asdict(v) for k, v in ACCOUNT.positions.items()},
            "events": ACCOUNT.events, "paper_settings":dict(PAPER_SETTINGS)}
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(STATE_FILE)
    except OSError as exc:
        logging.warning("Paper state not persisted: %s", type(exc).__name__)

def pumpfun_confirmed(token):
    """Ranking alone cannot establish Pump.fun provenance; do not trade SOL without proof."""
    return str(token.get("source") or "").lower() in ("pump.fun", "pumpfun")

def eligible(t):
    """Conservative Telegram Radar-inspired paper entries; unknown data cannot pass."""
    price = valid_price(t.get("price"))
    liquidity = valid_price(t.get("liquidity"))
    volume = valid_price(t.get("volume_1h"))
    buys = t.get("buys_1h")
    sells = t.get("sells_1h")
    change = t.get("change_1h")
    age = t.get("age_hours")
    if not all((price, liquidity, volume)):
        return False
    if t.get("chain") == "sol":
        # No simulated SOL purchase until Pump.fun origin is verified.
        return False
    if t.get("chain") != "eth":
        return False
    if liquidity < 20000 or volume < 30000 or volume / liquidity > 20:
        return False
    if buys is None or sells is None or change is None or age is None:
        return False
    if buys < 30 or sells < 10 or buys < sells * 1.15:
        return False
    if age < 10 / 60 or age > 24:
        return False
    if change < 3 or change > 65:
        return False
    return True

def poll():
    restore()
    logging.info("GMGN paper worker started; key configured=%s", bool(os.getenv("GMGN_API_KEY")))
    while True:
        cycle_started = time.monotonic()
        tokens, errors, chain_status = [], {}, {} 
        with LOCK:
            MARKET["phase"] = "consultando GMGN"
            MARKET["last_check"] = datetime.now(timezone.utc).isoformat()
        for chain in ("sol",):
            try:
                found = fetch_rank(chain, limit=30)
                tokens.extend(found)
                chain_status[chain] = {"ok": True, "tokens": len(found)}
                logging.info("GMGN %s returned %s tokens", chain, len(found))
            except Exception as exc:
                errors[chain] = str(exc)[:160]
                chain_status[chain] = {"ok": False, "error": errors[chain]}
                logging.warning("GMGN %s failed: %s", chain, errors[chain])
        now = datetime.now(timezone.utc).isoformat()
        with LOCK:
            MARKET.update(connected=bool(tokens), last_check=now, errors=errors,
                          chain_status=chain_status, phase=("monitorando" if tokens else "erro na integração"),
                          tokens=tokens[:200], cycles=MARKET["cycles"] + 1)
            if tokens:
                MARKET["last_success"] = now
            current = {}
            for t in tokens:
                price = valid_price(t.get("price"))
                if price:
                    current[t["chain"] + ":" + t["address"]] = price
            # Network I/O must happen outside LOCK: a separate exit worker
            # monitors open positions frequently and independently.
            LAST_PRICES.update(current)
            for t in tokens:
                if valid_price(t.get("price")):
                    record_spot(t["chain"], t["address"], t["price"], t.get("volume_1h"))
            for t in tokens:
                mc=valid_price(t.get("market_cap"))
                if mc: LAST_MARKET_CAPS[t["chain"]+":"+t["address"]]=mc
            # Conservative Telegram-inspired screening;
            save()

        elapsed = time.monotonic() - cycle_started
        logging.info("GMGN RANK cycle finished elapsed=%.1fs tokens=%s next_in=%.1fs", elapsed, len(tokens), max(0, 300 - elapsed))
        time.sleep(max(0, 300 - elapsed))



def monitor_spot_prices():
    """Observe at most four ranked tokens per minute; no automatic paper entries."""
    while True:
        started = time.monotonic()
        try:
            with LOCK:
                ranked = list(MARKET.get("tokens") or [])
            # Track a stable, bounded watchlist: two top-ranked per network.
            # Repeated minute observations are required for 5/10/15m comparisons.
            batch = []
            for chain in ("sol",):
                batch.extend([t for t in ranked if t.get("chain") == chain and t.get("address") and valid_price(t.get("price")) and (valid_price(t.get("liquidity")) or 0) >= 12000][:2])
            if batch and not EXIT_PRIORITY.is_set() and not EXIT_QUOTE_FAILURE.is_set():
                for token in batch:
                    if EXIT_PRIORITY.is_set() or EXIT_QUOTE_FAILURE.is_set():
                        break
                    chain, address = token["chain"], token["address"]
                    observation = fetch_market_observation(chain, address)
                    if not observation:
                        logging.info("SPOT MONITOR unavailable %s:%s", chain, address[:8])
                        continue
                    result = record_spot(chain, address, observation.get("price"), observation.get("volume_1h"))
                    if result:
                        logging.info("SPOT MONITOR %s:%s %s", chain, address[:8], result)
        except Exception:
            logging.exception("SPOT MONITOR error")
        time.sleep(max(0, 60 - (time.monotonic() - started)))


def monitor_ohlcv():
    """Low-frequency, observational OHLCV on top GMGN candidates only."""
    while True:
        started = time.monotonic()
        try:
            with LOCK:
                ranked = list(MARKET.get("tokens") or [])
            # One candidate per network, not every token; each needs a valid price
            # and sufficient reported liquidity before spending public API quota.
            candidates = []
            for chain in ("sol",):
                selected = next((t for t in ranked if t.get("chain") == chain
                                 and t.get("address") and valid_price(t.get("price"))
                                 and (valid_price(t.get("liquidity")) or 0) >= 20000), None)
                if selected:
                    candidates.append(selected)
            for token in candidates:
                if EXIT_PRIORITY.is_set() or EXIT_QUOTE_FAILURE.is_set():
                    logging.info("OHLCV deferred: exit quote priority")
                    break
                chain, address = token["chain"], token["address"]
                candles = fetch_minute_candles(address, limit=20, chain=chain)
                patterns = classify_candles(candles)
                logging.info("OHLCV OBSERVE %s:%s closed_candles=%s patterns=%s metrics=%s",
                             chain, address[:8], len(candles), patterns, ohlcv_metrics())
        except Exception:
            logging.exception("OHLCV monitor failed")
        # One observational candidate every 30 minutes; exits remain independent.
        time.sleep(max(0, 1800 - (time.monotonic() - started)))


def monitor_post_exit():
    """Bounded 30-minute counterfactual observation; never places orders."""
    watched = {}
    seen = set()
    while True:
        started = time.monotonic()
        try:
            with LOCK:
                events = list(ACCOUNT.events[-200:])
            now = time.time()
            for event in events:
                if event.get("action") != "PAPER_SELL" or event.get("fraction") != 1:
                    continue
                key = event.get("token")
                stamp = event.get("timestamp")
                try:
                    age = now - datetime.fromisoformat(stamp).timestamp()
                except (ValueError, TypeError):
                    continue
                identity = (key, stamp)
                if not key or not 0 <= age < 1800 or identity in seen or len(watched) >= 6:
                    continue
                base = valid_price(event.get("observed_price"))
                if not base:
                    continue
                seen.add(identity)
                watched[identity] = {"base": base, "peak": base, "low": base, "last": None, "samples": 0, "until": now + 1800 - age}
            for identity, item in list(watched.items()):
                key, stamp = identity
                if time.time() >= item["until"]:
                    logging.info("POST EXIT REVIEW %s exit_at=%s samples=%s peak_change_pct=%s low_change_pct=%s last_change_pct=%s",
                                 key, stamp, item["samples"],
                                 round(100*(item["peak"]/item["base"]-1), 2) if item["samples"] else None,
                                 round(100*(item["low"]/item["base"]-1), 2) if item["samples"] else None,
                                 round(100*(item["last"]/item["base"]-1), 2) if item["last"] else None)
                    del watched[identity]
                    continue
                chain, address = key.split(":", 1)
                if EXIT_PRIORITY.is_set() or EXIT_QUOTE_FAILURE.is_set():
                    continue
                observation = fetch_market_observation(chain, address)
                price = valid_price((observation or {}).get("price"))
                if price:
                    item["peak"] = max(item["peak"], price)
                    item["low"] = min(item["low"], price)
                    item["last"] = price
                    item["samples"] += 1
            if len(seen) > 1000:
                seen = set(watched)
        except Exception:
            logging.exception("POST EXIT monitor failed")
        time.sleep(max(0, 300 - (time.monotonic()-started)))


def monitor_exits():
    """Check live indicative spot prices repeatedly; no candle-close dependency."""
    interval = 60.0
    while True:
        cycle_started = time.monotonic()
        try:
            with LOCK:
                keys = list(ACCOUNT.positions)
            EXIT_PRIORITY.set()
            quote_failed = False
            for key in keys:
                try:
                    chain, address = key.split(":", 1)
                    observation = fetch_market_observation(chain, address)
                    price = valid_price(observation.get("price")) if observation else None
                    if price is None:
                        quote_failed = True
                        EXIT_QUOTE_FAILURE.set()
                        logging.warning("PAPER MARK unavailable %s; adaptive exit not evaluated, position remains unprotected", key)
                        continue
                    record_spot(chain, address, price)
                    candle_patterns = []  # No OHLCV source: never invent candle patterns.
                    if candle_patterns:
                        observation = dict(observation or {}, candle_patterns=candle_patterns)
                    with LOCK:
                        LAST_PRICES[key] = price
                        if key in ACCOUNT.positions:
                            event = ACCOUNT.evaluate_exit(key, price, observation)
                            save()  # Persist adaptive trailing state on every observation.
                            if event:
                                logging.info("PAPER EXIT %s reason=%s pnl_usd=%s pnl_pct=%s entry=%s exit=%s exit_at=%s observed=%s score=%s migration=%s",
                                             key, event.get("exit_reason"), event.get("realized_pnl_usd"),
                                             event.get("realized_pnl_pct"), event.get("entry_price"),
                                             event.get("exit_price"), event.get("timestamp"),
                                             event.get("observed_price"), event.get("entry_score"),
                                             event.get("migration_status"))
                                save()
                except Exception:
                    quote_failed = True
                    EXIT_QUOTE_FAILURE.set()
                    logging.exception("PAPER EXIT monitor error for %s", key)
            if not quote_failed:
                EXIT_QUOTE_FAILURE.clear()
        except Exception:
            EXIT_QUOTE_FAILURE.set()
            logging.exception("PAPER EXIT monitor loop error")
        finally:
            EXIT_PRIORITY.clear()
        elapsed = time.monotonic() - cycle_started
        # Faster checks only while exposed; scale interval with position count.
        with LOCK:
            active_count = len(ACCOUNT.positions)
        interval = max(15.0, active_count * 12.0) if active_count else 60.0
        wait_seconds = max(0, interval - elapsed)
        logging.info("PAPER EXIT spot cycle finished positions=%s elapsed=%.1fs next_in=%.1fs",
                     len(keys) if "keys" in locals() else 0, elapsed, wait_seconds)
        time.sleep(wait_seconds)


def buy_every_alert(key,chain,price,market_cap=None,score=None,migration_status="nao_verificada",migration_age_minutes=None,entry_patterns=None,reversal_floor=None):
    """Independent $20 paper position for each alerted token; virtual funding is explicit."""
    from app.trading.paper import Position
    notional=PAPER_SETTINGS["operation_usd"]
    fee=notional*ACCOUNT.fee_pct/100
    required=notional+fee
    # Never silently inject fictional funds. Starting balance remains US$100.
    if ACCOUNT.cash_usd < required:
        raise ValueError("saldo fictício insuficiente; nenhuma compra ou depósito automático")
    execution_price=price*(1+ACCOUNT.slippage_pct/100)
    if reversal_floor is not None and not (0 < reversal_floor < price):
        raise ValueError("fundo da reversão inválido")
    ACCOUNT.cash_usd-=required
    ACCOUNT.positions[key]=Position(key,chain,notional/execution_price,execution_price,required,datetime.now(timezone.utc).isoformat(),entry_market_cap=market_cap,stop_pct=PAPER_SETTINGS["stop_pct"],target_pct=PAPER_SETTINGS["target_pct"],entry_score=score,migration_status=migration_status,migration_age_minutes=migration_age_minutes,entry_patterns=list(entry_patterns or []),reversal_floor=reversal_floor, dynamic_stop_price=reversal_floor * 0.99 if reversal_floor is not None else None, exit_strategy="spot_reversal_v1" if reversal_floor is not None else "adaptive_v3_dynamic")
    event={"action":"PAPER_BUY","token":key,"network":chain,"notional_usd":notional,"fee_usd":fee,"entry_price":execution_price,"entry_patterns":list(entry_patterns or []),"timestamp":datetime.now(timezone.utc).isoformat()}
    ACCOUNT.events.append(event)
    return event

def assess_paper_entry(signal, observation):
    """Spot-only confirmation. No synthetic candles or chart-pattern claims."""
    quote = valid_price((observation or {}).get("price"))
    signal_price = valid_price(signal.get("price"))
    liquidity = valid_price((observation or {}).get("liquidity"))
    if not quote or not signal_price:
        return None, "cotação atual indisponível; entrada adiada"
    if liquidity is None or liquidity < 12000:
        return None, "liquidez atual insuficiente ou não verificada (mínimo US$ 12 mil)"
    buy_vol = (observation or {}).get("buy_volume_1m")
    sell_vol = (observation or {}).get("sell_volume_1m")
    if isinstance(buy_vol, (int, float)) and isinstance(sell_vol, (int, float)) and sell_vol > max(buy_vol, 1) * 1.4:
        return None, "pressão vendedora atual"
    return quote, None


def swing_week_worker():
    """Independent 1-7 day Solana/Ethereum paper strategy; no migration gate."""
    while True:
        started = time.monotonic()
        checked = 0
        qualified = 0
        bought = 0
        try:
            from app.integrations.gmgn import fetch_token_snapshot
            for chain in ("sol",):
                candidates = fetch_rank(chain, interval="1h", limit=100)
                for t in candidates:
                    age = valid_price(t.get("age_hours"))
                    if age is None or not 24 <= age <= 168:
                        continue
                    checked += 1
                    address = t.get("address")
                    if not address:
                        continue
                    snapshot = fetch_token_snapshot(chain, address)
                    # launchpad_status may be a numeric migration state, not provenance.
                    # Swing7 paper entries do not require migration or launchpad status.
                    origin = str((snapshot or {}).get("launchpad_status") or "").lower()
                    if origin not in ("pump.fun", "pumpfun", "pump_fun"):
                        logging.info("SWING7 INFO %s:%s pumpfun_origin_unverified status=%s; paper evaluation continues", chain, address[:8], origin[:32])
                    audit = snapshot or {}
                    for metric in ("top10_ratio", "sniper_ratio", "bundler_ratio"):
                        value = audit.get(metric)
                        logging.info("SWING7 AUDIT %s:%s %s=%s", chain, address[:8], metric, "not_verified" if value is None else "%.2f%%" % (value * 100))
                    blocked = [metric for metric in ("top10_ratio", "sniper_ratio", "bundler_ratio") if audit.get(metric) is None or audit[metric] >= 0.50]
                    if blocked:
                        logging.info("SWING7 SKIP %s:%s audit_missing_or_ge_50pct=%s", chain, address[:8], ",".join(blocked))
                        continue
                    liquidity = valid_price((snapshot or {}).get("liquidity"))
                    price = valid_price((snapshot or {}).get("price"))
                    if not liquidity or liquidity < 20000 or not price:
                        logging.info("SWING7 SKIP %s:%s liquidity_or_price_unavailable liquidity=%s price=%s", chain, address[:8], liquidity, price)
                        continue
                    # Swing7 cannot confirm its chart-pattern thesis without OHLCV.
                    # Fail closed rather than silently replacing it with an untested strategy.
                    logging.info("SWING7 SKIP %s:%s reason=pattern_strategy_disabled_no_OHLCV", chain, address[:8])
                    continue
                    key = chain + ":" + address
                    with LOCK:
                        if key in ACCOUNT.positions:
                            logging.info("SWING7 SKIP %s position_already_open", key)
                            continue
                        recent_buy = False
                        for past in reversed(ACCOUNT.events):
                            if past.get("action") != "PAPER_BUY" or past.get("token") != key:
                                continue
                            try:
                                purchased_at = datetime.fromisoformat(past["timestamp"].replace("Z", "+00:00"))
                                recent_buy = (datetime.now(timezone.utc) - purchased_at).total_seconds() < 3600
                            except (KeyError, TypeError, ValueError):
                                recent_buy = True
                            break
                        if recent_buy:
                            logging.info("SWING7 SKIP %s one_hour_reentry_cooldown", key)
                            continue
                        if score <= evaluate_learning(ACCOUNT.events)["minimum_score_exclusive"]:
                            logging.info("SWING7 SKIP %s score_below_adaptive_minimum score=%s", key, score)
                            continue
                        try:
                            event = buy_every_alert(key, chain, quote, valid_price(t.get("market_cap")), score,
                                                    migration_status="not_required_swing7",
                                                    migration_age_minutes=None, entry_patterns=patterns)
                            LAST_PRICES[key] = quote
                            bought += 1
                            SIGNAL_STATS["bought"] += 1
                            MARKET.setdefault("paper_decisions", []).append({
                                "token": key, "result": "comprado", "strategy": "swing7",
                                "reason": "Swing 7 dias: liquidez, cotacao e OHLCV validados; origem nao confirmada",
                                "timestamp": datetime.now(timezone.utc).isoformat()})
                            MARKET["paper_decisions"] = MARKET["paper_decisions"][-80:]
                            save()
                            logging.info("SWING7 PAPER BUY %s age_h=%.1f score=%s patterns=%s event=%s", key, age, score, patterns, event)
                        except (ValueError, KeyError) as exc:
                            logging.info("SWING7 SKIP %s reason=%s", key, str(exc))
                    logging.info("SWING7 VERIFIED_CANDIDATE %s:%s age_h=%.1f patterns=%s price=%s", chain, address[:8], age, patterns, quote)
            logging.info("SWING7 cycle finished candidates_1to7d=%s verified=%s bought=%s elapsed=%.1fs", checked, qualified, bought, time.monotonic()-started)
        except Exception:
            logging.exception("SWING7 discovery error")
        time.sleep(max(0, 900 - (time.monotonic()-started)))


def confirm_entry_samples(signal, samples, latest):
    """Confirm a reversal using actual sequential spot observations, not candles."""
    quote, issue = assess_paper_entry(signal, latest)
    if issue:
        return None, issue
    observations = samples + [latest]
    if len(observations) < 6:
        return None, "reversão: histórico insuficiente"
    prices = [valid_price(o.get("price")) for o in observations]
    liquidities = [valid_price(o.get("liquidity")) for o in observations]
    if not all(prices) or not all(liquidities) or not latest.get("source") or any(o.get("source") != latest.get("source") for o in observations):
        return None, "reversão: dados ausentes ou fontes diferentes"
    low_index = min(range(1, len(prices)-2), key=lambda i: prices[i])
    low = prices[low_index]
    peak = max(prices[:low_index])
    drawdown = 1 - low / peak
    if not 0.25 <= drawdown <= 0.65:
        return None, "reversão: queda fora de 25-65%"
    if min(prices[low_index+1:]) <= low or not prices[-1] > prices[-2] > prices[-3] or quote < low * 1.08:
        return None, "reversão: fundo ou recuperação não confirmados"
    if liquidities[-1] < liquidities[low_index] or liquidities[-1] < liquidities[-2]:
        return None, "reversão: liquidez diminuindo"
    buy, sell = latest.get("buy_volume_1m"), latest.get("sell_volume_1m")
    previous_buy = observations[-2].get("buy_volume_1m")
    if not all(isinstance(v, (int, float)) and v >= 0 for v in (buy, sell, previous_buy)) or buy <= sell or buy <= previous_buy:
        return None, "reversão: fluxo comprador crescente não confirmado"
    for metric in ("top10_ratio", "sniper_ratio", "bundler_ratio"):
        value = latest.get(metric)
        if not isinstance(value, (int, float)) or not 0 <= value < 0.30:
            return None, "reversão: auditoria ausente ou acima do limite: " + metric
    return {"price": quote, "floor": low}, None


def signal_worker():
    """Read Telegram-approved signals promptly and explain every paper decision."""
    global RADAR_SIGNAL_OFFSET
    logging.info("Paper signal consumer started; spot reversal confirmation enabled")
    pending = {}
    while True:
        try:
            lines = []
            try:
                with RADAR_SIGNAL_FILE.open("r",encoding="utf-8") as journal:
                    journal.seek(RADAR_SIGNAL_OFFSET)
                    lines=journal.readlines()
                    RADAR_SIGNAL_OFFSET=journal.tell()
            except FileNotFoundError:
                pass
            for line in lines:
                try:
                    candidate = json.loads(line)
                    candidate_chain = candidate["chain"]
                    candidate_key = candidate_chain + ":" + candidate["address"]
                    if candidate_key in pending:
                        continue
                    if len(pending) >= 12:
                        logging.info("PAPER SKIP %s: fila de observação cheia", candidate_key)
                        SIGNAL_STATS["received"] += 1
                        SIGNAL_STATS["skipped"] += 1
                        continue
                    first = fetch_market_observation(candidate_chain, candidate["address"]) if candidate_chain == "sol" else None
                    _, issue = assess_paper_entry(candidate, first)
                    pending[candidate_key] = (candidate, [first] if first else [], time.monotonic() + (0 if issue else 60), issue)
                    logging.info("PAPER WATCH %s initial_issue=%s", candidate_key, issue)
                except Exception:
                    logging.exception("PAPER WATCH signal failed")
            ready = [(key, item) for key, item in pending.items() if time.monotonic() >= item[2]]
            for pending_key, (signal, samples, due, initial_issue) in ready:
                pending.pop(pending_key, None)
                try:
                    SIGNAL_STATS["received"] += 1
                    SIGNAL_STATS["last_signal"] = datetime.now(timezone.utc).isoformat()
                    chain=signal["chain"]
                    key=chain+":"+signal["address"]
                    price=valid_price(signal.get("price"))
                    liquidity=valid_price(signal.get("liquidity"))
                    # Spot request outside the account lock.
                    entry_patterns = ["spot_reversal"]
                    observation = fetch_market_observation(chain, signal["address"]) if not initial_issue and chain == "sol" else None
                    setup, entry_issue = (None, initial_issue) if initial_issue else confirm_entry_samples(signal, samples, observation)
                    confirmed_price = setup["price"] if setup else None
                    if entry_issue and observation and len(samples) < 29:
                        pending[pending_key] = (signal, samples + [observation], time.monotonic() + 60, None)
                        logging.info("REVERSAL WATCH %s samples=%s reason=%s", key, len(samples)+1, entry_issue)
                        continue
                    latest = observation or {}
                    first = samples[0] if samples else {}
                    logging.info("PAPER WATCH RESULT %s first=%s latest=%s issue=%s", key,
                                 {k: (first or {}).get(k) for k in ("price", "liquidity", "buy_volume_1m", "sell_volume_1m", "source")},
                                 {k: (observation or {}).get(k) for k in ("price", "liquidity", "buy_volume_1m", "sell_volume_1m", "source")}, entry_issue)
                    if confirmed_price:
                        record_spot(chain, signal["address"], confirmed_price)
                        logging.info("SPOT ENTRY HISTORY %s %s", key, analyze_spot(chain, signal["address"]))
                    reason=None
                    with LOCK:
                        if time.time()-float(signal.get("timestamp",0))>86400:
                            reason="sinal expirado"
                        elif chain != "sol":
                            reason="rede não habilitada"
                        elif not isinstance(signal.get("score"), (int, float)) or isinstance(signal.get("score"), bool) or not (evaluate_learning([e for e in ACCOUNT.events if str(e.get("token", "")).startswith(chain + ":")])["minimum_score_exclusive"] < signal["score"] <= 100):
                            reason="pontuação insuficiente: exige acima de %s/100 (aprendizado adaptativo)" % evaluate_learning([e for e in ACCOUNT.events if str(e.get("token", "")).startswith(chain + ":")])["minimum_score_exclusive"]
                        elif not price:
                            reason="preço inválido"
                        elif EXIT_QUOTE_FAILURE.is_set() or EXIT_PRIORITY.is_set():
                            reason="prioridade de proteção das posições abertas"
                        elif entry_issue:
                            reason=entry_issue
                        elif key in ACCOUNT.positions:
                            reason="posição já aberta"
                        else:
                            try:
                                event=buy_every_alert(key,chain,confirmed_price,valid_price(signal.get('market_cap')),signal.get("score"),signal.get("migration_status","nao_verificada"),signal.get("migration_age_minutes"),entry_patterns=entry_patterns,reversal_floor=setup["floor"])
                                event["reversal_floor"] = setup["floor"]
                                event["initial_stop_price"] = ACCOUNT.positions[key].dynamic_stop_price
                                ACCOUNT.positions[key].last_liquidity = valid_price(latest.get("liquidity"))
                                event["entry_score"] = signal.get("score")
                                event["entry_observation"] = {k: latest.get(k) for k in ("source", "liquidity", "buy_volume_1m", "sell_volume_1m")}
                                LAST_PRICES[key]=confirmed_price
                                if valid_price(signal.get('market_cap')):
                                    LAST_MARKET_CAPS[key]=valid_price(signal.get('market_cap'))
                                MARKET.setdefault("paper_decisions",[]).append({"token":key,"result":"comprado","reason":"Reversão spot confirmada; sem validação de velas","timestamp":datetime.now(timezone.utc).isoformat()})
                                SIGNAL_STATS["bought"] += 1
                                logging.info("PAPER BUY from Telegram Radar %s: %s entry_at=%s entry_price=%s migration_status=%s migration_age_minutes=%s score=%s",key,event,event.get("timestamp"),event.get("entry_price"),signal.get("migration_status","nao_verificada"),signal.get("migration_age_minutes"),signal.get("score"))
                                save()
                            except (ValueError,KeyError) as exc:
                                reason=str(exc)
                        if reason:
                            SIGNAL_STATS["skipped"] += 1
                            logging.info("PAPER SKIP %s: %s",key,reason)
                            MARKET.setdefault("paper_decisions",[]).append({"token":key,"result":"ignorado","reason":reason,"timestamp":datetime.now(timezone.utc).isoformat()})
                        MARKET["paper_decisions"]=MARKET.get("paper_decisions",[])[-80:]
                except Exception as exc:
                    SIGNAL_STATS["last_error"] = str(exc)[:200]
                    logging.exception("Paper signal processing FAILED: %s",type(exc).__name__)
        except FileNotFoundError:
            pass
        except Exception as exc:
            SIGNAL_STATS["last_error"] = str(exc)[:200]
            logging.exception("Signal journal processing failed")
        time.sleep(2)

@app.on_event("startup")
def startup():
    global RADAR_PROCESS
    if all(os.getenv(k) for k in ("TELEGRAM_TOKEN","TELEGRAM_CHAT_ID","GMGN_API_KEY")):
        env=dict(os.environ)
        env["RADAR_EMBEDDED"]="1"
        RADAR_PROCESS=subprocess.Popen([sys.executable,str(BASE.parent/"telegram_radar.py")],env=env)
    else:
        logging.warning("Telegram Radar inactive: configure TELEGRAM_TOKEN and TELEGRAM_CHAT_ID")
    threading.Thread(target=poll, daemon=True, name="gmgn-paper").start()
    threading.Thread(target=signal_worker, daemon=True, name="radar-signals").start()
    # Swing7 currently rejects all entries without OHLCV; avoid redundant API scans.
    logging.info("SWING7 paused: conserve API quota while OHLCV is observational")
    threading.Thread(target=monitor_exits, daemon=True, name="paper-exits").start()
    threading.Thread(target=monitor_post_exit, daemon=True, name="post-exit").start()
    threading.Thread(target=monitor_spot_prices, daemon=True, name="spot-monitor").start()

@app.middleware("http")
async def headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    return response

@app.head("/")
def root_head():
    return Response(status_code=200)

@app.get("/health")
def health():
    return {"status": "online", "mode": "paper", "real_trading": False}

@app.get("/login")
def old_login_redirect():
    return RedirectResponse("/", status_code=303)

@app.get("/", response_class=HTMLResponse)
def home():
    return (BASE / "dashboard.html").read_text(encoding="utf-8")

@app.get("/api/status")
def status():
    with LOCK:
        positions = []
        equity = ACCOUNT.cash_usd
        for key, p in ACCOUNT.positions.items():
            mark = LAST_PRICES.get(key)
            value = p.quantity * mark * (1-ACCOUNT.slippage_pct/100) * (1-ACCOUNT.fee_pct/100) if mark else None
            if value is not None:
                equity += value
            positions.append({"token": key, "network": p.network, "quantity": p.quantity,
                              "entry_price": p.entry_price, "mark_price": mark,
                              "entry_market_cap":p.entry_market_cap,"current_market_cap":LAST_MARKET_CAPS.get(key),
                              "estimated_value_usd": value, "cost_basis_usd": p.entry_cost_usd,
                              "last_mark_at":p.last_mark_at,"mark_is_stale":not p.last_mark_at or (datetime.now(timezone.utc)-datetime.fromisoformat(p.last_mark_at)).total_seconds()>60})
        token_meta = {t["chain"] + ":" + t["address"]: {"symbol": t.get("symbol"), "name": t.get("name")} for t in MARKET["tokens"]}
        for p in positions:
            p.update(token_meta.get(p["token"], {}))
            if p["mark_price"] and p["entry_price"]:
                p["change_pct"] = round((p["mark_price"] / p["entry_price"] - 1) * 100, 2)
                p["unrealized_pnl_usd"] = round(p["estimated_value_usd"] - p["cost_basis_usd"], 4)
            paper_pos = ACCOUNT.positions[p["token"]]
            p["stop_pct"] = paper_pos.stop_pct
            p["target_pct"] = paper_pos.target_pct
            p["stop_price"] = paper_pos.dynamic_stop_price
            p["exit_strategy"] = paper_pos.exit_strategy
            p["peak_price"] = paper_pos.peak_price
            p["market_signals"] = paper_pos.last_market_signals
        return {"mode": "paper", "connected_to_gmgn": MARKET["connected"],
                "trading_enabled": False, "paper_enabled": True, "networks": ["sol"], "telegram_radar_running": RADAR_PROCESS is not None and RADAR_PROCESS.poll() is None,
                "planned_risk_pct": 2, "paper_settings":dict(PAPER_SETTINGS), "learning":evaluate_learning(ACCOUNT.events), "signal_stats":dict(SIGNAL_STATS), "initial_paper_capital_usd": INITIAL_CAPITAL, "external_funding_usd": EXTERNAL_FUNDING,
                "cash_usd": round(ACCOUNT.cash_usd, 4),
                "estimated_equity_usd": round(equity, 4) if len(positions) == sum(p["estimated_value_usd"] is not None for p in positions) else None,
                "positions": positions, "trades": ACCOUNT.events,
                "by_network": {chain: {
                    "positions": [p for p in positions if p["network"] == chain],
                    "trades": [e for e in ACCOUNT.events if str(e.get("token", "")).startswith(chain + ":")],
                    "learning": evaluate_learning([e for e in ACCOUNT.events if str(e.get("token", "")).startswith(chain + ":")])
                } for chain in ("sol", "eth")},
                "market": dict(MARKET), "paper_decisions": MARKET.get("paper_decisions",[])[-30:], "timestamp": datetime.now(timezone.utc).isoformat(),
                "warning": "Dados indicativos; liquidez, preço e execução não garantidos. Estado local pode ser perdido ao reiniciar o Render."}


@app.post("/api/paper/settings")
async def update_paper_settings(request: Request):
    """Update only the paper buy amount; adaptive exits are managed by the engine."""
    origin=request.headers.get("origin","")
    host=request.headers.get("host","")
    if not origin or origin not in ("https://"+host,"http://"+host):
        return JSONResponse({"error":"Origem não autorizada"},status_code=403)
    if request.headers.get("content-type","").split(";")[0].strip()!="application/json":
        return JSONResponse({"error":"JSON obrigatório"},status_code=415)
    if int(request.headers.get("content-length") or "0")>1024:
        return JSONResponse({"error":"Dados muito grandes"},status_code=413)
    try:
        from math import isfinite
        data=await request.json()
        settings={"operation_usd":float(data["operation_usd"])}
        if not all(isfinite(v) for v in settings.values()):
            raise ValueError()
        if not (1<=settings["operation_usd"]<=10000):
            raise ValueError()
    except (ValueError,TypeError,KeyError,AttributeError):
        return JSONResponse({"error":"Use valor por operação entre US$ 1 e US$ 10.000"},status_code=400)
    with LOCK:
        PAPER_SETTINGS.update(settings)
        save()
    return {"ok":True,"paper_settings":dict(PAPER_SETTINGS),"notice":"Novas compras usarão o valor definido; saídas permanecem automáticas."}

@app.post("/api/paper/reset")
async def reset_paper(request: Request):
    """Confirmed reset of the public paper portfolio."""
    global INITIAL_CAPITAL, EXTERNAL_FUNDING
    origin = request.headers.get("origin", "")
    host = request.headers.get("host", "")
    if not origin or origin not in ("https://" + host, "http://" + host):
        return JSONResponse({"error": "Origem não autorizada"}, status_code=403)
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        return JSONResponse({"error": "JSON obrigatório"}, status_code=415)
    if int(request.headers.get("content-length") or "0") > 1024:
        return JSONResponse({"error": "Dados muito grandes"}, status_code=413)
    try:
        payload = await request.json()
        amount = float(payload.get("capital_usd"))
        confirmed = payload.get("confirm_reset") is True
        from math import isfinite
        if not confirmed or not isfinite(amount) or amount != 100.0:
            raise ValueError("Capital inválido ou redefinição não confirmada")
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"error": "O capital inicial é fixo em US$ 100; confirme a redefinição"}, status_code=400)
    with LOCK:
        INITIAL_CAPITAL = 100.0
        EXTERNAL_FUNDING = 0.0
        ACCOUNT.cash_usd = INITIAL_CAPITAL
        ACCOUNT.positions.clear()
        ACCOUNT.events.clear()
        save()
    return {"ok": True, "initial_paper_capital_usd": INITIAL_CAPITAL,
            "notice": "Carteira fictícia reiniciada; operações anteriores apagadas"}
