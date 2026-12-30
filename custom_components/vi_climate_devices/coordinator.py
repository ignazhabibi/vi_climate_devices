"""DataUpdateCoordinator for Viessmann Climate Devices."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import OAuth2TokenRequestError
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util
from vi_api_client import (
    Device,
    FeatureValue,
    JsonValue,
    ViAuthError,
    ViClient as ViessmannClient,
    ViCommandRejectedError,
    ViError,
    ViRateLimitError,
    redact_sensitive,
)

from .const import DOMAIN, IGNORED_DEVICES
from .exceptions import config_entry_auth_failed, update_failed

_LOGGER = logging.getLogger(__name__)

INVENTORY_INTERVAL = timedelta(hours=24)
INVENTORY_RETRY_INTERVAL = timedelta(hours=1)
RATE_LIMIT_FALLBACK_RETRY_AFTER = timedelta(minutes=5)


def device_key(device: Device) -> str:
    """Return the coordinator data key for a device."""
    return f"{device.gateway_serial}_{device.id}"


class ViClimateDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Device]]):
    """Class to manage fetching Viessmann data."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[ViClimateDataUpdateCoordinator],
        client: ViessmannClient,
        update_interval: timedelta | None = None,
    ) -> None:
        """Initialize the coordinator."""
        # Home Assistant's Undefined sentinel resolves as Unknown in Pyright.
        super().__init__(  # pyright: ignore[reportUnknownMemberType]
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_data",
            update_interval=update_interval or timedelta(seconds=90),
        )
        self._config_entry = entry
        self.client = client
        self._known_devices: list[Device] = []
        self._last_inventory_at: datetime | None = None
        self._inventory_retry_at: datetime | None = None
        self._failed_device_keys: set[str] = set()
        self._device_log_numbers: dict[str, int] = {}
        self._device_removed_listeners: list[Callable[[str], None]] = []
        self._refresh_write_lock = asyncio.Lock()

    def async_add_device_removed_listener(
        self, listener: Callable[[str], None]
    ) -> Callable[[], None]:
        """Register a callback invoked with the unique-ID prefix of a removed device."""
        self._device_removed_listeners.append(listener)

        def remove_listener() -> None:
            if listener in self._device_removed_listeners:
                self._device_removed_listeners.remove(listener)

        return remove_listener

    async def async_remove_devices(self, identifiers: set[tuple[str, str]]) -> None:
        """Remove confirmed-absent devices from retained coordinator state."""
        async with self._refresh_write_lock:
            removed_keys: set[str] = set()
            retained_devices: list[Device] = []
            for device in self._known_devices:
                if (DOMAIN, f"{device.gateway_serial}-{device.id}") in identifiers:
                    removed_keys.add(device_key(device))
                else:
                    retained_devices.append(device)
            self._known_devices = retained_devices

            if self.data:
                self.data = {
                    key: device
                    for key, device in self.data.items()
                    if (DOMAIN, f"{device.gateway_serial}-{device.id}")
                    not in identifiers
                }

            self._failed_device_keys.difference_update(removed_keys)
            for key in removed_keys:
                self._device_log_numbers.pop(key, None)

        removed_prefixes = [
            f"{identifier}-"
            for domain, identifier in sorted(identifiers)
            if domain == DOMAIN
        ]
        for prefix in removed_prefixes:
            for listener in tuple(self._device_removed_listeners):
                listener(prefix)

    def _rate_limit_retry_after(self, err: ViRateLimitError) -> float:
        """Return a polling delay honoring Retry-After or a conservative fallback."""
        min_interval = (
            self.update_interval.total_seconds()
            if self.update_interval is not None
            else 0.0
        )
        requested_delay = (
            err.retry_after
            if err.retry_after is not None
            else RATE_LIMIT_FALLBACK_RETRY_AFTER.total_seconds()
        )
        return max(requested_delay, min_interval)

    def is_device_available(self, device_key: str) -> bool:
        """Return whether the most recent refresh succeeded for a device."""
        return device_key not in self._failed_device_keys

    def _log_device_availability(
        self,
        device_key: str,
        device_number: int,
        error: ViError | None,
        previous_failed_device_keys: set[str],
    ) -> None:
        """Log a device availability transition once."""
        if error is None:
            if device_key in previous_failed_device_keys:
                _LOGGER.info("Device #%s is back online", device_number)
        elif device_key not in previous_failed_device_keys:
            _LOGGER.info(
                "Device #%s is unavailable (%s)", device_number, type(error).__name__
            )

    def _start_reauth(self) -> None:
        """Start Home Assistant reauthentication for the config entry."""
        self._config_entry.async_start_reauth_if_available(self.hass)

    async def async_set_feature(
        self, device_key: str, feature_name: str, value: FeatureValue
    ) -> None:
        """Set a feature while serializing writes with refreshes.

        Raises:
            ValueError: If the device or feature is absent from coordinator data.
            ViCommandRejectedError: If the API or device rejects the command.
        """
        async with self._refresh_write_lock:
            device = self.data.get(device_key)
            if device is None:
                raise ValueError(f"Device {device_key} not found in coordinator data")

            feature = device.get_feature(feature_name)
            if feature is None:
                raise ValueError(f"Feature {feature_name} not found in device data")

            try:
                updated_device = await self.client.set_feature(device, feature, value)
            except ViAuthError as err:
                _LOGGER.warning(
                    "Viessmann authentication failed while writing a feature (%s)",
                    type(err).__name__,
                )
                self._start_reauth()
                raise config_entry_auth_failed() from err
            except ViCommandRejectedError as err:
                _LOGGER.debug(
                    "Feature command response rejected: feature=%s, reason=%s",
                    feature_name,
                    err.reason,
                )
                raise
            _LOGGER.debug("Feature command response accepted: feature=%s", feature_name)
            updated_data = dict(self.data)
            updated_data[device_key] = updated_device
            self._known_devices = list(updated_data.values())
            # A command confirms values, not refresh availability. Preserve
            # the scheduled poll and the outcome of the last refresh.
            self.data = updated_data
            self.async_update_listeners()

    async def async_run_command(
        self,
        device_key: str,
        api_feature_name: str,
        command_name: str,
        parameters: dict[str, JsonValue],
    ) -> None:
        """Run a reported API command that no writable feature represents.

        A command changes no snapshot, so a refresh is requested afterwards.

        Raises:
            ValueError: If the device is absent or the command is not reported.
            ViCommandRejectedError: If the API or device rejects the command.
        """
        async with self._refresh_write_lock:
            device = self.data.get(device_key)
            if device is None:
                raise ValueError(f"Device {device_key} not found in coordinator data")
            try:
                await self.client.run_command(
                    device, api_feature_name, command_name, parameters
                )
            except ViAuthError as err:
                _LOGGER.warning(
                    "Viessmann authentication failed while running a command (%s)",
                    type(err).__name__,
                )
                self._start_reauth()
                raise config_entry_auth_failed() from err
            except ViCommandRejectedError as err:
                _LOGGER.debug(
                    "Command response rejected: command=%s, reason=%s",
                    command_name,
                    err.reason,
                )
                raise
            _LOGGER.debug("Command response accepted: command=%s", command_name)
        await self.async_request_refresh()

    # Overrides a private DataUpdateCoordinator method because no public hook
    # wraps a whole refresh. Keep the signature in sync with Home Assistant.
    async def _async_refresh(
        self,
        log_failures: bool = True,
        raise_on_auth_failed: bool = False,
        scheduled: bool = False,
        raise_on_entry_error: bool = False,
    ) -> None:
        """Refresh data without racing successful writes."""
        async with self._refresh_write_lock:
            await super()._async_refresh(
                log_failures=log_failures,
                raise_on_auth_failed=raise_on_auth_failed,
                scheduled=scheduled,
                raise_on_entry_error=raise_on_entry_error,
            )

    async def _perform_discovery(self) -> None:
        """Perform initial device discovery.

        Fetches all installations and their non-ignored devices to populate the
        internal device registry.

        Raises:
            UpdateFailed: If no installations are found or discovery fails.
        """
        _LOGGER.debug("Performing initial discovery")

        self._known_devices = await self.async_get_full_inventory()
        self._last_inventory_at = dt_util.utcnow()
        self._inventory_retry_at = None

        if not self._known_devices:
            _LOGGER.warning("No devices found during discovery")

    async def async_get_full_inventory(self) -> list[Device]:
        """Return every non-ignored device in a complete account inventory.

        Lists devices without reading their features so ignored devices incur
        no dedicated per-device feature requests and device outages stay
        isolated during polling. When an ignored device shares a gateway with
        a polled device, gateway-wide refreshes still receive the gateway
        response and drop non-requested devices client-side.

        Raises:
            UpdateFailed: If the inventory cannot be completed.
        """
        try:
            installations = await self.client.get_installations()
            if not installations:
                raise update_failed()

            gateways = await self.client.get_gateways()
            gateways_by_installation: dict[str, list[str]] = {}
            for gateway in gateways:
                gateways_by_installation.setdefault(gateway.installation_id, []).append(
                    gateway.serial
                )

            all_devices: list[Device] = []
            for installation in installations:
                _LOGGER.debug(
                    redact_sensitive(
                        f"Fetching devices for installation ID: {installation.id}"
                    )
                )
                for gateway_serial in gateways_by_installation.get(installation.id, ()):
                    devices = await self.client.get_devices(
                        installation.id, gateway_serial
                    )
                    all_devices.extend(devices)
        except OAuth2TokenRequestError:
            raise
        except ViAuthError as err:
            _LOGGER.warning(
                "Viessmann authentication failed during discovery (%s)",
                type(err).__name__,
            )
            raise config_entry_auth_failed() from err
        except ViRateLimitError as err:
            _LOGGER.warning("Viessmann discovery rate limited (%s)", type(err).__name__)
            raise update_failed(retry_after=self._rate_limit_retry_after(err)) from err
        except ViError as err:
            _LOGGER.warning("Viessmann discovery failed (%s)", type(err).__name__)
            raise update_failed() from err

        return [device for device in all_devices if device.id not in IGNORED_DEVICES]

    async def _async_refresh_inventory(self) -> None:
        """Merge a complete inventory into the retained polling device set.

        Transient inventory failures postpone the next inventory attempt so
        healthy known devices keep polling on their regular cadence.
        """
        try:
            inventory = await self.async_get_full_inventory()
        except UpdateFailed as err:
            if isinstance(err.__cause__, ViRateLimitError):
                raise
            self._inventory_retry_at = dt_util.utcnow() + INVENTORY_RETRY_INTERVAL
            _LOGGER.debug(
                "Continuing with known devices after periodic inventory failure"
            )
            return

        known_devices = {device_key(device): device for device in self._known_devices}
        for device in inventory:
            known_devices.setdefault(device_key(device), device)
        self._known_devices = list(known_devices.values())
        self._last_inventory_at = dt_util.utcnow()
        self._inventory_retry_at = None

    def _is_inventory_due(self) -> bool:
        """Return whether a periodic complete account inventory is due."""
        now = dt_util.utcnow()
        if self._inventory_retry_at is not None:
            return now >= self._inventory_retry_at
        return (
            self._last_inventory_at is not None
            and now - self._last_inventory_at >= INVENTORY_INTERVAL
        )

    async def _async_ensure_inventory(self) -> None:
        """Populate initial devices or merge a due periodic inventory."""
        if not self._known_devices and self._last_inventory_at is None:
            await self._perform_discovery()
        elif self._is_inventory_due():
            await self._async_refresh_inventory()

    async def _async_update_data(self) -> dict[str, Device]:
        """Update data via library.

        Refreshes the state of all known devices.

        Returns:
            dict: A dictionary mapping unique device keys to Device objects.

        Raises:
            UpdateFailed: If the update process encounters an unhandled exception.
        """
        await self._async_ensure_inventory()

        updated_data: dict[str, Device] = {}
        failed_device_keys: set[str] = set()
        device_errors: dict[str, ViError] = {}
        previous_failed_device_keys = self._failed_device_keys

        if self._known_devices:
            _LOGGER.debug("Updating %s known devices", len(self._known_devices))
            devices_by_gateway: dict[tuple[str, str], list[Device]] = {}
            for device in self._known_devices:
                gateway_key = (device.installation_id, device.gateway_serial)
                devices_by_gateway.setdefault(gateway_key, []).append(device)

            for gateway_devices in devices_by_gateway.values():
                try:
                    refresh_result = await self.client.refresh_gateway_devices(
                        gateway_devices
                    )

                except ViAuthError as err:
                    _LOGGER.warning(
                        "Viessmann authentication failed while refreshing "
                        "gateway devices (%s)",
                        type(err).__name__,
                    )
                    raise config_entry_auth_failed() from err

                except ViRateLimitError as err:
                    _LOGGER.warning(
                        "Viessmann rate limited while refreshing gateway devices (%s)",
                        type(err).__name__,
                    )
                    raise update_failed(
                        retry_after=self._rate_limit_retry_after(err)
                    ) from err

                except ViError as err:
                    for device in gateway_devices:
                        key = device_key(device)
                        failed_device_keys.add(key)
                        device_errors[key] = err
                        # Keep old data for recovery, but mark its entities unavailable.
                        updated_data[key] = device

                else:
                    refreshed_devices_by_id = {
                        device.id: device for device in refresh_result.refreshed_devices
                    }
                    for device in gateway_devices:
                        key = device_key(device)
                        refreshed_device = refreshed_devices_by_id.get(device.id)
                        if refreshed_device is not None:
                            updated_data[key] = refreshed_device
                            continue

                        error = refresh_result.errors_by_device_id[device.id]
                        failed_device_keys.add(key)
                        device_errors[key] = error
                        # Keep old data for recovery, but mark its entities unavailable.
                        updated_data[key] = device

            self._failed_device_keys = failed_device_keys
            for key in updated_data:
                device_number = self._device_log_numbers.setdefault(
                    key, len(self._device_log_numbers) + 1
                )
                self._log_device_availability(
                    key,
                    device_number,
                    device_errors.get(key),
                    previous_failed_device_keys,
                )

            if failed_device_keys and len(failed_device_keys) == len(updated_data):
                raise update_failed()

            self._known_devices = list(updated_data.values())

        return updated_data
