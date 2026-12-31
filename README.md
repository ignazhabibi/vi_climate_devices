# Viessmann Climate Devices

<!-- ha-marketplace:exclude-start -->
[![Release](https://img.shields.io/github/v/release/ignazhabibi/vi_climate_devices)](https://github.com/ignazhabibi/vi_climate_devices/releases)
[![Marketplace](https://img.shields.io/badge/Marketplace-available-41BDF5.svg)](https://www.home-assistant.io/integrations/marketplace)
<!-- ha-marketplace:exclude-end -->

Viessmann Climate Devices connects Home Assistant to compatible Viessmann
heat pumps, gas boilers, ventilation units, air purifiers, and energy storage
systems through the official Viessmann IoT API. It combines curated,
translated Home Assistant entities with data-driven auto-discovery powered by
[vi_api_client](https://github.com/ignazhabibi/vi_api_client). It uses OAuth
2.0 with PKCE and the Home Assistant Application Credentials framework; no
Viessmann password is stored by the integration.

This is a custom integration available in the Home Assistant Marketplace. It
is not affiliated with, maintained by, or supported by Viessmann or Home
Assistant.

> [!WARNING]
> Do not run this integration together with the official Home Assistant
> Viessmann integration for the same Viessmann account. Both poll the same
> Viessmann API, so their combined requests will likely exceed the API rate
> limit. Remove or disable the official integration before using this one.

## Why this integration

Viessmann Climate Devices combines two layers so you get both a polished Home
Assistant experience and broad device compatibility:

- **Curated devices and entities**: Core features across heating, hot water,
  ventilation, air purification, and energy storage are explicitly defined with
  proper Home Assistant platforms (`climate`, `water_heater`, `fan`, `sensor`,
  `binary_sensor`, `number`, `select`, `switch`), device classes, units, icons,
  and English and German translations. When Viessmann deprecates and renames a
  sensor feature, the integration resolves its successor transparently while
  keeping the existing entity ID and history intact.
- **Data-driven auto-discovery via `vi_api_client`**: Rather than hardcoding
  every Viessmann model and API path, the underlying
  [vi_api_client](https://github.com/ignazhabibi/vi_api_client) library parses
  whatever features the Viessmann IoT API reports for your device into a
  uniform flat feature model — complete with values, units, and write
  constraints. Any readable or writable feature not already covered by a
  curated entity (and not filtered out as internal noise or a duplicate) is
  automatically exposed as a Home Assistant entity.
- **Clean defaults on curated models, immediate support on new ones**: On
  curated models, defined entities cover everyday use while remaining
  auto-discovered fallback entities stay available (disabled by default) if you
  need them. On other compatible models, matching curated entities apply
  automatically and all remaining API features are auto-discovered and enabled
  by default — so newer or less common devices work right away without waiting
  for model-specific updates.
- **Validated writes without boilerplate**: Because `vi_api_client` validates
  values against the device's API constraints and fills in required companion
  parameters automatically (for example, keeping heating-curve shift unchanged
  when adjusting slope), both curated and auto-discovered controls write safely.

## Use cases

- See heating, hot-water, ventilation, air-quality, and energy-storage status
  alongside the rest of the home.
- Control supported heating and cooling circuits, hot-water target temperature,
  ventilation modes and quick modes, battery control mode, heating curves, and
  selected device settings from Home Assistant.
- Create automations from normal Home Assistant entity states, such as reducing
  a heating-circuit target when nobody is home, starting a one-time domestic
  hot-water charge before guests arrive, or boosting ventilation when indoor
  air quality drops.
- Track API-provided temperatures, pressures, energy and gas consumption, PV
  production, battery charge and discharge totals, SCOP/SPF values, and
  compressor statistics in Home Assistant dashboards and the Energy dashboard.

## Supported devices

The integration supports devices and features exposed to the signed-in account
by the official Viessmann IoT API. Actual entities depend on the device model,
installed components, API subscription, and permissions granted to the OAuth
application.

### Curated and tested devices

The following models are curated and verified against real device fixtures.
Their key features are backed by defined, translated entities, redundant
internal features are filtered out, and remaining auto-discovered fallback
entities are disabled by default to keep the device page clean:

| Category | Device model | API model ID(s) |
| --- | --- | --- |
| Heat pump | Vitocal 250-A | `E3_Vitocal_16`, `E3_Vitocal_17` |
| Domestic hot-water heat pump | Vitocal 262-A | `E3_Vitocal_262_02` |
| Brine/water heat pump | Vitocal 300-G (CU401B) | `CU401B_G` |
| Gas condensing boiler | Vitodens 300-W | `E3_Vitodens_300_0419` |
| Ventilation unit | Vitoair FS 300E | `E3_ViAir_300F_13` |
| Air purifier | Vitopure 350 | `E3_VitoPure` |
| Energy storage system | Vitocharge Evolution 08 | `E3_VitoCharge_Evolution_08` |

### Other compatible devices

Other Viessmann heat pumps, boilers, ventilation units, and energy storage
systems work out of the box whenever the API exposes compatible features:
matching curated entities are created automatically, and any remaining features
are exposed through data-driven auto-discovery (enabled by default so you can
decide which entities to keep).

Additional models — including Vitocal 200-A, 200-S, 222-S, 252-A, and 333-G,
Vitodens 100-W and 200-W, Vitovent 300-F, and Vitocharge 03 — are also covered
by automated fixture tests, though not yet individually curated to the same
level as the models above. If you would like your device model to be curated as
well, see [Contribute a device fixture](#contribute-a-device-fixture).

The following are not represented as Home Assistant devices:

- Equipment that is not visible in the Viessmann account or whose API package
  does not grant access to its features.
- API gateway entries and `RoomControl-1`, which are intentionally ignored by
  the integration.

## Prerequisites

Before configuring the integration, you need:

1. A Viessmann account with your Viessmann device linked to it and access to at
   least one installation in the Viessmann API.
2. A [Viessmann Developer Portal account](https://developer.viessmann-climatesolutions.com/start.html).
3. An OAuth application in the Developer Portal:
   - Create an application under **My Apps**.
   - Use a descriptive name such as `Home Assistant`.
   - Set the redirect URI to `https://my.home-assistant.io/redirect/oauth`.
   - Copy the generated **Client ID**.

The OAuth flow uses PKCE. Home Assistant requires the Client Secret field to
be non-empty, but the integration does not send it to Viessmann. Enter a
placeholder such as `123` when Home Assistant asks for it.

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace (recommended)

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=ignazhabibi&repository=vi_climate_devices&category=integration)

1. Select the button above, or go to **Settings › Marketplace**, search for
   **Viessmann Climate Devices**, and choose **Install**.
2. Restart Home Assistant when prompted.

The Marketplace is built into Home Assistant 2026.11 and newer (available to
administrators, no GitHub account required).

### Manual installation

1. Download `vi_climate_devices.zip` from the
   [latest release](https://github.com/ignazhabibi/vi_climate_devices/releases).
2. Extract its contents into `custom_components/vi_climate_devices/` in your
   Home Assistant configuration directory.
3. Restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Configuration

[![Open your Home Assistant instance and start setting up Viessmann Climate Devices.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=vi_climate_devices)

1. Select the button above, or go to **Settings › Devices & services › Add
   integration › Viessmann Climate Devices**.
2. When prompted, create or select an Application Credential using the Client
   ID from the Viessmann Developer Portal and a non-empty placeholder Client
   Secret.
3. Complete the Viessmann OAuth login and grant the requested access.

Home Assistant verifies API access before saving the OAuth token. The account
must have access to at least one Viessmann installation. If validation cannot
reach Viessmann, fix the connection and select **Submit** to retry with the
same OAuth token; you do not need to sign in again. The integration discovers
the installations and compatible devices available to the authorized account
during setup. It supports multiple devices in one installation. Each Home
Assistant instance supports one Viessmann account configuration.

### Reauthentication

If the Viessmann refresh token is rejected, Home Assistant starts a
reauthentication flow. Complete the prompt for the existing integration; do
not remove and re-add it. Reauthentication keeps existing entities and their
history.

## Supported functionality

Only features reported by a device are added. A missing entity normally means
that the corresponding capability is not available for that device or API
account, not that setup failed.

| Platform | Functionality |
| --- | --- |
| `binary_sensor` | Operating states such as compressor, burner, pump, defrosting, active cooling, frost-protection, filter-change, and hot-water heating/charging status; utility lock and grid power limitation (disabled by default) |
| `climate` | Heating and cooling circuit target temperature and HVAC mode; the active program is available as the `active_program` attribute |
| `fan` | Ventilation and air-purification devices: operating mode as preset, fixed level as speed, and standby as off, where the device reports them |
| `number` | Heating-curve values, temperature limits, hot-water target temperature, ventilation quick-mode runtimes, and selected configuration values |
| `select` | Battery control mode (with translated options) and other writable options exposed by the API; heating-circuit, hot-water, and ventilation modes are set through `climate`, `water_heater`, and `fan` |
| `sensor` | Temperatures, pressure, humidity, air volume flow, air quality (PM1–PM10, VOC, AQI), energy, gas consumption, power, PV production and strings, battery state of charge, SCOP/SPF, diagnostic statistics, and the heat pump state and heating rod stage from the active status messages |
| `switch` | One-time domestic hot-water charge, hygiene function, ventilation quick modes, heating-circuit comfort, eco, and forced-schedule programs (disabled by default), and supported boolean controls |
| `water_heater` | Domestic hot-water target temperature and operation mode |

Entities use appropriate device classes and are grouped under their Viessmann
device. Heating-circuit and component numbers (for example "Heating Circuit 2"
or "Fan 2 Speed") appear only when a device has more than one of them, and
count from 1 like the Viessmann app. Less commonly useful auto-discovered
features are disabled by default on curated device models (and enabled by
default on other models); they can be enabled or disabled from the entity
settings. Unknown auto-discovered features use concise English names derived
from their Viessmann API feature paths.

On heat pumps, the heat pump state (off, pre-run, heating, cooling, defrost
preparation, defrosting, post-run) and the heating rod stage are read from the
device's active status messages. The heat pump state sensor names the code
behind its state in the `state_code` attribute and lists all active status
codes with bus address and activation time in `active_codes`. Viessmann reports
the activation time as installation local time, so it carries the Home
Assistant time zone. `active_codes` is not stored in the recorder history. The
heating rod sensor lists the running stages in `active_stages`.

## Automation examples

Replace the example entity IDs with the IDs created in your Home Assistant
instance.

### Reduce a heating circuit when everybody leaves

```yaml
alias: Reduce heating when nobody is home
triggers:
  - trigger: state
    entity_id: zone.home
    to: "0"
conditions: []
actions:
  - action: climate.set_temperature
    target:
      entity_id: climate.your_heating_circuit
    data:
      temperature: 18
mode: single
```

### Start a one-time domestic hot-water charge before guests arrive

```yaml
alias: Prepare hot water before guests arrive
triggers:
  - trigger: calendar
    entity_id: calendar.guests
    event: start
    offset: "-01:00:00"
conditions: []
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.your_one_time_dhw_charge
mode: single
```

## Data updates

This is a cloud-polling integration. After the initial account discovery, it
refreshes known devices every **90 seconds** through the Viessmann API. It also
performs a complete account inventory every **24 hours**, so newly available
devices and features can take up to 24 hours to appear. If a periodic inventory
fails transiently, known devices continue refreshing on the regular schedule
and the inventory is retried after **1 hour**. If Viessmann reports an API rate
limit (HTTP 429), polling pauses for the server's `Retry-After` duration (or
**5 minutes** when no `Retry-After` header is provided).

Writes and refreshes are serialized to prevent concurrent API requests. A
successful supported control action immediately updates the relevant entity
state from the API response; it does not reset or replace the scheduled poll.
If a refresh for a device fails, entities for that device become unavailable.
They recover after the next successful refresh.

## Known limitations

- The integration requires Internet access and availability of both the
  Viessmann API and the configured Viessmann gateway.
- Available entities vary by device model, installed components, Viessmann API
  product/package, and OAuth permissions.
- The integration polls; it does not receive real-time push updates. State
  changes may take up to the next successful 90-second refresh to appear if
  they were not initiated through Home Assistant.
- Devices and features added to the Viessmann account can take up to 24 hours
  to appear.
- The integration does not provide local-network discovery, firmware updates,
  schedules, or a local fallback when the Viessmann cloud is unavailable.
- The polling interval does not by itself guarantee API rate-limit compliance:
  total API use also depends on device count and command frequency.

## Troubleshooting

### Reauthentication or token refresh fails

If Home Assistant asks for reauthentication, complete the prompt for the
existing integration. Viessmann refresh tokens can expire or be revoked. Do
not reuse an old OAuth callback URL: authorization codes are short-lived and
can be used only once.

### Viessmann access cannot be verified

Confirm that the account has access to at least one installation in the
Viessmann API. If the service or your connection is temporarily unavailable,
select **Submit** on the validation screen to retry; the new OAuth token stays
available for that retry and you do not need to complete OAuth again. If
Viessmann rejects the token, start the sign-in flow again.

### The OAuth flow reports an invalid redirect URI

Confirm that the application in the Viessmann Developer Portal uses exactly:

```
https://my.home-assistant.io/redirect/oauth
```

Also ensure that your Home Assistant URL is configured in My Home Assistant.

### No entities, or expected entities are missing

Check that the device is visible and online in the Viessmann account. Entity
availability depends on the model and the API features granted to the account.
Some auto-discovered entities may be disabled by default; inspect the device's
entity list and enable the needed entity there.

### Entities are unavailable or do not update

Check Internet connectivity, the gateway's online state, and the Viessmann
service status. A transient failure leaves the affected device unavailable
until a subsequent successful refresh. Wait at least one polling interval
(90 seconds) before concluding that recovery failed.

### Enable debug logging

Add the following to `configuration.yaml`, then restart Home Assistant:

```yaml
logger:
  default: warning
  logs:
    custom_components.vi_climate_devices: debug
    vi_api_client: debug
```

Remove debug logging after collecting the relevant information. Logs can
contain operational details about your installation.

When reporting an issue, include the Home Assistant version, integration
version, device model, affected entity or feature, and relevant redacted logs.
Never include OAuth tokens, client credentials, or personal account data.

### Download diagnostics

From **Settings › Devices & services**, open the Viessmann Climate Devices
integration, select the three-dot menu (⋮), then choose **Download diagnostics**.
The file contains the cached device model, status, feature states, and available
control constraints. Installation, gateway, and device identifiers are replaced
with document-local labels. Secrets, address data, numeric identifiers such as
serials, and coordinates are redacted with the rules of `vi_api_client`; free
text such as circuit names and device messages is kept. Review the downloaded
file before sharing it.

### Contribute a device fixture

Support for a new device model starts with a fixture of its API features. To
contribute one, open the device from **Settings › Devices & services ›
Devices**, select the three-dot menu (⋮), then choose **Download diagnostics**.
The file contains the device's raw API features, read fresh from the API and
anonymized by `vi_api_client`. Look through the file before sharing it, because
free text such as circuit names is not masked, then attach it to an issue in the
[vi_api_client repository](https://github.com/ignazhabibi/vi_api_client/issues).

## Testing a pre-release

Pre-releases, such as `v8.1.0-beta.1`, are for testing before a stable release.
In the Marketplace, open **Viessmann Climate Devices**, open its menu (⋮), and
choose **Include pre-releases**. The newest pre-release is then offered as an
update; **Install another version** in the same menu picks a specific one.
Restart Home Assistant afterwards. **Exclude pre-releases** in that menu
returns to stable versions: an installed pre-release stays until a newer stable
version is out. To go back to an earlier version, restoring a backup is the
safer way.

## Removing the integration

To remove an integration entry:

1. Go to **Settings › Devices & services**.
2. Select **Viessmann Climate Devices**.
3. Select the three-dot menu (⋮) on the integration entry, then **Delete**.
4. Confirm the deletion.

This removes the integration entry and its entities from Home Assistant. To
revoke access completely, also remove the OAuth application from the Viessmann
Developer Portal. To uninstall the custom integration, remove it in the
Marketplace (or delete `custom_components/vi_climate_devices` after removing
all entries) and restart Home Assistant.

<!-- ha-marketplace:exclude-start -->
## Development

### Development setup

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install '.[dev]'
pre-commit install --install-hooks
```

### Quality checks

```bash
python scripts/quality_check.py

# Run the same gate manually through pre-commit.
pre-commit run --all-files
```

The quality-check command includes line coverage for every integration module.
Each module must exceed 95%, while `config_flow.py` must remain at 100%.

The production integration is fully strictly typed: Pyright runs in strict
mode for `custom_components/vi_climate_devices` and `scripts`, while tests
remain in standard type-checking mode.

CI additionally validates the integration with Home Assistant's `hassfest`
and the Marketplace validation action (`hacs/action`). Both run only on
GitHub and fail the workflow on any finding.

A separate, non-blocking scheduled workflow (`.github/workflows/ha-beta.yml`)
runs `scripts/quality_check.py` against the newest published
`pytest-homeassistant` pre-release whenever a Home Assistant beta newer than
the pinned stable version is available on PyPI.

For Python and test standards, read [CONTRIBUTING.md](CONTRIBUTING.md).
Automated coding agents must also follow [AGENTS.md](AGENTS.md).

## License

MIT License — see [LICENSE](LICENSE).

## Acknowledgments

- Built on [vi_api_client](https://github.com/ignazhabibi/vi_api_client)
<!-- ha-marketplace:exclude-end -->
