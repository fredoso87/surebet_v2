#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import time
import logging
from datetime import datetime, timedelta
import requests
import psycopg2
import psycopg2.extras

# ---------------------------------
# CONFIG
# ---------------------------------
LSPORTS_USER = "TU_USER"
LSPORTS_API_KEY = "TU_API_KEY_LSPORTS"
LSPORTS_URL_PREMATCH = "https://api.lsports.eu/OddsService/GetOdds"
LSPORTS_URL_LIVE     = "https://api.lsports.eu/OddsService/GetLiveOdds"

TG_TOKEN = "8252990863:AAEAN1qEh8xCwKT6-61rA1lp8nSHrHSFQLc"
TG_CHAT  = "1206397833"

PG_HOST = "dpg-d4b25nggjchc73f7d1o0-a"
PG_PORT = 5432
PG_DB   = "surebet_db"
PG_USER = "surebet_db_user"
PG_PASS = "bphDIBxCdPckefLT0SIOpB2WCEtiCCMU"

BASE_STAKE = 500.0
CURRENCY   = "PEN"
INSERT_HOUR = 10
MIN_PROFIT_PERCENT_BIG = 0.02   # 2% mínimo para ligas/bookmakers grandes
MIN_PROFIT_PERCENT_SMALL = 0.03 # 3% mínimo para ligas/bookmakers menores
MAX_STAKE = 1000.0              # stake máximo permitido
POLL_SECONDS = 300              # consulta live cada 5 minutos

BIG_BOOKMAKERS = {"Bet365", "William Hill", "Pinnacle", "Unibet", "Betfair"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler("surebet.log"),
        logging.StreamHandler()
    ]
)

# ---------------------------------
# DB
# ---------------------------------
def db():
    return psycopg2.connect(
        host=PG_HOST, port=PG_PORT, database=PG_DB, user=PG_USER, password=PG_PASS
    )

def db_exec(query, params=(), fetch=False):
    conn = db()
    try:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(query, params)
                if fetch:
                    return cur.fetchall()
    finally:
        conn.close()

# ---------------------------------
# TELEGRAM
# ---------------------------------
def send_telegram(message: str):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    payload = {"chat_id": TG_CHAT, "text": message}
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code != 200:
            logging.warning(f"Telegram error: {r.text}")
    except Exception as e:
        logging.error(f"Telegram exception: {e}")

# ---------------------------------
# UTILS
# ---------------------------------
def safe_request(url, params, retries=3, delay=5):
    for i in range(retries):
        try:
            r = requests.get(url, params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            logging.warning(f"Error en request: {e}, intento {i+1}/{retries}")
            time.sleep(delay)
    return {}

def valid_odds(odds):
    try:
        return odds is not None and float(odds) > 1.01
    except Exception:
        return False

def min_profit_by_bookmaker(bookmaker: str):
    return MIN_PROFIT_PERCENT_BIG if bookmaker in BIG_BOOKMAKERS else MIN_PROFIT_PERCENT_SMALL

def compute_surebet_stakes(over_odds: float, under_odds: float, stake: float):
    implied_sum = (1.0 / over_odds) + (1.0 / under_odds)
    s_over = stake * (1.0 / over_odds) / implied_sum
    s_under = stake * (1.0 / under_odds) / implied_sum
    profit_abs = (stake / implied_sum) - stake
    profit_pct = profit_abs / stake
    return implied_sum, s_over, s_under, profit_abs, profit_pct

def compute_hedge_amount(stake_over: float, over_odds: float, under_odds: float):
    return (stake_over * over_odds) / under_odds

def log_alert(match_id, alert_type, message, profit_pct=None, profit_amount=None):
    q = """
    INSERT INTO alerts (match_id, alert_type, message, profit_percent, profit_amount)
    VALUES (%s, %s, %s, %s, %s)
    """
    db_exec(q, (match_id, alert_type, message, profit_pct, profit_amount), fetch=False)

# ---------------------------------
# LSPORTS API
# ---------------------------------
def fetch_prematch_over25():
    params = {
        "Username": LSPORTS_USER,
        "Password": LSPORTS_API_KEY,
        "SportId": 1,
        "MarketIds": "5",
        "OddsFormat": "Decimal"
    }
    data = safe_request(LSPORTS_URL_PREMATCH, params)
    results = []
    for ev in data.get("Events", []):
        event_id = ev.get("FixtureId")
        home = ev.get("HomeTeam")
        away = ev.get("AwayTeam")
        commence_time = ev.get("StartDate")
        for market in ev.get("Markets", []):
            if market.get("Name") == "Totals":
                for outcome in market.get("Outcomes", []):
                    name = (outcome.get("Name") or "").lower()
                    line = outcome.get("Line")
                    if name.startswith("over") and valid_odds(outcome.get("Odds")):
                        try:
                            if float(line) == 2.5:
                                odds = float(outcome.get("Odds"))
                                results.append({
                                    "event_id": event_id,
                                    "home_team": home,
                                    "away_team": away,
                                    "commence_time": commence_time,
                                    "bookmaker": outcome.get("BookmakerName"),
                                    "odds": odds
                                })
                        except Exception:
                            continue
    return results

def insert_matches(rows):
    ids = []
    for row in rows:
        q = """
        INSERT INTO matches (event_id, home_team, away_team, commence_time, bookmaker, market, selection, odds)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (event_id, bookmaker, market, selection)
        DO UPDATE SET odds = EXCLUDED.odds, updated_at = NOW()
        RETURNING id
        """
        try:
            commence_dt = datetime.fromisoformat(row["commence_time"].replace("Z", "+00:00"))
        except Exception:
            logging.warning(f"Error parseando commence_time: {row['commence_time']}, usando ahora UTC.")
            commence_dt = datetime.utcnow()

        vals = (
            row["event_id"],
            row["home_team"],
            row["away_team"],
            commence_dt,
            row["bookmaker"],
            "over_under",
            "over_2.5",
            row["odds"]
        )
        res = db_exec(q, vals, fetch=True)
        if res:
            ids.append(res[0]["id"])
    return ids

def fetch_live_events():
    params = {
        "Username": LSPORTS_USER,
        "Password": LSPORTS_API_KEY,
        "SportId": 1,
        "OddsFormat": "Decimal"
    }
    data = safe_request(LSPORTS_URL_LIVE, params)
    return data.get("Events", [])

# ---------------------------------
# MONITOREO
# ---------------------------------
_last_heartbeat = None

def heartbeat():
    global _last_heartbeat
    now = datetime.now()
    if _last_heartbeat is None or (now - _last_heartbeat) >= timedelta(hours=1):
        msg = "Heartbeat: script activo y monitoreando."
        send_telegram(msg)
        # Registrar heartbeat en DB sin match_id
        log_alert(None, "heartbeat", msg, None, None)
        _last_heartbeat = now

def monitor_live_and_notify():
    events = fetch_live_events()
    for ev in events:
        fixture_id = ev.get("FixtureId")
        home = ev.get("HomeTeam")
        away = ev.get("AwayTeam")
        minute = int(ev.get("Time", 0) or 0)
        score_home = int(ev.get("HomeScore", 0) or 0)
        score_away = int(ev.get("AwayScore", 0) or 0)
        total_goals = score_home + score_away

        # Recuperar la apuesta inicial Over 2.5 pre-match (ya colocada)
        q = "SELECT id, odds FROM matches WHERE event_id=%s AND bet_placed=TRUE LIMIT 1"
        res = db_exec(q, (fixture_id,), fetch=True)
        if not res:
            continue
        match_id_db = res[0]["id"]
        over_odds_prematch = float(res[0]["odds"])

        # Alertas simples: gol temprano
        if minute <= 20 and total_goals >= 1:
            msg = f"Gol temprano en {home} vs {away} (min {minute}, {score_home}-{score_away}). CASHOUT sugerido."
            send_telegram(msg)
            log_alert(match_id_db, "cashout", msg, None, None)
            continue

        # Estrategia principal: minuto >= 20 y 0-0 → comparar Over pre-match vs Under live
        if minute >= 20 and total_goals == 0:
            under_live, bookmaker = None, None
            for market in ev.get("Markets", []):
                if market.get("Name") == "Totals":
                    for outcome in market.get("Outcomes", []):
                        name = (outcome.get("Name") or "").lower()
                        line = outcome.get("Line")
                        if name.startswith("under"):
                            try:
                                if float(line) == 2.5 and valid_odds(outcome.get("Odds")):
                                    under_live = float(outcome.get("Odds"))
                                    bookmaker = outcome.get("BookmakerName")
                            except Exception:
                                continue

            # Validación de cuotas
            if not (valid_odds(over_odds_prematch) and valid_odds(under_live)):
                logging.info(f"Odds inválidas en {home} vs {away}: over_pre={over_odds_prematch}, under_live={under_live}")
                continue

            implied_sum, s_over_base, s_under_base, profit_abs_base, profit_pct_base = compute_surebet_stakes(
                over_odds_prematch, under_live, BASE_STAKE
            )

            if implied_sum < 1.0:
                min_profit = min_profit_by_bookmaker(bookmaker or "")
                if profit_pct_base >= min_profit:
                    # Stake dinámico avanzado: escalado conservador (raíz), limitado por MAX_STAKE
                    scale = max(1.0, (profit_pct_base / min_profit) ** 0.5)
                    dynamic_stake = min(MAX_STAKE, BASE_STAKE * scale)

                    _, s_over, s_under, profit_abs, profit_pct = compute_surebet_stakes(
                        over_odds_prematch, under_live, dynamic_stake
                    )

                    msg = (
                        f"Surebet {home} vs {away} (min {minute}, {score_home}-{score_away}).\n"
                        f"Over 2.5 pre @ {over_odds_prematch} | Under 2.5 live @ {under_live} ({bookmaker}).\n"
                        f"Stake: {dynamic_stake:.2f} {CURRENCY} ⇒ Over: {s_over:.2f}, Under: {s_under:.2f}.\n"
                        f"Profit esperado: {profit_abs:.2f} {CURRENCY} ({profit_pct*100:.2f}%)."
                    )
                    send_telegram(msg)
                    log_alert(match_id_db, "surebet", msg, profit_pct, profit_abs)
                else:
                    msg = f"Surebet ignorado {home} vs {away}: profit {profit_pct_base*100:.2f}% < mínimo {min_profit*100:.2f}%."
                    send_telegram(msg)
                    log_alert(match_id_db, "surebet_ignorado", msg, profit_pct_base, None)
            else:
                # No hay surebet, proponer cobertura
                hedge_amount = compute_hedge_amount(BASE_STAKE, over_odds_prematch, under_live)
                msg = (
                    f"Sin surebet {home} vs {away} (min {minute}). Cobertura sugerida: apostar {hedge_amount:.2f} {CURRENCY} "
                    f"al UNDER 2.5 @ {under_live} en {bookmaker}."
                )
                send_telegram(msg)
                log_alert(match_id_db, "cobertura", msg, None, None)

# ---------------------------------
# CICLO PRINCIPAL
# ---------------------------------
def main():
    last_insert_date = None
    while True:
        now = datetime.now()
        try:
            # Inserción/actualización diaria a la hora definida
            if (last_insert_date is None or last_insert_date != now.date()) and now.hour == INSERT_HOUR:
                rows = fetch_prematch_over25()
                ids = insert_matches(rows)
                logging.info(f"Insertados/actualizados {len(ids)} partidos pre-match (Over 2.5).")
                send_telegram(f"Insertados/actualizados {len(ids)} partidos pre-match en DB.")
                last_insert_date = now.date()
        except Exception as e:
            logging.error(f"Error en inserción diaria: {e}")

        try:
            monitor_live_and_notify()
            heartbeat()
        except Exception as e:
            logging.error(f"Error en monitoreo: {e}")

        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
