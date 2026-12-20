# HS Veitur for Home Assistant

A [HACS](https://hacs.xyz) custom integration that reads electricity usage from
[HS Veitur](https://www.hsveitur.is) (Iceland) into Home Assistant, including
the **Energy dashboard**.

> **Not affiliated with HS Veitur.** This is an independent, community-made project. It is
> **not** created, endorsed, sponsored, supported or approved by HS Veitur hf. in any way,
> and has no official connection to the company. "HS Veitur" and its logo are trademarks of
> their respective owner; the name and logo are used here only to identify the service this
> integration connects to. It uses HS Veitur's public customer API with your own
> credentials. For help with your account or the API itself, contact HS Veitur, not this
> project.

> **Vibe-coded with AI.** This integration was built mostly by an AI coding assistant
> (Claude Code) working from the human maintainer's direction, not hand-written line by
> line. It has had limited human review. Read the code before trusting it with your
> credentials, and expect rough edges. Issues and pull requests are welcome.
>
> **Status: early / experimental (v0.4.0).** The API client, statistics logic, and
> Home Assistant integration layer (config flow, coordinator, sensor, statistics
> import) are covered by unit tests and `pytest-homeassistant-custom-component`
> container tests. Full end-to-end verification in a live Home Assistant instance is
> still pending. Unofficial; not affiliated with HS Veitur.

## What it does

- Polls HS Veitur's `UsageData` API every 6 hours (the data is about a day behind real
  time, and each API call is slow: 40-200 s).
- Imports hourly **external statistics** (`hsveitur:energy_<meter_id>`) built from the
  meter's cumulative reading, so the Energy dashboard shows correct hourly history.
- On first setup it backfills history (default 12 months, 0-30 configurable) in the
  background, in sequential chunks, resumable after a restart.
- Creates one device per meter with a kWh sensor holding the latest meter reading.
  It has no state class, so HA keeps no long-term statistic for it: readings arrive
  a day at a time, and that statistic would show each day's kWh in a single hour.
  Use `hsveitur:energy_<meter_id>` in the Energy dashboard. If you upgraded from 0.2.0
  or earlier, Developer tools > Statistics offers to delete the sensor's old statistic.
- Re-authentication flow if the keys stop working.
- Removing and re-adding the integration continues the existing statistics rather
  than starting them over. Cost already priced is kept, and new hours are priced at the
  current rate.
- Optional **cost tracking** with your own prices (see below).

## Cost tracking (custom pricing)

HS Veitur's API has no prices, and HS Veitur only transports the electricity; the
energy itself is billed by your retailer. So you enter your own rates: open the
integration's **Configure** dialog and set, in ISK per kWh **excluding VAT**:

- **Grid rate**: on your HS Veitur bill, distribution + transmission + equalization
  (*orkugjald dreifingar* + *flutningur* + *jöfnunargjald*) added together.
- **Energy rate**: the per-kWh price on your retailer's bill.
- **Include VAT**: adds 24% (on by default).

Either rate can be left empty; leave both empty to keep cost tracking off. This adds a
cumulative `hsveitur:cost_<meter_id>` statistic (ISK) that you can pick as the cost
statistic in the Energy dashboard's grid consumption settings.

Notes: fixed monthly fees are not included, only per-kWh charges. Rates are fixed
values, so spot-price tariffs are not supported. When you change a rate it applies from
the newest data onwards; hours already priced keep their old rate. Cost starts when you
first set a rate and is not back-filled for earlier history. If you turn cost tracking
off and later on again, the hours in between are priced at the rate you set when turning
it back on, each in its own hour.

## Requirements

- HS Veitur API credentials: a **public key**, a **private key**, and your **customer ID
  (kennitala)**. See [Getting API credentials](#getting-api-credentials).
- Home Assistant with the recorder enabled (default).
- Home Assistant 2026.3 or newer to show the bundled HS Veitur icon (shipped in
  `custom_components/hsveitur/brand/`). Older versions work but show a placeholder icon.

## Getting API credentials

The keys are issued by HS Veitur through *Mínar síður* (My pages):

1. Open <https://www.hsveitur.is/minar-sidur/stillingar/vefthjonusta>
   (Mínar síður > Stillingar > Vefþjónusta; *vefþjónusta* is Icelandic for web service/API).
2. Log in with your **Auðkenni** (Icelandic electronic ID).
3. Request API access there. You get a public key and a private key.
4. Use those two keys plus your kennitala as the customer ID when adding the integration.

Treat the private key like a password: anyone with both keys and your kennitala can read
your usage data.

## Installation

Not yet published in the HACS default list. Add this repository as a custom
repository in HACS (type: Integration), install **HS Veitur**, restart Home Assistant,
then Settings > Devices & services > Add integration > **HS Veitur**.

Setup validates the keys with one live API call, which can take a few minutes.
The first history import runs in the background afterwards.

Then add the statistic(s) under Settings > Dashboards > Energy > Electricity grid >
Add consumption.

## How it works

```
HS Veitur API --(aiohttp, api.py)--> readings
readings --(statistics.py)--> hourly stats from the cumulative index_value
coordinator.py --> async_add_external_statistics (Energy dashboard)
               --> latest reading per meter --> sensor.py
```

| File (`custom_components/hsveitur/`) | Role |
|---|---|
| `api.py` | Async client + response parsing. No Home Assistant imports. |
| `statistics.py` | Pure logic: readings -> hourly statistics. No Home Assistant imports. |
| `coordinator.py` | Polling, backfill chunks, persistent cursor/baselines, statistics import |
| `sensor.py` | Per-meter latest-reading sensor (added dynamically once data arrives) |
| `config_flow.py` | Setup, reauth, and pricing options |

Design notes:

- Statistics are based on the cumulative `index_value`, not summed deltas, so missing
  or irregular rows (early history was manual readings) are harmless.
- Every poll re-reads the last 2 days; imports are keyed by hour, so overlap is idempotent.
- Only rows with `data_source == "Sjálfvirkar mælingar"` (automatic smart-meter readings)
  and type `A+` (import) are used.
- Iceland is UTC all year, so the API's timestamps are treated as UTC.
- A row dated T closes the hour that **started at T - 2 h** (see API quirks), so it is
  filed under that hour.

## API quirks (measured, not documented)

The official spec is at <https://app.swaggerhub.com/apis-docs/pajdak3/HSVeitur/1.0.1>.
Reality differs:

- Endpoint: `POST https://www.hsveitur.is/umbraco/api/Expectus/UsageData`, with **all
  parameters (including the keys) in the query string**.
- The response has no `success`/`values` wrapper: top level is `Info` and `UsageData`.
- Every successful call takes 40-200 s regardless of range or page size, so use large
  pages (10 000 worked) and few calls. Bad credentials fail instantly with HTTP 400.
- `Info.NextPage` is broken (points at the water endpoint) and leaks credentials; ignored.
- History starts 2023-03-01; hourly data only since smart meters were installed.
- Row dates are 2 hours after the hour they measure: an EV charger that ran from 17:00
  UTC (per its own power readings in Home Assistant) shows up on the rows dated 19:00
  onwards. This held in both November and July, so it is not daylight saving.
  Releases up to and including 0.2.0 filed every hour 2 h late. After upgrading (or
  when re-adding the integration on top of statistics from those releases), the next
  poll re-imports the energy history once at the right hours (one slow call per year
  of history), and the cost rows move 2 h earlier with it. Statistics written at the
  right hours are recorded as such, so a later re-add continues them without a
  re-import. Moving rows leaves old ones behind next to gaps in the readings, so one
  pass then flattens them; 0.3.0 lacked it and showed negative hours there, which
  0.3.1 repairs on its first poll.
- A reversed date range with valid keys returns HTTP 200 with no rows, not an error.

## Development

See [docs/development.md](docs/development.md) and [AGENTS.md](AGENTS.md).

```bash
docker compose up -d                 # dev Home Assistant at http://localhost:8123
docker compose run --rm tests        # Python 3.14 + pytest-homeassistant-custom-component
.venv/bin/pytest                     # HA-free tests, local
```

## Roadmap

- [ ] Verify the Home Assistant side end to end in the dev instance
- [x] Config flow, lifecycle, sensor, and coordinator tests with
      `pytest-homeassistant-custom-component` (`tests/ha/`)
- [ ] Backfill: retry with a smaller chunk on timeout
- [ ] CI: hassfest and HACS validation (ruff + pytest already run in release workflow)
