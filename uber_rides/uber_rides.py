#!/usr/bin/env python3
"""
Uber Rides Tracker — Home Assistant add-on.

Polls a Gmail mailbox over IMAP for Uber trip receipts
(from noreply@uber.com, subject containing "trip with Uber"), parses each
ride, dedupes summary/receipt pairs, stores rides in /data/rides.json, and
publishes Home Assistant sensors via the Supervisor core API proxy:

  sensor.uber_total_rides    ride count + totals as attributes
  sensor.uber_total_spent    all-time spend (USD)
  sensor.uber_month_spent    current-month spend (USD)
  sensor.uber_last_ride      most recent ride total + trip attributes
  sensor.uber_recent_rides   last 10 rides as an attribute list

Stdlib only. Options come from /data/options.json (add-on Configuration tab).
"""
import email
import html
import imaplib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from email.header import decode_header, make_header
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path

DATA_DIR = Path(os.environ.get("UBER_DATA_DIR", "/data"))
OPTIONS_PATH = DATA_DIR / "options.json"
STATE_PATH = DATA_DIR / "state.json"
RIDES_PATH = DATA_DIR / "rides.json"

HA_API_URL = os.environ.get("UBER_HA_API_URL", "http://supervisor/core/api")
HA_TOKEN = os.environ.get("UBER_HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MONTHS.update({m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)})

KNOWN_PRODUCTS = ["UberX Share", "Uber Black", "Uber Green", "Uber Connect",
                  "Wait & Save", "UberX", "UberXL", "Comfort", "Premier", "Black", "XL"]


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------
# Text extraction
# --------------------------------------------------------------------------

class _TableTextParser(HTMLParser):
    """HTML -> text, turning table cells into ' | ' rows so the receipt
    parser sees the same shape as the Gmail markdown rendering."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag in ("tr", "p", "div", "br", "li", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag in ("tr", "p", "div", "li"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup):
    parser = _TableTextParser()
    try:
        parser.feed(markup)
    except Exception:
        return html.unescape(re.sub(r"<[^>]+>", " ", markup))
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def _decode_part(part):
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def _decode_header_value(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def extract_candidates(raw_bytes):
    """Return (subject, [candidate body texts]) from a raw RFC822 message."""
    msg = email.message_from_bytes(raw_bytes)
    subject = _decode_header_value(msg.get("Subject", ""))
    plain, html_parts = [], []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if part.get_content_disposition() == "attachment":
                continue
            if ctype == "text/plain":
                plain.append(_decode_part(part))
            elif ctype == "text/html":
                html_parts.append(_decode_part(part))
    else:
        if msg.get_content_type() == "text/html":
            html_parts.append(_decode_part(msg))
        else:
            plain.append(_decode_part(msg))
    candidates = []
    if plain:
        candidates.append("\n".join(plain))
    for markup in html_parts:
        candidates.append(html_to_text(markup))
    return subject, [c for c in candidates if c and c.strip()]


# --------------------------------------------------------------------------
# Ride parsing (adapted from sync_uber_rides.py; dual pipe/plain formats)
# --------------------------------------------------------------------------

def clean_body(text):
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)          # images
    text = re.sub(r"\[([^\]]*)\]\([^)]+\)", r"\1", text)       # links -> label
    text = text.replace("\\|", "|")
    return text


def money(s):
    return round(float(s.replace("$", "").replace(",", "")), 2)


def norm_time(t):
    t = t.strip().upper().replace(" ", "")
    m = re.match(r"(\d{1,2}):(\d{2})(AM|PM)", t)
    if not m:
        return t
    h, mi, ap = int(m.group(1)), m.group(2), m.group(3)
    return f"{h}:{mi} {ap}"


def time_sort_key(t):
    if not t:
        return 0
    m = re.match(r"(\d{1,2}):(\d{2})\s*(AM|PM)", t.strip().upper())
    if not m:
        return 0
    h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3)
    if ap == "PM" and h != 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    return h * 60 + mi


def _classify_breakdown(rows):
    """rows: iterable of (label, amount_str). Returns breakdown dict."""
    trip_fare = booking_fee = tip = promotion = None
    surcharges, other = {}, {}
    for label, amt in rows:
        label = " ".join(label.split()).strip(" |:")
        if not label:
            continue
        low = label.lower()
        val = money(amt)
        if low in ("total", "subtotal"):
            continue
        if low == "trip fare":
            trip_fare = val
        elif low == "booking fee":
            booking_fee = val
        elif "surcharge" in low:
            surcharges[label] = val
        elif low == "tip":
            tip = val
        elif low == "promotion":
            promotion = val
        elif low.startswith("visa") or low.startswith("mastercard") or low.startswith("amex") \
                or low.startswith("norah") or "••••" in label:
            continue  # payment row
        else:
            other[label] = val
    return trip_fare, booking_fee, tip, promotion, surcharges, other


def _looks_like_address(addr):
    if "," not in addr or not re.search(r"\d", addr):
        return False
    # Reject date/time header fragments (e.g. "Aug 1, 2026 , 8:37 AM" on
    # cancellation-fee emails) that the stop regex can mistake for an address.
    if re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s+\d{4}", addr):
        return False
    if re.search(r"\d{1,2}:\d{2}\s*[AP]M", addr):
        return False
    return True


def _find_stops(text):
    """Return [(time, address), ...] pickup/dropoff stops (max 2)."""
    stops = []
    # Pipe-table layout (markdown rendering / HTML tables converted above)
    for tm, addr in re.findall(r"\|\s*(\d{1,2}:\d{2}\s*[AP]M)\s*\|\s*\n?\s*\|\s*([^|]{5,140}?)\s*\|", text):
        addr = addr.strip()
        if _looks_like_address(addr) and addr not in [s[1] for s in stops]:
            stops.append((norm_time(tm), addr))
        if len(stops) == 2:
            return stops
    if stops:
        return stops
    # Plain-text layout: a time line followed by an address line
    lines = [ln.strip(" |") for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    addr_re = re.compile(r",\s*[A-Z]{2}\s+\d{5}")
    for i, line in enumerate(lines):
        m = re.match(r"^(\d{1,2}:\d{2}\s*[AP]M)\b", line)
        if not m:
            continue
        for nxt in lines[i + 1:i + 4]:
            if "$" in nxt or re.match(r"^\d{1,2}:\d{2}\s*[AP]M\b", nxt):
                break
            if _looks_like_address(nxt) and (addr_re.search(nxt) or len(nxt) >= 10):
                if nxt not in [s[1] for s in stops]:
                    stops.append((norm_time(m.group(1)), nxt))
                break
        if len(stops) == 2:
            break
    return stops


def parse_ride(subject, body_text):
    """Parse one email body into a ride record, or raise ValueError."""
    text = clean_body(body_text)

    # --- trip date ---
    date_iso = None
    m = re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2}),\s+(\d{4})", text)
    if m:
        date_iso = f"{m.group(3)}-{MONTHS[m.group(1).lower()]:02d}-{int(m.group(2)):02d}"
    if not date_iso:
        raise ValueError("no trip date found")

    # --- request time ---
    request_time = None
    m = re.search(r",\s*(\d{1,2}:\d{2}\s*[AP]M)\b", text[:1200])
    if m:
        request_time = norm_time(m.group(1))
    if not request_time:
        m = re.search(r"(?:^|\n)\s*(\d{1,2}:\d{2}\s*[AP]M)\s*(?:\n|$)", text[:1200])
        if m:
            request_time = norm_time(m.group(1))

    # --- total ---
    total = None
    m = re.search(r"\|\s*Total\s*\|\s*(-?\$[\d,]+\.\d{2})", text)
    if m:
        total = money(m.group(1))
    if total is None:
        m = re.search(r"\bTotal\b\s*[:|]?\s*(-?\$[\d,]+\.\d{2})", text)
        if m:
            total = money(m.group(1))
    if total is None:
        raise ValueError("no total found")

    # --- fare breakdown ---
    pipe_rows = re.findall(r"\|\s*([^|]{2,60}?)\s*\|\s*(-?\$[\d,]+\.\d{2})\s*\|", text)
    if pipe_rows:
        trip_fare, booking_fee, tip, promotion, surcharges, other = _classify_breakdown(pipe_rows)
    else:
        label_pat = (r"(Trip fare|Booking Fee|Tip|Promotion|Subtotal|"
                     r"[A-Za-z][A-Za-z .&'-]*Surcharge)\s*[:|]?\s*(-?\$[\d,]+\.\d{2})")
        rows = [(lbl, amt) for lbl, amt in re.findall(label_pat, text)]
        trip_fare, booking_fee, tip, promotion, surcharges, other = _classify_breakdown(rows)

    # --- product / miles / minutes ---
    product = miles = minutes = None
    m = re.search(r"([\d.]+)\s*miles\s*[|,]?\s*(\d+)\s*minutes", text)
    if m:
        miles = float(m.group(1))
        minutes = int(m.group(2))
        before = text[:m.start()]
        known = re.findall(r"(" + "|".join(re.escape(p) for p in KNOWN_PRODUCTS) + r")\b", before)
        if known:
            product = known[-1]
        else:
            cells = [c.strip() for c in re.split(r"[|\n]", before) if c.strip() and re.search(r"[A-Za-z]", c)]
            product = cells[-1] if cells else None
            if product and len(product) > 30:
                product = product.split()[-1]

    # --- pickup / dropoff ---
    stops = _find_stops(text)
    pickup_time = stops[0][0] if len(stops) > 0 else None
    pickup_addr = stops[0][1] if len(stops) > 0 else None
    dropoff_time = stops[1][0] if len(stops) > 1 else None
    dropoff_addr = stops[1][1] if len(stops) > 1 else None

    if not request_time:
        request_time = pickup_time  # older receipt format has no request time

    # --- driver ---
    driver_name = driver_rating = None
    m = re.search(r"You rode with\s*([A-Za-z][A-Za-z .'-]*?)\s*(\d\.\d{2})\b", text)
    if not m:
        m = re.search(r"You rode with\s*([A-Za-z][A-Za-z .'-]*?)\s*\n\s*\|\s*(\d\.\d{2})", text)
    if not m:
        m = re.search(r"You rode with\s+([A-Za-z][A-Za-z .'-]*?)\s*\n\s*(\d\.\d{2})\b", text)
    if m:
        driver_name = m.group(1).strip()
        if driver_name.isupper():
            driver_name = driver_name.title()
        driver_rating = float(m.group(2))

    low = text.lower()
    if "cancellation fee" in low:
        email_type = "cancellation"
    elif "charge summary" in low:
        email_type = "charge_summary"
    elif "trip summary" in low:
        email_type = "trip_summary"
    elif "thanks for riding" in low:
        email_type = "receipt"
    else:
        email_type = "unknown"

    return {
        "date": date_iso,
        "request_time": request_time,
        "pickup_time": pickup_time,
        "pickup_address": pickup_addr,
        "dropoff_time": dropoff_time,
        "dropoff_address": dropoff_addr,
        "product": product,
        "miles": miles,
        "minutes": minutes,
        "trip_fare": trip_fare,
        "booking_fee": booking_fee,
        "surcharges": surcharges,
        "surcharge_total": round(sum(surcharges.values()), 2) if surcharges else None,
        "tip": tip,
        "promotion": promotion,
        "other_charges": other,
        "total": total,
        "driver_name": driver_name,
        "driver_rating": driver_rating,
        "family_account": subject.startswith("[Norah Ombogo's Family]"),
        "email_types": [email_type],
    }


def parse_message_bytes(raw_bytes):
    """Parse a raw RFC822 message; try each body candidate in order."""
    subject, candidates = extract_candidates(raw_bytes)
    if not candidates:
        raise ValueError("no readable body")
    last_err = None
    for text in candidates:
        try:
            return parse_ride(subject, text)
        except ValueError as e:
            last_err = e
    raise last_err


# --------------------------------------------------------------------------
# Dedupe / merge (same rules as sync_uber_rides.py)
# --------------------------------------------------------------------------

def ride_key(r):
    return (r["date"], r["request_time"] or "", round(r["total"], 2))


def detail_score(r):
    return sum(1 for k in ("pickup_address", "dropoff_address", "driver_name", "product", "miles")
               if r.get(k) is not None)


def merge_ride(existing, new):
    base, other = (new, existing) if detail_score(new) > detail_score(existing) else (existing, new)
    merged = dict(base)
    for k, v in other.items():
        if merged.get(k) in (None, {}, []) and v not in (None, {}, []):
            merged[k] = v

    def breakdown_score(r):
        return sum(1 for k in ("trip_fare", "booking_fee", "tip", "promotion") if r.get(k) is not None) \
            + len(r.get("surcharges") or {})

    src = new if breakdown_score(new) > breakdown_score(existing) else existing
    for k in ("trip_fare", "booking_fee", "surcharges", "surcharge_total", "tip", "promotion", "other_charges"):
        merged[k] = src.get(k)
    merged["email_types"] = sorted(set((existing.get("email_types") or []) + (new.get("email_types") or [])))
    merged["family_account"] = bool(existing.get("family_account") or new.get("family_account"))
    return merged


def sort_rides(rides):
    return sorted(rides, key=lambda r: (r["date"], time_sort_key(r.get("request_time"))), reverse=True)


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def _atomic_write(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def load_json(path, default):
    try:
        if path.exists():
            return json.loads(path.read_text())
    except Exception as e:
        log(f"WARNING: could not read {path}: {e}; starting fresh")
    return default


def load_rides():
    rides = load_json(RIDES_PATH, [])
    by_key = {}
    for r in rides:
        try:
            by_key[ride_key(r)] = r
        except Exception:
            continue
    return by_key


def save_all(rides_by_key, state):
    _atomic_write(RIDES_PATH, sort_rides(list(rides_by_key.values())))
    _atomic_write(STATE_PATH, state)


# --------------------------------------------------------------------------
# IMAP sync
# --------------------------------------------------------------------------

def _uidvalidity(conn):
    try:
        typ, data = conn.response("UIDVALIDITY")
        if typ == "OK" and data and data[0]:
            return data[0].decode() if isinstance(data[0], bytes) else str(data[0])
    except Exception:
        pass
    return None


def imap_scan(opts, state, rides_by_key):
    """Fetch new Uber receipt emails. Returns (changed, new_rides, failures)."""
    host = opts.get("imap_host") or "imap.gmail.com"
    port = int(opts.get("imap_port") or 993)
    folder = opts.get("imap_folder") or "INBOX"
    processed = set(state.get("processed_uids", []))
    changed = False
    new_rides = 0
    failures = 0

    conn = imaplib.IMAP4_SSL(host, port)
    try:
        conn.login(opts["gmail_address"], opts["gmail_app_password"])
        typ, _ = conn.select(folder, readonly=True)
        if typ != "OK":
            raise RuntimeError(f"IMAP select {folder} failed")

        validity = _uidvalidity(conn)
        if validity and state.get("uidvalidity") not in (None, validity):
            log(f"UIDVALIDITY changed ({state.get('uidvalidity')} -> {validity}); rescanning all messages")
            processed = set()
        state["uidvalidity"] = validity

        typ, data = conn.uid("SEARCH", None, '(FROM "noreply@uber.com" SUBJECT "trip with Uber")')
        if typ != "OK" or not data or not data[0]:
            typ, data = conn.uid("SEARCH", None, '(FROM "noreply@uber.com")')
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        todo = [u for u in uids if u.decode() not in processed]
        log(f"IMAP: {len(uids)} Uber trip emails in {folder}; {len(todo)} new to process")

        for uid in todo:
            uid_s = uid.decode()
            try:
                typ, fetched = conn.uid("FETCH", uid, "(RFC822)")
                if typ != "OK" or not fetched or not isinstance(fetched[0], tuple):
                    raise RuntimeError("FETCH returned no message")
                raw = fetched[0][1]
                msg = email.message_from_bytes(raw)
                subject = _decode_header_value(msg.get("Subject", ""))
                sender = parseaddr(msg.get("From", ""))[1].lower()
                if "noreply@uber.com" not in sender or "trip with uber" not in subject.lower():
                    processed.add(uid_s)  # not a ride receipt; skip permanently
                    continue
                rec = parse_message_bytes(raw)
            except Exception as e:
                failures += 1
                log(f"WARNING: UID {uid_s} failed to parse: {e}")
                processed.add(uid_s)  # do not retry the same broken message forever
                continue
            k = ride_key(rec)
            if k in rides_by_key:
                rides_by_key[k] = merge_ride(rides_by_key[k], rec)
            else:
                rides_by_key[k] = rec
                new_rides += 1
            processed.add(uid_s)
            changed = True
    finally:
        try:
            conn.logout()
        except Exception:
            pass

    state["processed_uids"] = sorted(processed, key=lambda x: int(x) if x.isdigit() else x)
    state["last_scan"] = datetime.now().isoformat(timespec="seconds")
    return changed, new_rides, failures


# --------------------------------------------------------------------------
# Home Assistant sensors
# --------------------------------------------------------------------------

def compute_stats(rides):
    rides = sort_rides(rides)
    total_spent = round(sum(r["total"] for r in rides), 2)
    total_miles = round(sum(r.get("miles") or 0 for r in rides), 2)
    total_minutes = sum(r.get("minutes") or 0 for r in rides)
    avg = round(total_spent / len(rides), 2) if rides else 0.0
    now = datetime.now().astimezone()
    month = now.strftime("%Y-%m")
    month_rides = [r for r in rides if r["date"].startswith(month)]
    return {
        "rides": rides,
        "count": len(rides),
        "total_spent": total_spent,
        "total_miles": total_miles,
        "total_minutes": total_minutes,
        "average_fare": avg,
        "month": month,
        "month_count": len(month_rides),
        "month_spent": round(sum(r["total"] for r in month_rides), 2),
    }


def _post_state(entity, state, attributes, base_url=HA_API_URL, token=HA_TOKEN):
    payload = json.dumps({"state": state, "attributes": attributes}).encode()
    req = urllib.request.Request(
        f"{base_url}/states/{entity}", data=payload, method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status


def build_sensor_payloads(stats):
    rides = stats["rides"]
    last = rides[0] if rides else None
    payloads = [
        ("sensor.uber_total_rides", stats["count"], {
            "total_spent": stats["total_spent"],
            "total_miles": stats["total_miles"],
            "total_minutes": stats["total_minutes"],
            "average_fare": stats["average_fare"],
            "icon": "mdi:car",
            "friendly_name": "Uber total rides",
        }),
        ("sensor.uber_total_spent", f"{stats['total_spent']:.2f}", {
            "unit_of_measurement": "USD",
            "device_class": "monetary",
            "state_class": "total",
            "icon": "mdi:cash",
            "friendly_name": "Uber total spent",
        }),
        ("sensor.uber_month_spent", f"{stats['month_spent']:.2f}", {
            "month": stats["month"],
            "rides": stats["month_count"],
            "unit_of_measurement": "USD",
            "device_class": "monetary",
            "icon": "mdi:calendar-month",
            "friendly_name": "Uber spent this month",
        }),
        ("sensor.uber_last_ride", f"{last['total']:.2f}" if last else "unknown", {
            "date": last["date"] if last else None,
            "request_time": last.get("request_time") if last else None,
            "pickup_address": last.get("pickup_address") if last else None,
            "dropoff_address": last.get("dropoff_address") if last else None,
            "miles": last.get("miles") if last else None,
            "minutes": last.get("minutes") if last else None,
            "driver_name": last.get("driver_name") if last else None,
            "product": last.get("product") if last else None,
            "unit_of_measurement": "USD",
            "icon": "mdi:map-marker-path",
            "friendly_name": "Uber last ride",
        }),
        ("sensor.uber_recent_rides", stats["count"], {
            "rides": [{
                "date": r["date"],
                "request_time": r.get("request_time"),
                "pickup_address": r.get("pickup_address"),
                "dropoff_address": r.get("dropoff_address"),
                "miles": r.get("miles"),
                "minutes": r.get("minutes"),
                "total": r["total"],
                "driver_name": r.get("driver_name"),
                "product": r.get("product"),
            } for r in rides[:10]],
            "icon": "mdi:format-list-bulleted",
            "friendly_name": "Uber recent rides",
        }),
    ]
    return payloads


def publish_sensors(stats, base_url=HA_API_URL, token=HA_TOKEN):
    ok = 0
    for entity, state, attrs in build_sensor_payloads(stats):
        try:
            _post_state(entity, state, attrs, base_url=base_url, token=token)
            ok += 1
        except Exception as e:
            log(f"WARNING: publishing {entity} failed: {e}")
    log(f"Published {ok}/5 Uber sensors ({stats['count']} rides, ${stats['total_spent']:,.2f} total)")
    return ok


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def load_options():
    opts = load_json(OPTIONS_PATH, {})
    opts.setdefault("scan_interval_minutes", 30)
    opts.setdefault("imap_host", "imap.gmail.com")
    opts.setdefault("imap_port", 993)
    opts.setdefault("imap_folder", "INBOX")
    return opts


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    opts = load_options()
    if not (opts.get("gmail_address") or "").strip() or not (opts.get("gmail_app_password") or "").strip():
        log("ERROR: gmail_address and gmail_app_password must be set in the add-on Configuration tab "
            "(use a Gmail App Password, not your account password). Exiting.")
        time.sleep(60)
        return 1
    try:
        interval = max(1, int(opts.get("scan_interval_minutes") or 30)) * 60
    except (TypeError, ValueError):
        interval = 30 * 60
    if not HA_TOKEN:
        log("WARNING: SUPERVISOR_TOKEN not present; sensor publishing will fail until run as an add-on")

    state = load_json(STATE_PATH, {"processed_uids": [], "uidvalidity": None, "last_scan": None})
    rides_by_key = load_rides()
    log(f"Uber Rides Tracker started: {len(rides_by_key)} rides loaded, scan every {interval // 60} min")

    last_publish = 0.0
    while True:
        try:
            changed, new_rides, failures = imap_scan(opts, state, rides_by_key)
            save_all(rides_by_key, state)
            if failures:
                log(f"Scan finished with {failures} parse failure(s); see warnings above")
            if new_rides:
                log(f"Added {new_rides} new ride(s)")
        except Exception as e:
            log(f"WARNING: IMAP scan failed ({e}); will retry next cycle")
            changed = False

        now = time.time()
        if changed or last_publish == 0.0 or (now - last_publish) >= 3600:
            try:
                publish_sensors(compute_stats(list(rides_by_key.values())))
                last_publish = now
            except Exception as e:
                log(f"WARNING: sensor publish failed ({e}); will retry next cycle")

        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
