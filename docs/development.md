# Development

## Dev Home Assistant (Docker)

    docker compose up -d          # http://localhost:8123, first run: create a user
    docker compose logs -f homeassistant
    docker compose restart homeassistant   # after changing integration code

Then Settings > Devices & services > Add integration > "HS Veitur" and enter the
keys from your local `.env`. Setup validation and the first import take minutes
(the HS Veitur API takes 40-200 s per call). Check the result under
Developer tools > Statistics (`hsveitur:energy_<meter>`) and the Energy dashboard.

Reset everything (uses a throwaway container because HA writes root-owned files in `dev/config/`):

    docker compose down && docker run --rm -v "$PWD":/repo:z alpine sh -c 'rm -rf /repo/dev/config/.storage /repo/dev/config/*.db* /repo/dev/config/*.log* /repo/dev/config/.HA_VERSION'

## Checking hour alignment

`READING_HOUR_OFFSET` in `statistics.py` (2 h) was measured, not documented. To re-check
it, take a large load whose own power sensor is recorded in Home Assistant (an EV
charger works well). Compare that sensor's hourly mean (kW) with the hourly change of
`hsveitur:energy_<meter>`. The extra kWh should land in the same hours as the load.

## Tests

    docker compose run --rm tests   # Python 3.14 + ruff + pytest-homeassistant-custom-component

HA-free tests and linting also run locally:

    .venv/bin/pytest
    .venv/bin/ruff check .

## Releasing

HACS shows the latest GitHub release as the installed version (without one it shows a
commit hash). Releases are created by `.github/workflows/release.yml`:

1. Bump `version` in `custom_components/hsveitur/manifest.json` (and the version in the
   README status note) on a branch, PR it into `dev`, then merge `dev` into `main`.
2. Tag the merge commit on `main` and push the tag:
   `git tag vX.Y.Z && git push origin vX.Y.Z`
3. The workflow runs tests/lint, verifies the tag is on `main` and matches the manifest
   version, and creates the release with generated notes.
