# LG ThinQ Dynamic — v0.5.21 Beta

**Automatic Discovery | Real-Time Status | IoX Integration**

## Description

LG ThinQ Dynamic connects compatible LG smart appliances to Universal Devices eISY and IoX. The plugin automatically discovers appliances registered to your LG ThinQ account and creates individual IoX nodes for monitoring, automation, and supported appliance controls.

No programming, SSH access, or manual Python package installation is required.

## Features and Operation

- Automatic appliance discovery and IoX node creation.
- Model-specific status reporting and supported controls.
- Real-time appliance updates, automatic reconnection, and fallback polling.
- Integration with IoX programs and the Admin Console.
- PG3x and eisy-ui migration compatibility.

Available functions depend on the capabilities advertised by each appliance through the LG ThinQ API. Not all models expose the same features.

## Requirements

- Universal Devices eISY running IoX with PG3x or eisy-ui.
- Active internet connection.
- LG ThinQ account with appliances already registered in the LG ThinQ mobile app.
- LG Personal Access Token (PAT).

Polisy compatibility has not been confirmed.

## Installation and Configuration

### 1. Create an LG Personal Access Token

1. Visit https://connect-pat.lgthinq.com.
2. Sign in using your LG ThinQ account.
3. Create a token with a recognizable name, such as `UDI LG ThinQ`.
4. Authorize appliance access if prompted.
5. Copy and securely store the token.

For additional information, see [LG's official PAT instructions](https://thinq.developer.lge.com/en/cloud/docs/thinq-connect/PAT-en/).

**Security:** Treat your PAT like a password. Never share it publicly or include it in screenshots or support requests.

### 2. Install the Plugin

Open the Plugin Store on your eISY, locate **LG ThinQ Dynamic** in the Beta Store, and install it into an available slot. Required dependencies are installed automatically.

The plugin may initially show Disconnected until configured.

### 3. Configure the Plugin

Open the plugin's configuration page and enter the following settings:

| Setting | Value |
|---|---|
| Plugin Name | `LG ThinQ` |
| ThinQ PAT | Your LG Personal Access Token |
| Country Code | `US` or the two-letter country code associated with your LG account |
| Client ID | `AUTO` |
| `temperature_unit` | `C` (default) or `F` for supported generic air conditioners |

Save the configuration, restart the plugin, and allow approximately 1–2 minutes for discovery.

### 4. Verify Operation

Open IoX or eisy-ui and verify that the plugin is connected, the LG ThinQ controller and appliance nodes appear, and appliance statuses update. The controller's Device Count should reflect discovered appliances.

To add an appliance later, register it in the LG ThinQ app and run the plugin's **Discover** command.

## Appliance-Specific Operation

### Refrigerators

- Primary ST represents door Open/Closed, not Wi-Fi connectivity.
- Refrigerator and freezer setpoint controls use validated appliance-specific ranges.
- Fresh Air Filter is read-only.
- Ice Plus uses the model-advertised LG property; live verification remains necessary.
- Actual compartment temperatures are not fabricated when LG exposes only setpoints.

### Air Conditioners

The `temperature_unit` parameter accepts uppercase `C` or `F`. Celsius retains native LG values; Fahrenheit converts current and target readings and converts target commands back to Celsius using the advertised write step. The former `AUTO` setting falls back to `C`.

After changing the setting, restart the plugin and run Discover. Refresh the IoX profile and reopen the Admin Console if old unit labels remain. Other appliance families retain their existing temperature handling. Heat/Cool mode is displayed only when advertised by the LG profile.

### Microwaves

Supported status names include Run State, Remote Control, Remaining Time, Total Time, Microwave Light, Microwave Fan, Last Poll, Last Event, and Event Connected.

## Polling and Communication

The plugin normally receives real-time LG status updates and uses periodic polling when the real-time connection is unavailable. It attempts to reconnect automatically.

| Polling setting | Recommended interval |
|---|---:|
| Short Poll | 120 seconds |
| Long Poll | 600 seconds |

These defaults are configured automatically. Where supported, IoX status updates wait for LG's actual reported state rather than assuming a command succeeded.

## Troubleshooting

| Problem | Recommended action |
|---|---|
| Plugin disconnected | Verify PAT, internet access, saved configuration, and restart. |
| No appliances discovered | Verify LG account and country code, then run Discover. |
| Missing status or control | Confirm the appliance model exposes the capability through LG. |
| Delayed status update | Allow time for LG to report the actual state. |
| Appliance name will not save | Use letters, numbers, and spaces; avoid special characters. |
| Communication interrupted | Allow automatic reconnection and fallback polling. |
| Missing or outdated profile labels | Refresh the profile and reopen the Admin Console or refresh eisy-ui. |

For support, provide the plugin version, platform and IoX versions, appliance model, problem description, and diagnostic logs. Remove access tokens and other private credentials before sharing logs.

## Updates and Removal

Install updates using the normal plugin update process. Removing the plugin does not remove appliances from your LG ThinQ account.

**Beta notice:** The plugin has been tested on eISY with several appliance types. Compatibility and available functions vary by model. Some model-specific features still require live verification.

---

# Changelog

*Newest to oldest. Historical test-build behavior below does not necessarily describe the current release.*

## 0.5.21 — Microwave Status Labels

- Added missing NLS status names for all nine microwave drivers in eisy-ui and IoX.
- Preserved appliance behavior, migration compatibility, and file permissions.

## 0.5.20 — PG3x / eisy-ui Migration Compatibility

- Corrected Python dependency path selection to prioritize the active plugin environment and matching Python version.
- Preserved appliance behavior and IoX profiles.

## 0.5.19 — Refrigerator and HVAC Improvements

- Refrigerator primary ST changed to door Open/Closed using LG `doorStatus`.
- Placed ST first in the generated refrigerator node definition to investigate eisy-ui displaying Unknown; resolution was not confirmed in the original notes.
- Ice Plus reports `refrigeration.expressMode` and uses model-advertised boolean controls; live verification required.
- Fresh Air Filter made read-only; validated refrigerator/freezer setpoint controls retained.
- Corrected IoX parameter NLS keys.
- Added explicit Celsius/Fahrenheit configuration for generic air conditioners; removed AUTO behavior.
- Prioritized advertised Heat/Cool operating mode without inventing unsupported values.
- HVAC changes passed static checks; the original release notes did not confirm live mini-split testing.

## 0.5.16 — Communication Health

- Introduced refrigerator Connected/Pending/Disconnected status with disconnection after three consecutive retrieval failures.
- Continued polling during failures and automatic recovery.
- Last Poll advanced only on successful retrieval.
- This historical primary ST presentation was superseded by the door-status presentation in 0.5.19.

## 0.5.7 — Refrigerator Profile and Temperature Controls

- Removed unrelated generic run-state, remote-control, and timer rows from refrigerator profiles.
- Added read-only refrigerator/freezer setpoints and door status; hid unsupported actual temperature readings.
- Initially disabled temperature adjustment, then introduced dry-run commands that validated and logged requests without transmitting controls.
- Subsequent test build enabled live location-scoped `temperatureInUnits` commands with validated ranges of 33–43°F for the refrigerator and −7–5°F for the freezer on the tested model.
- Retained command IDs `FRDRYF` and `FRDRYZ` for IoX compatibility; no optimistic status updates.

## 0.5.4 — Beta

- Documented automatic discovery, real-time status, fallback polling, IoX integration, installation, and configuration.
- eISY tested; Polisy compatibility unconfirmed.
