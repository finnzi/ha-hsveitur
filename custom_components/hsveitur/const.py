"""Constants for the HS Veitur integration."""

from datetime import timedelta

DOMAIN = "hsveitur"

CONF_PUBLIC_KEY = "public_key"
CONF_PRIVATE_KEY = "private_key"
CONF_CUSTOMER_ID = "customer_id"
CONF_BACKFILL_MONTHS = "backfill_months"
# Options (cost tracking). Rates are ISK per kWh excluding VAT.
CONF_GRID_RATE = "grid_rate"
CONF_ENERGY_RATE = "energy_rate"
CONF_INCLUDE_VAT = "include_vat"

VAT_RATE = 0.24
CURRENCY = "ISK"

DEFAULT_BACKFILL_MONTHS = 12
UPDATE_INTERVAL = timedelta(hours=6)
# Re-read this much already-imported data on every poll (imports are idempotent).
OVERLAP = timedelta(days=2)
# Until the first reading arrives, re-ask for the whole history at most this often
# (an empty answer may be temporary), and otherwise resume after the last chunk.
FULL_BACKFILL_RETRY = timedelta(days=1)
# Largest date range requested in a single call during backfill.
MAX_CHUNK = timedelta(days=365)
# Delay between sequential backfill calls, to be polite to HS Veitur.
CHUNK_DELAY_SECONDS = 5
# Safety guard against infinite pagination loops.
MAX_PAGES = 100
# Initial retry delay after a transient startup/poll failure.
RETRY_BACKOFF_INITIAL = timedelta(minutes=5)

API_URL = "https://www.hsveitur.is/umbraco/api/Expectus/UsageData"
# Every successful call takes 40-200 s, so be generous.
API_TIMEOUT_SECONDS = 300
PAGE_SIZE = 10000

STATISTICS_SOURCE = DOMAIN
