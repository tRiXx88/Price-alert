#!/usr/bin/env python3
"""Preisalarm: prüft Händlerseiten auf Preis <= Grenzwert und schickt E-Mails.

Nur Python-Standardbibliothek. Konfiguration in config.json, Zustand in state.json.
Aufruf:
  python price_alert.py              # normaler Lauf
  python price_alert.py --dry-run    # prüfen, aber keine Mail senden
  python price_alert.py --test-mail  # Test-Mail senden
"""
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from html import unescape
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")
STATE = os.path.join(BASE, "state.json")
TZ = ZoneInfo("Europe/Berlin")
FAIL_WARN_AFTER = 24  # Warnmail nach so vielen Fehlversuchen in Folge (ca. 1 Tag)
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")


# ---------- Preis aus HTML lesen ----------

def to_float(value):
    """'1.299,99', '129.99', 129.99 -> float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^\d.,]", "", str(value))
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def parse_offers(html):
    """Liefert Liste von Angeboten: {price, currency, in_stock(True/False/None), condition}."""
    offers = []
    for block in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html, flags=re.S | re.I,
    ):
        try:
            data = json.loads(unescape(block.strip()))
        except json.JSONDecodeError:
            continue
        for node in walk(data):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Offer" in types or "AggregateOffer" in types:
                price = to_float(node.get("price", node.get("lowPrice")))
                if price is None:
                    spec = node.get("priceSpecification")
                    if isinstance(spec, dict):
                        price = to_float(spec.get("price"))
                if price is None:
                    continue
                avail = str(node.get("availability", "")).lower()
                if not avail:
                    in_stock = None
                elif "instock" in avail or "limitedavailability" in avail or "onlineonly" in avail:
                    in_stock = True
                else:
                    in_stock = False
                offers.append({
                    "price": price,
                    "currency": node.get("priceCurrency", "EUR"),
                    "in_stock": in_stock,
                    "condition": str(node.get("itemCondition", "")).split("/")[-1],
                })
    if not offers:  # Fallback: Meta-Tags
        m = re.search(
            r'<meta[^>]+(?:property=["\'](?:product|og):price:amount["\']|itemprop=["\']price["\'])'
            r'[^>]+content=["\']([^"\']+)["\']', html, flags=re.I)
        if m and to_float(m.group(1)) is not None:
            offers.append({"price": to_float(m.group(1)), "currency": "EUR",
                           "in_stock": None, "condition": ""})
    return offers


def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "de-DE,de;q=0.9",
        "Accept": "text/html,application/xhtml+xml"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


# ---------- Mail ----------

def send_mail(subject, body):
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ["SMTP_USER"]
    pw = os.environ["SMTP_PASS"]
    to = os.environ.get("MAIL_TO", user)
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(body)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context()) as s:
            s.login(user, pw)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, pw)
            s.send_message(msg)


# ---------- Übersicht ----------

def digest_text(rows, now):
    """Alle Preise je Alarm, günstigster zuerst, Treffer markiert."""
    lines = [f"Preisübersicht, Stand {now.strftime('%d.%m.%Y %H:%M')} Uhr", ""]
    names = []
    for r in rows:
        if r[0] not in names:
            names.append(r[0])
    for name in names:
        group = [r for r in rows if r[0] == name]
        limit = group[0][1]
        lines.append(f"{name} (Grenze {limit:.2f} €)")
        group.sort(key=lambda r: (r[3] is None, r[3] if r[3] is not None else 0))
        for _, _, shop, price, note, url in group:
            if price is None:
                lines.append(f"  - {shop}: {note}")
            else:
                mark = "  <-- unter der Grenze!" if price <= limit else ""
                extra = f" ({note})" if note else ""
                lines.append(f"  - {shop}: {price:.2f} €{extra}{mark}")
            lines.append(f"    {url}")
        lines.append("")
    return "\n".join(lines)


# ---------- Hauptlogik ----------

def main():
    dry = "--dry-run" in sys.argv
    if "--test-mail" in sys.argv:
        send_mail("Preisalarm: Test", "Die Mail-Einrichtung funktioniert.")
        print("Test-Mail gesendet.")
        return

    with open(CONFIG, encoding="utf-8") as f:
        config = json.load(f)
    try:
        with open(STATE, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}

    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    rows = []  # (Alarmname, Grenze, Shop, Preis oder None, Hinweis, URL)
    for alert in config["alerts"]:
        for entry in alert["urls"]:
            url = entry if isinstance(entry, str) else entry["url"]
            parts = url.split("/")
            shop = parts[2].replace("www.", "")
            if "logitech.com" in shop:  # Länderversion sichtbar machen (de-de, de-at)
                shop += "/" + parts[3]
            if "alternate" in shop:  # Produktnummer unterscheidet Farben
                shop += " (" + parts[-1] + ")"
            key = f'{alert["name"]}|{url}'
            st = state.setdefault(key, {"last_sent": "", "fails": 0})
            try:
                offers = parse_offers(fetch(url))
                if not offers:
                    raise ValueError("kein Preis auf der Seite gefunden")
                st["fails"] = 0
            except Exception as e:  # noqa: BLE001
                st["fails"] += 1
                print(f"[FEHLER] {shop}: {e} ({st['fails']}x in Folge)")
                rows.append((alert["name"], alert["max_price"], shop, None,
                             f"nicht lesbar ({st['fails']}x in Folge)", url))
                if st["fails"] == FAIL_WARN_AFTER and not dry:
                    send_mail(f"Preisalarm: {shop} nicht lesbar",
                              f"{url}\nseit {FAIL_WARN_AFTER} Prüfungen kein Preis lesbar. "
                              "Seite könnte Bots blockieren oder sich geändert haben.")
                continue

            # günstigstes verfügbares Angebot in EUR
            ok = [o for o in offers if o["currency"] == "EUR" and o["in_stock"] is not False]
            best = min(ok, key=lambda o: o["price"]) if ok else None
            if not best:
                print(f"[--] {shop}: nicht verfügbar / kein EUR-Preis")
                rows.append((alert["name"], alert["max_price"], shop, None,
                             "nicht verfügbar oder kein EUR-Preis", url))
                continue
            print(f"[OK] {shop}: {best['price']:.2f} EUR (Grenze {alert['max_price']:.2f})")
            rows.append((alert["name"], alert["max_price"], shop, best["price"],
                         "" if best["in_stock"] else "Verfügbarkeit unklar", url))
            if best["price"] <= alert["max_price"] and st["last_sent"] != today:
                hint = "" if best["in_stock"] else "\nVerfügbarkeit nicht eindeutig lesbar, bitte prüfen."
                body = (f"{alert['name']} für {best['price']:.2f} € bei {shop}\n"
                        f"Grenze: {alert['max_price']:.2f} €\n"
                        f"Zustand: {best['condition'] or 'unbekannt'}{hint}\n\n{url}\n")
                if dry:
                    print("[DRY] würde Mail senden:\n" + body)
                else:
                    send_mail(f"Preisalarm: {alert['name']} {best['price']:.2f} € bei {shop}", body)
                    st["last_sent"] = today
                    print("[MAIL] gesendet")

    # Tägliche Übersicht aller Preise, einmal pro Tag ab digest_hour (Standard 8 Uhr)
    digest_hour = config.get("digest_hour", 8)
    if digest_hour is not None and now.hour >= digest_hour and state.get("_digest") != today:
        body = digest_text(rows, now)
        if dry:
            print("[DRY] Übersicht:\n" + body)
        else:
            send_mail(f"Preisübersicht {now.strftime('%d.%m.%Y')}", body)
            state["_digest"] = today
            print("[MAIL] Übersicht gesendet")

    if not dry:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
