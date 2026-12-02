#!/usr/bin/env python3
"""Parser + publish tests for the Uber Rides Tracker add-on.

1. Runs the add-on parser over the saved Gmail copies of every message the
   original sync processed, rebuilds the ride set, and compares against
   ~/workspace/uber-rides/rides.json (date+total exact match).
2. Specifically verifies the 2026-12-02 8:01 AM ride ($15.92) and the
   earliest (2025-09) ride.
3. Runs the parser over raw RFC822 messages (real IMAP HTML bodies) from
   $UBER_RAW_DIR or /tmp/uber_raw when present, comparing each parsed ride
   against rides.json. Skipped when no raw fixtures are available.
4. Checks the parser-version retry gate (failed UIDs retry on version bump).
5. Simulates one sensor publish cycle against a stub HTTP server and checks
   the five payloads.

Run: python3 tests/test_parser.py   (from ha-uber-rides/)
"""
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADDON = HERE.parent / "uber_rides"
sys.path.insert(0, str(ADDON))
import uber_rides as ur  # noqa: E402

UBER_DIR = Path.home() / "workspace" / "uber-rides"
GMAIL_DIR = Path.home() / "workspace" / "email" / "gmail"


def load_saved_messages():
    """Map Gmail message id -> (subject, body text) from saved .md copies."""
    out = {}
    for path in GMAIL_DIR.glob("*.md"):
        raw = path.read_text(errors="ignore")
        m = re.search(r"Gmail message:\s*(\S+)", raw[:2000])
        if not m:
            continue
        subj = re.search(r"^Subject:\s*(.+?)\s*$", raw[:2000], re.M)
        body = raw.split("## Body", 1)[-1] if "## Body" in raw else raw
        out[m.group(1)] = (subj.group(1) if subj else "", body)
    return out


def main():
    failures = []

    state = json.loads((UBER_DIR / "state.json").read_text())
    processed_ids = state["processed_message_ids"]
    expected = json.loads((UBER_DIR / "rides.json").read_text())
    saved = load_saved_messages()
    covered = [i for i in processed_ids if i in saved]
    print(f"Saved copies cover {len(covered)}/{len(processed_ids)} processed messages")

    rides_by_key = {}
    parse_errors = []
    for mid in covered:
        subject, body = saved[mid]
        try:
            rec = ur.parse_ride(subject, body)
        except Exception as e:
            parse_errors.append((mid, str(e)))
            continue
        k = ur.ride_key(rec)
        rides_by_key[k] = ur.merge_ride(rides_by_key[k], rec) if k in rides_by_key else rec
    got = ur.sort_rides(list(rides_by_key.values()))
    got_total = round(sum(r["total"] for r in got), 2)
    exp_total = round(sum(r["total"] for r in expected), 2)
    print(f"Parsed rides: {len(got)} (expected {len(expected)}), "
          f"total ${got_total:,.2f} (expected ${exp_total:,.2f}), parse errors: {len(parse_errors)}")
    for mid, why in parse_errors:
        print(f"  PARSE FAIL {mid}: {why}")

    exp_keys = {(r["date"], r["request_time"] or "", round(r["total"], 2)) for r in expected}
    got_keys = {(r["date"], r["request_time"] or "", round(r["total"], 2)) for r in got}
    missing = exp_keys - got_keys
    extra = got_keys - exp_keys
    print(f"Exact date+time+total matches: {len(exp_keys & got_keys)}/{len(exp_keys)}")
    if missing:
        print(f"  missing: {sorted(missing)}")
    if extra:
        print(f"  extra: {sorted(extra)}")
    if len(covered) == len(processed_ids):
        if len(got) != len(expected) or got_total != exp_total or missing or extra:
            failures.append("full-coverage reproduction mismatch")
    # Field-level spot comparison on shared keys
    exp_by_key = {(r["date"], r["request_time"] or "", round(r["total"], 2)): r for r in expected}
    field_mismatch = 0
    for r in got:
        e = exp_by_key.get((r["date"], r["request_time"] or "", round(r["total"], 2)))
        if not e:
            continue
        for f in ("pickup_address", "dropoff_address", "miles", "minutes",
                  "trip_fare", "booking_fee", "driver_name", "product"):
            if (r.get(f) or None) != (e.get(f) or None):
                field_mismatch += 1
    print(f"Field mismatches vs rides.json (shared rides, 8 fields each): {field_mismatch}")

    # --- specific rides ---
    dec2 = [r for r in got if r["date"] == "2026-12-02" and r["request_time"] == "8:01 AM"]
    ok = bool(dec2) and dec2[0]["total"] == 15.92 and dec2[0]["miles"] == 1.7 \
        and dec2[0]["driver_name"] == "Ibrahim" and "Minnetonka" in (dec2[0]["pickup_address"] or "")
    print(f"2026-12-02 8:01 AM ride ($15.92): {'OK' if ok else 'FAIL ' + str(dec2)}")
    if not ok:
        failures.append("dec2 ride")

    sep = [r for r in got if r["date"].startswith("2025-09")]
    exp_sep = [r for r in expected if r["date"].startswith("2025-09")]
    ok = len(sep) == len(exp_sep) and len(sep) > 0 and \
        round(sum(r["total"] for r in sep), 2) == round(sum(r["total"] for r in exp_sep), 2)
    print(f"2025-09 rides: {len(sep)} parsed (expected {len(exp_sep)}), "
          f"${round(sum(r['total'] for r in sep), 2):,.2f}: {'OK' if ok else 'FAIL'}")
    if not ok:
        failures.append("sep2025 rides")

    # --- HTML-path check: wrap a saved body in a table-ish HTML shell ---
    subject, body = saved[covered[0]]
    html_doc = "<html><body><table><tr><td>" + body.replace("\n", "</td></tr><tr><td>") + "</td></tr></table></body></html>"
    try:
        rec_html = ur.parse_ride(subject, ur.html_to_text(html_doc))
        print(f"HTML-converted parse smoke test: date={rec_html['date']} total={rec_html['total']} OK")
    except Exception as e:
        print(f"HTML-converted parse smoke test: FAIL {e}")
        failures.append("html smoke")

    # --- raw RFC822 (real IMAP HTML) corpus ---
    raw_dir = Path(os.environ.get("UBER_RAW_DIR", "/tmp/uber_raw"))
    eml_files = sorted(raw_dir.glob("*.eml")) if raw_dir.is_dir() else []
    if eml_files:
        raw_rides = {}
        raw_errors = []
        for path in eml_files:
            try:
                rec = ur.parse_message_bytes(path.read_bytes())
            except Exception as e:
                raw_errors.append((path.stem, str(e)))
                continue
            k = ur.ride_key(rec)
            raw_rides[k] = ur.merge_ride(raw_rides[k], rec) if k in raw_rides else rec
        # Driver check on merged rides: charge summaries carry no driver,
        # their receipt pair does.
        driver_missing = 0
        for r in raw_rides.values():
            e = exp_by_key.get((r["date"], r["request_time"] or "", round(r["total"], 2)))
            if e and e.get("driver_name") and not r.get("driver_name"):
                driver_missing += 1
        raw_keys = {(r["date"], r["request_time"] or "", round(r["total"], 2)) for r in raw_rides.values()}
        raw_matched = len(raw_keys & exp_keys)
        print(f"Raw HTML corpus: {len(eml_files)} messages, {len(raw_errors)} parse errors, "
              f"{len(raw_rides)} rides, {raw_matched} matched rides.json, "
              f"driver missing where expected: {driver_missing}")
        for mid, why in raw_errors:
            print(f"  RAW PARSE FAIL {mid}: {why}")
        if raw_errors or driver_missing:
            failures.append("raw html corpus")
        if len(eml_files) >= len(processed_ids) and raw_keys != exp_keys:
            failures.append("raw html full-corpus mismatch")
    else:
        print("Raw HTML corpus: skipped (no .eml fixtures found)")

    # --- parser-version retry gate ---
    legacy = {"processed_uids": ["1", "2", "3"], "uidvalidity": "9"}
    p, f = ur.apply_parser_version_gate(legacy)
    ok = p == set() and f == {} and legacy["parser_version"] == ur.PARSER_VERSION
    current = {"processed_uids": ["1"], "failed_uids": {"2": ur.PARSER_VERSION},
               "parser_version": ur.PARSER_VERSION}
    p, f = ur.apply_parser_version_gate(current)
    ok = ok and p == {"1"} and f == {"2": ur.PARSER_VERSION}
    print(f"Parser-version retry gate: {'OK' if ok else 'FAIL'}")
    if not ok:
        failures.append("retry gate")

    # --- publish simulation against stub HA API ---
    received = {}

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            received[self.path] = (self.headers.get("Authorization"), payload)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Stub)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stats = ur.compute_stats(got)
    published = ur.publish_sensors(stats, base_url=f"http://127.0.0.1:{port}/api", token="test-token")
    server.shutdown()

    want = {"/api/states/sensor.uber_total_rides", "/api/states/sensor.uber_total_spent",
            "/api/states/sensor.uber_month_spent", "/api/states/sensor.uber_last_ride",
            "/api/states/sensor.uber_recent_rides"}
    ok = published == 5 and set(received) == want
    print(f"Publish simulation: {published}/5 posted, paths match: {set(received) == want}")
    if ok:
        auth, p = received["/api/states/sensor.uber_total_spent"]
        ok = auth == "Bearer test-token" and p["state"] == f"{exp_total:.2f}" \
            and p["attributes"]["device_class"] == "monetary"
        auth, p = received["/api/states/sensor.uber_recent_rides"]
        ok = ok and len(p["attributes"]["rides"]) == 10 and p["state"] == len(expected)
        auth, p = received["/api/states/sensor.uber_last_ride"]
        ok = ok and p["state"] == "15.92" and p["attributes"]["date"] == "2026-12-02"
    print(f"Publish payload checks: {'OK' if ok else 'FAIL'}")
    if not ok:
        failures.append("publish simulation")

    print("\nRESULT:", "ALL TESTS PASSED" if not failures else f"FAILURES: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
