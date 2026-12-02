# Uber Rides Tracker (Home Assistant add-on)

Tracks your Uber rides and spending automatically from the trip-receipt emails
Uber sends to your Gmail, and publishes the results as Home Assistant sensors.
No manual entry: every receipt (`noreply@uber.com`, subject containing
"trip with Uber") is parsed for date, pickup/dropoff, distance, fare
breakdown, driver, and total. Summary/receipt email pairs for the same trip
are merged into one ride.

## Install

1. In Home Assistant, go to **Settings → Add-ons → Add-on Store**, open the
   ⋮ menu → **Repositories**, and add:
   `https://github.com/Mack437/ha-uber-rides`
2. Install **Uber Rides Tracker**.
3. Open the add-on's **Configuration** tab and set:
   - `gmail_address` — the Gmail address that receives your Uber receipts
   - `gmail_app_password` — a Gmail **App Password** (Google Account →
     Security → App passwords; requires 2-Step Verification). Do not use your
     account password.
   - `scan_interval_minutes` — how often to check for new receipts (default 30)
   - `imap_host` / `imap_port` / `imap_folder` — defaults are Gmail's
     (`imap.gmail.com`, `993`, `INBOX`); change only if your receipts land in
     another folder.
4. Start the add-on. The first scan backfills your full receipt history;
   check the add-on **Log** tab for progress.

## Sensors

| Entity | State | Notes |
| --- | --- | --- |
| `sensor.uber_total_rides` | ride count | attributes: `total_spent`, `total_miles`, `total_minutes`, `average_fare` |
| `sensor.uber_total_spent` | all-time spend (USD) | `device_class: monetary`, `state_class: total` |
| `sensor.uber_month_spent` | current-month spend (USD) | attributes: `month`, `rides` |
| `sensor.uber_last_ride` | last ride's total (USD) | attributes: date, times, pickup/dropoff, miles, minutes, driver, product |
| `sensor.uber_recent_rides` | ride count | attribute `rides`: last 10 rides (date, route, miles, minutes, total, driver, product) |

Sensors refresh on startup, after every scan that finds new rides, and at
least hourly. Ride data persists in the add-on's `/data` volume
(`rides.json`), so restarts and updates keep your history.

## Dashboard ideas

Entities card:

```yaml
type: entities
title: Uber
entities:
  - sensor.uber_total_rides
  - sensor.uber_total_spent
  - sensor.uber_month_spent
  - sensor.uber_last_ride
```

Recent rides (Markdown card reading the `rides` attribute):

```yaml
type: markdown
title: Recent Uber rides
content: >-
  {% for r in state_attr('sensor.uber_recent_rides', 'rides') %}
  **{{ r.date }} {{ r.request_time }}** — ${{ '%.2f' | format(r.total) }}
  · {{ r.miles }} mi · {{ r.pickup_address }} → {{ r.dropoff_address }}
  {% endfor %}
```

Spending over time (History graph):

```yaml
type: history-graph
title: Uber spending
hours_to_show: 8760
entities:
  - sensor.uber_total_spent
```

## Privacy

- The add-on reads mail **read-only** over IMAP and only looks at messages
  from `noreply@uber.com` with trip-receipt subjects. It never sends, moves,
  or deletes mail.
- Your Gmail address and App Password live only in the add-on's
  configuration inside your Home Assistant. Nothing is sent anywhere except
  the sensor values posted to your own Home Assistant.
- Ride addresses appear in sensor attributes (last ride / recent rides) so
  dashboards can show routes. If you share dashboard screenshots, keep that
  in mind.
