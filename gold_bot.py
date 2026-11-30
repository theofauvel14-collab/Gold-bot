import os
import json
from datetime import datetime, timedelta, timezone

import requests
import pandas as pd
import yfinance as yf
from ta.trend import EMAIndicator
from ta.momentum import RSIIndicator
from ta.volatility import AverageTrueRange

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
SYMBOL = "GC=F"
FICHIER_ETAT = "state.json"
URL_CALENDRIER = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# ---------- Reglages (heures en UTC) ----------
RR = 2.0                 # gain vise = 2 x le risque
COOLDOWN_HEURES = 2      # delai minimum entre 2 signaux de meme sens
MAX_PAR_JOUR = 3         # nombre maximum de signaux par jour
SESSION_DEBUT = 7        # ouverture de Londres
SESSION_FIN = 20         # fin de la session de New York
STOP_MIN_ATR = 1.0       # stop au moins a 1 ATR
STOP_MAX_ATR = 3.0       # stop au plus a 3 ATR, sinon pas de signal
VOLATILITE_MAX = 3.0     # bougie en cours > 3 ATR : marche trop agite
BLOC_MINUTES = 30        # blocage avant et apres une annonce importante
BLOC_FED_MINUTES = 90    # blocage autour d'une decision de la Fed


def envoyer(texte):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    r = requests.post(url, data={"chat_id": CHAT_ID, "text": texte})
    print("Telegram :", r.status_code)


def lire_etat():
    try:
        with open(FICHIER_ETAT) as f:
            return json.load(f)
    except Exception:
        return {}


def sauver_etat(etat):
    with open(FICHIER_ETAT, "w") as f:
        json.dump(etat, f)


def marche_ouvert(t):
    jour, h = t.weekday(), t.hour    # 0 = lundi ... 6 = dimanche
    if jour == 5:                    # samedi
        return False
    if jour == 6 and h < 23:         # dimanche avant 23h
        return False
    if jour == 4 and h >= 22:        # vendredi apres 22h
        return False
    if h == 22:                      # pause quotidienne 22h-23h
        return False
    return True


def dans_la_session(t):
    if not (SESSION_DEBUT <= t.hour < SESSION_FIN):
        return False
    if t.weekday() == 4 and t.hour >= 19:    # vendredi soir
        return False
    return True


def charger_annonces(etat):
    """Annonces USD importantes de la semaine, gardees 6 heures en memoire."""
    cache = etat.get("annonces", {})
    maj = cache.get("maj")
    if maj:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(maj)
        if age < timedelta(hours=6):
            return cache.get("liste", [])
    try:
        r = requests.get(URL_CALENDRIER, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        liste = []
        for e in r.json():
            devise = e.get("country") or e.get("currency")
            if e.get("impact") == "High" and devise == "USD":
                dt = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
                liste.append({"titre": e.get("title", ""), "heure": dt.isoformat()})
        etat["annonces"] = {"maj": datetime.now(timezone.utc).isoformat(), "liste": liste}
        print("Annonces chargees :", len(liste))
        return liste
    except Exception as ex:
        print("Calendrier indisponible :", ex)
        return cache.get("liste", [])


def annonce_proche(annonces, t):
    for a in annonces:
        heure = datetime.fromisoformat(a["heure"])
        minutes = BLOC_MINUTES
        if "FOMC" in a["titre"] or "Fed Chair" in a["titre"]:
            minutes = BLOC_FED_MINUTES
        marge = timedelta(minutes=minutes)
        if heure - marge <= t <= heure + marge:
            return a["titre"]
    return None


def telecharger(interval, periode):
    df = yf.download(SYMBOL, period=periode, interval=interval, progress=False)
    df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
    df = df.dropna()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    return df


def donnees_fraiches(df15, t):
    derniere = df15.index[-1].to_pydatetime()
    return t - derniere < timedelta(minutes=40)


def tendance_h1(df1h):
    close = df1h["Close"]
    ema50 = float(EMAIndicator(close, 50).ema_indicator().iloc[-1])
    ema200 = float(EMAIndicator(close, 200).ema_indicator().iloc[-1])
    prix = float(close.iloc[-1])
    if ema50 > ema200 and prix > ema50:
        return "HAUSSE"
    if ema50 < ema200 and prix < ema50:
        return "BAISSE"
    return "NEUTRE"


def analyser(df15, tendance, t):
    live = float(df15["Close"].iloc[-1])    # prix actuel
    en_cours = df15.iloc[-1]
    df = df15.iloc[:-1].copy()              # bougies terminees seulement
    close = df["Close"]
    df["ema20"] = EMAIndicator(close, 20).ema_indicator()
    df["rsi"] = RSIIndicator(close, 14).rsi()
    df["atr"] = AverageTrueRange(df["High"], df["Low"], close, 14).average_true_range()
    d, p = df.iloc[-1], df.iloc[-2]
    atr = float(d["atr"])
    rsi = float(d["rsi"])

    fin_bougie = df.index[-1].to_pydatetime() + timedelta(minutes=15)
    if t - fin_bougie > timedelta(minutes=10):
        return None, "signal trop ancien"
    if float(en_cours["High"]) - float(en_cours["Low"]) > VOLATILITE_MAX * atr:
        return None, "marche trop agite"

    rsi_min = float(df["rsi"].tail(10).min())
    rsi_max = float(df["rsi"].tail(10).max())
    c, o, ema = float(d["Close"]), float(d["Open"]), float(d["ema20"])
    cp, emap = float(p["Close"]), float(p["ema20"])

    # Achat : tendance H1 haussiere, fin d'un repli (le prix repasse au dessus de l'EMA20)
    if tendance == "HAUSSE" and cp <= emap and c > ema and c > o and rsi_min < 42 and 45 < rsi < 65:
        bas = float(df["Low"].tail(8).min())
        sl = min(live - STOP_MIN_ATR * atr, bas - 0.2 * atr)
        risque = live - sl
        if risque <= STOP_MAX_ATR * atr:
            tp = live + RR * risque
            return {"sens": "BUY", "prix": live, "sl": sl, "tp": tp, "risque": risque, "rsi": rsi}, ""
        return None, "stop trop loin"

    # Vente : tendance H1 baissiere, fin d'un rebond (le prix repasse sous l'EMA20)
    if tendance == "BAISSE" and cp >= emap and c < ema and c < o and rsi_max > 58 and 35 < rsi < 55:
        haut = float(df["High"].tail(8).max())
        sl = max(live + STOP_MIN_ATR * atr, haut + 0.2 * atr)
        risque = sl - live
        if risque <= STOP_MAX_ATR * atr:
            tp = live - RR * risque
            return {"sens": "SELL", "prix": live, "sl": sl, "tp": tp, "risque": risque, "rsi": rsi}, ""
        return None, "stop trop loin"

    return None, "conditions non reunies"


def message(sig, tendance):
    sens = sig["sens"]
    achat = sens == "BUY"
    action = "BUY (achat)" if achat else "SELL (vente)"
    prix = round(sig["prix"], 2)
    sl = round(sig["sl"], 2)
    tp = round(sig["tp"], 2)
    risque = round(sig["risque"], 2)
    gain = round(risque * RR, 2)
    cote_sl = "en dessous" if achat else "au dessus"
    cote_tp = "au dessus" if achat else "en dessous"
    return (
        f"SIGNAL OR (XAUUSD) : {action} MAINTENANT\n"
        f"Tendance H1 : {tendance} | RSI M15 : {round(sig['rsi'])}\n\n"
        f"Prix du bot : {prix}\n"
        f"Stop loss : {sl} ({risque} $ {cote_sl})\n"
        f"Take profit : {tp} ({gain} $ {cote_tp})\n"
        "Ratio 1 pour 2\n\n"
        "Dans MetaTrader 5 :\n"
        "1. Onglet Trade, bouton +, symbole XAUUSD\n"
        "2. Type : Execution au marche\n"
        "3. Volume petit : risque 1% du capital\n"
        f"4. Pars du prix affiche dans MT5 : stop loss a {risque} $ {cote_sl}, take profit a {gain} $ {cote_tp}\n"
        f"5. Appuie sur {sens}\n\n"
        "Si le prix MT5 differe de plus de 5 dollars du prix du bot, ne prends pas ce trade."
    )


def main(etat):
    t = datetime.now(timezone.utc)

    if os.environ.get("TEST_MESSAGE") == "true":
        envoyer("Test OK : ton bot Telegram fonctionne.")
        return

    if not marche_ouvert(t):
        print("Marche ferme (week-end ou pause)")
        return
    if not dans_la_session(t):
        print("Hors session Londres / New York")
        return

    annonce = annonce_proche(charger_annonces(etat), t)
    if annonce:
        print("Annonce proche, pas de signal :", annonce)
        return

    df15 = telecharger("15m", "5d")
    if not donnees_fraiches(df15, t):
        print("Donnees trop anciennes : marche probablement ferme")
        return
    df1h = telecharger("1h", "3mo")
    tendance = tendance_h1(df1h)

    sig, raison = analyser(df15, tendance, t)
    if not sig:
        print("Pas de signal :", tendance, raison)
        return

    sens = sig["sens"]
    dernier = etat.get("dernier", {}).get(sens)
    if dernier and t - datetime.fromisoformat(dernier) < timedelta(hours=COOLDOWN_HEURES):
        print("Signal deja envoye recemment :", sens)
        return

    compteur = etat.get("jour", {})
    if compteur.get("date") != t.date().isoformat():
        compteur = {"date": t.date().isoformat(), "n": 0}
    if compteur["n"] >= MAX_PAR_JOUR:
        print("Maximum de signaux atteint aujourd'hui")
        return

    envoyer(message(sig, tendance))
    etat.setdefault("dernier", {})[sens] = t.isoformat()
    compteur["n"] += 1
    etat["jour"] = compteur
    print("Signal envoye", sig)


if __name__ == "__main__":
    etat = lire_etat()
    try:
        main(etat)
    finally:
        sauver_etat(etat)
