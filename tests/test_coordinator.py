"""Tests for coordinator discovery, refresh, and writes."""

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.number import NumberEntityDescription
from homeassistant.components.select import SelectEntityDescription
from homeassistant.components.switch import SwitchEntityDescription
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    OAuth2TokenRequestError,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from vi_api_client import (
    Device,
    Feature,
    Gateway,
    GatewayDeviceRefreshResult,
    Installation,
    ViAuthError,
    ViClient,
    ViConnectionError,
    ViError,
    ViRateLimitError,
)

from custom_components.vi_climate_devices.const import DOMAIN
from custom_components.vi_climate_devices.coordinator import (
    INVENTORY_INTERVAL,
    INVENTORY_RETRY_INTERVAL,
    RATE_LIMIT_FALLBACK_RETRY_AFTER,
    ViClimateDataUpdateCoordinator,
)
from custom_components.vi_climate_devices.number import ViClimateNumber
from custom_components.vi_climate_devices.select import ViClimateSelect
from custom_components.vi_climate_devices.switch import ViClimateSwitch


def _stub_inventory(client: ViClient, devices: list[Device]) -> None:
    """Stub installation, gateway, and device listing for the supplied devices."""
    installations_by_id: dict[str, Installation] = {}
    gateways_by_key: dict[tuple[str, str], Gateway] = {}
    devices_by_gateway: dict[tuple[str, str], list[Device]] = {}
    for device in devices:
        installations_by_id.setdefault(
            device.installation_id,
            Installation(id=device.installation_id, description="", alias=""),
        )
        key = (device.installation_id, device.gateway_serial)
        gateways_by_key.setdefault(
            key,
            Gateway(
                serial=device.gateway_serial,
                version="1.0",
                status="Online",
                installation_id=device.installation_id,
            ),
        )
        devices_by_gateway.setdefault(key, []).append(device)

    client.get_installations = AsyncMock(
        return_value=list(installations_by_id.values())
    )
    client.get_gateways = AsyncMock(return_value=list(gateways_by_key.values()))
    client.get_devices = AsyncMock(
        side_effect=lambda installation_id, gateway_serial: list(
            devices_by_gateway.get((installation_id, gateway_serial), [])
        )
    )


def _build_coordinator(
    hass: HomeAssistant, client: ViClient
) -> ViClimateDataUpdateCoordinator:
    """Create a coordinator with an explicit config entry for unit tests."""
    return ViClimateDataUpdateCoordinator(hass, MockConfigEntry(), client)


def test_data_coordinator_defaults_to_ninety_second_refreshes(
    hass: HomeAssistant, mock_client
) -> None:
    """Test the default gateway refresh cadence preserves API quota headroom."""
    coordinator = _build_coordinator(hass, mock_client)

    assert coordinator.update_interval == timedelta(seconds=90)


@pytest.mark.asyncio
async def test_data_coordinator_merges_new_devices_from_daily_inventory(
    hass: HomeAssistant, mock_client
) -> None:
    """Test a due inventory adds devices without dropping stale known devices."""
    # Arrange: A previously known device is absent from a successful fresh inventory.
    retained_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    discovered_device = _build_device(device_id="device-1", gateway_serial="gw-new")
    _stub_inventory(mock_client, [discovered_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=[
            _refresh_result([retained_device]),
            _refresh_result([discovered_device]),
        ]
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [retained_device]
    coordinator._last_inventory_at = dt_util.utcnow() - timedelta(days=1)

    # Act: Run the regular coordinator refresh after the discovery interval elapsed.
    data = await coordinator._async_update_data()

    # Assert: Both devices remain in the polling data after fresh discovery.
    assert data == {
        "gw-main_device-0": retained_device,
        "gw-new_device-1": discovered_device,
    }
    mock_client.get_installations.assert_awaited_once()
    mock_client.get_gateways.assert_awaited_once()
    mock_client.get_devices.assert_awaited_once_with("installation-1", "gw-new")


def _build_device(
    *,
    device_id: str,
    gateway_serial: str,
    model_id: str = "Vitocal250A",
) -> Device:
    """Create a minimal Viessmann device for coordinator tests."""
    return Device(
        id=device_id,
        gateway_serial=gateway_serial,
        installation_id="installation-1",
        model_id=model_id,
        device_type="heating",
        status="online",
        features=[
            Feature(
                name="heating.sensors.temperature.outside",
                value=12.2,
                unit="celsius",
                is_enabled=True,
                is_ready=True,
            )
        ],
    )


def _make_reauth_error() -> OAuth2TokenRequestReauthError:
    """Create a reauth-class OAuth token error."""
    return OAuth2TokenRequestReauthError(
        request_info=MagicMock(),
        history=(),
        status=400,
        message="Bad Request",
        headers=MagicMock(),
        domain="vi_climate_devices",
    )


def _make_token_error() -> OAuth2TokenRequestError:
    """Create a transient OAuth token error."""
    return OAuth2TokenRequestError(
        request_info=MagicMock(),
        history=(),
        status=500,
        message="Internal Server Error",
        headers=MagicMock(),
        domain="vi_climate_devices",
    )


def _build_curve_device(slope: float, shift: float) -> Device:
    """Create a device exposing both heating-curve command parameters."""
    return Device(
        id="device-0",
        gateway_serial="gw-main",
        installation_id="installation-1",
        model_id="Vitocal250A",
        device_type="heating",
        status="online",
        features=[
            Feature(
                name="heating.circuits.0.heating.curve.shift",
                value=shift,
                unit="celsius",
                is_enabled=True,
                is_ready=True,
            ),
            Feature(
                name="heating.circuits.0.heating.curve.slope",
                value=slope,
                unit="celsius",
                is_enabled=True,
                is_ready=True,
            ),
        ],
    )


def _refresh_result(
    refreshed_devices: list[Device],
    errors_by_device_id: dict[str, ViError] | None = None,
) -> GatewayDeviceRefreshResult:
    """Build a gateway refresh result for coordinator tests."""
    return GatewayDeviceRefreshResult(refreshed_devices, errors_by_device_id or {})


def _successful_gateway_refresh(devices: list[Device]) -> GatewayDeviceRefreshResult:
    """Return a complete refresh result for the supplied gateway devices."""
    return _refresh_result(devices)


def _build_select_and_switch_device(
    active_program: str, is_one_time_charge_active: bool
) -> Device:
    """Create a device exposing commands on the select and switch platforms."""
    return Device(
        id="device-0",
        gateway_serial="gw-main",
        installation_id="installation-1",
        model_id="Vitocal250A",
        device_type="heating",
        status="online",
        features=[
            Feature(
                name="heating.circuits.0.operating.programs.active",
                value=active_program,
                unit="",
                is_enabled=True,
                is_ready=True,
            ),
            Feature(
                name="heating.dhw.oneTimeCharge.active",
                value=is_one_time_charge_active,
                unit="",
                is_enabled=True,
                is_ready=True,
            ),
        ],
    )


@pytest.mark.asyncio
async def test_data_coordinator_raises_when_no_installations_exist(
    hass: HomeAssistant, mock_client
) -> None:
    """Test discovery raises UpdateFailed when the account has no installations."""
    # Arrange: Return an empty installation list from the Viessmann client.
    mock_client.get_installations = AsyncMock(return_value=[])
    coordinator = _build_coordinator(hass, mock_client)

    # Act and assert: The first refresh reports a translated retryable error.
    with pytest.raises(UpdateFailed) as error:
        await coordinator._async_update_data()

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "setup_not_ready"
    assert error.value.translation_placeholders is None


@pytest.mark.asyncio
async def test_async_set_feature_translates_auth_and_rejects_missing_data(
    hass: HomeAssistant, mock_client
) -> None:
    """Keep feature-write errors translated without leaking client details."""
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {}
    with pytest.raises(ValueError, match="Device missing"):
        await coordinator.async_set_feature("missing", "feature", 1)

    device = _build_device(device_id="device-0", gateway_serial="gw-main")
    coordinator.data = {"device": device}
    with pytest.raises(ValueError, match="Feature missing"):
        await coordinator.async_set_feature("device", "missing", 1)

    feature = device.features[0]
    mock_client.set_feature = AsyncMock(side_effect=ViAuthError("private detail"))
    with pytest.raises(ConfigEntryAuthFailed) as error:
        await coordinator.async_set_feature("device", feature.name, feature.value)
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "authentication_failed"
    assert isinstance(error.value.__cause__, ViAuthError)


@pytest.mark.asyncio
async def test_async_run_command_translates_auth_and_rejects_missing_data(
    hass: HomeAssistant, mock_client
) -> None:
    """Keep command errors translated without leaking client details."""
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {}
    with pytest.raises(ValueError, match="Device missing"):
        await coordinator.async_run_command("missing", "feature", "command", {})

    coordinator.data = {
        "device": _build_device(device_id="device-0", gateway_serial="gw-main")
    }
    mock_client.run_command = AsyncMock(side_effect=ViAuthError("private detail"))
    with pytest.raises(ConfigEntryAuthFailed) as error:
        await coordinator.async_run_command("device", "feature", "command", {})
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "authentication_failed"
    assert isinstance(error.value.__cause__, ViAuthError)


@pytest.mark.asyncio
async def test_async_run_command_refreshes_after_success(
    hass: HomeAssistant, mock_client
) -> None:
    """Request a refresh because a command changes no snapshot."""
    # Arrange: Accept every command and record refresh requests.
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {
        "device": _build_device(device_id="device-0", gateway_serial="gw-main")
    }
    mock_client.run_command = AsyncMock(return_value=None)

    # Act: Run a command.
    with patch.object(coordinator, "async_request_refresh") as request_refresh:
        await coordinator.async_run_command(
            "device", "feature", "command", {"level": "levelOne"}
        )

    # Assert: The command is sent once and a refresh follows.
    mock_client.run_command.assert_awaited_once()
    request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_data_coordinator_raises_reauth_when_installation_lookup_loses_auth(
    hass: HomeAssistant, mock_client
) -> None:
    """Test discovery triggers reauth when listing installations loses auth."""
    # Arrange: Reject the initial installation lookup with an auth failure.
    mock_client.get_installations = AsyncMock(side_effect=ViAuthError("token expired"))
    coordinator = _build_coordinator(hass, mock_client)

    # Act and assert: Convert the discovery auth failure into a safe reauth trigger.
    with pytest.raises(ConfigEntryAuthFailed) as error:
        await coordinator._async_update_data()

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "authentication_failed"
    assert error.value.translation_placeholders is None
    assert isinstance(error.value.__cause__, ViAuthError)


@pytest.mark.asyncio
async def test_data_coordinator_discovers_devices_and_filters_ignored_ids(
    hass: HomeAssistant, mock_client
) -> None:
    """Test discovery keeps regular devices and drops configured ignored device ids."""
    # Arrange: Return a real device alongside ignored devices on the same and another gateway.
    active_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    shared_gateway_ignored = _build_device(
        device_id="RoomControl-1",
        gateway_serial="gw-main",
        model_id="RoomControl",
    )
    separate_gateway_ignored = _build_device(
        device_id="gateway",
        gateway_serial="gw-ignored",
        model_id="Gateway",
    )
    _stub_inventory(
        mock_client,
        [active_device, shared_gateway_ignored, separate_gateway_ignored],
    )
    mock_client.get_full_installation_status = AsyncMock()
    mock_client.refresh_device = AsyncMock()
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=_refresh_result([active_device])
    )
    coordinator = _build_coordinator(hass, mock_client)

    # Act: Run the first coordinator refresh with discovery enabled.
    result = await coordinator._async_update_data()

    # Assert: Only the real device is retained and requested in gateway polling.
    assert result == {"gw-main_device-0": active_device}
    assert coordinator._known_devices == [active_device]
    mock_client.refresh_gateway_devices.assert_awaited_once_with([active_device])
    mock_client.get_full_installation_status.assert_not_awaited()
    mock_client.refresh_device.assert_not_awaited()


@pytest.mark.asyncio
async def test_data_coordinator_raises_when_all_device_updates_fail(
    hass: HomeAssistant, mock_client
) -> None:
    """Test refresh fails when no known device can be updated."""
    # Arrange: Seed one known device and make its refresh raise a transient error.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=ViConnectionError("device offline")
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]

    # Act and assert: Treat the failed poll as a translated unavailable update.
    with pytest.raises(UpdateFailed) as error:
        await coordinator._async_update_data()

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "setup_not_ready"
    assert error.value.translation_placeholders is None

    # Assert: Keep the immutable device reference for a later recovery attempt.
    assert coordinator._known_devices == [known_device]
    assert not coordinator.is_device_available("gw-main_device-0")


@pytest.mark.asyncio
async def test_data_coordinator_marks_only_failed_device_unavailable(
    hass: HomeAssistant, mock_client
) -> None:
    """Test partial refresh failures only make the affected device unavailable."""
    # Arrange: Refresh one device and fail the second device with a transient error.
    refreshed_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    failing_device = _build_device(device_id="device-1", gateway_serial="gw-backup")
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=[
            _refresh_result([refreshed_device]),
            ViConnectionError("device offline"),
        ]
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [refreshed_device, failing_device]
    coordinator._failed_device_keys = {"gw-main_device-0"}

    # Act: Refresh the coordinator with one successful and one failed device poll.
    result = await coordinator._async_update_data()

    # Assert: Preserve the failed device for recovery while exposing its outage.
    assert result == {
        "gw-main_device-0": refreshed_device,
        "gw-backup_device-1": failing_device,
    }
    assert coordinator.is_device_available("gw-main_device-0")
    assert not coordinator.is_device_available("gw-backup_device-1")


@pytest.mark.asyncio
async def test_data_coordinator_batches_devices_by_gateway_without_single_refreshes(
    hass: HomeAssistant, mock_client
) -> None:
    """Test gateway batches isolate device errors without single-device refreshes."""
    # Arrange: Two devices share a gateway while a third uses another gateway.
    refreshed_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    failed_device = _build_device(device_id="device-1", gateway_serial="gw-main")
    backup_device = _build_device(device_id="device-2", gateway_serial="gw-backup")
    device_error = ViConnectionError("device offline")
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=[
            _refresh_result([refreshed_device], {failed_device.id: device_error}),
            _refresh_result([backup_device]),
        ]
    )
    mock_client.refresh_device = AsyncMock()
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [refreshed_device, failed_device, backup_device]

    # Act: Refresh every known device through its gateway-scoped batch.
    result = await coordinator._async_update_data()

    # Assert: Each gateway has one batch and only the reported device is unavailable.
    assert result == {
        "gw-main_device-0": refreshed_device,
        "gw-main_device-1": failed_device,
        "gw-backup_device-2": backup_device,
    }
    assert mock_client.refresh_gateway_devices.await_args_list[0].args == (
        [refreshed_device, failed_device],
    )
    assert mock_client.refresh_gateway_devices.await_args_list[1].args == (
        [backup_device],
    )
    mock_client.refresh_device.assert_not_awaited()
    assert coordinator.is_device_available("gw-main_device-0")
    assert not coordinator.is_device_available("gw-main_device-1")
    assert coordinator.is_device_available("gw-backup_device-2")


@pytest.mark.asyncio
async def test_data_coordinator_logs_partial_device_outage_and_recovery_once(
    hass: HomeAssistant, mock_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a partial device outage and recovery are each logged once."""
    # Arrange: Keep one device reachable while the other fails repeatedly.
    refreshed_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    failing_device = _build_device(device_id="device-1", gateway_serial="gw-backup")
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [refreshed_device, failing_device]

    with caplog.at_level(
        logging.INFO, logger="custom_components.vi_climate_devices.coordinator"
    ):
        # Act: Poll through an outage, repeated failure, and recovery.
        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=[
                _refresh_result([refreshed_device]),
                ViConnectionError("device offline for gw-backup_device-1"),
            ]
        )
        await coordinator._async_update_data()
        assert not coordinator.is_device_available("gw-backup_device-1")

        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=[
                _refresh_result([refreshed_device]),
                ViConnectionError("device offline for gw-backup_device-1"),
            ]
        )
        await coordinator._async_update_data()
        assert not coordinator.is_device_available("gw-backup_device-1")

        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=[
                _refresh_result([refreshed_device]),
                _refresh_result([failing_device]),
            ]
        )
        await coordinator._async_update_data()
        # Act: Poll once more after recovery without a duplicate transition.
        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=[
                _refresh_result([refreshed_device]),
                _refresh_result([failing_device]),
            ]
        )
        await coordinator._async_update_data()

    # Assert: Device-specific transitions are unambiguous and never repeated.
    assert coordinator.is_device_available("gw-backup_device-1")
    assert [record.getMessage() for record in caplog.records] == [
        "Device #2 is unavailable (ViConnectionError)",
        "Device #2 is back online",
    ]


@pytest.mark.asyncio
async def test_device_log_number_survives_later_gateway_discovery(
    hass: HomeAssistant, mock_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep a recovering device identifiable when another gateway gains a device."""
    # Arrange: The second device fails while the first gateway is healthy.
    first = _build_device(device_id="device-0", gateway_serial="gw-main")
    failing = _build_device(device_id="device-1", gateway_serial="gw-backup")
    discovered = _build_device(device_id="device-2", gateway_serial="gw-main")
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [first, failing]

    with caplog.at_level(
        logging.INFO, logger="custom_components.vi_climate_devices.coordinator"
    ):
        # Act: Record the outage before the additional device is discovered.
        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=[
                _refresh_result([first]),
                ViConnectionError("private gateway detail"),
            ]
        )
        await coordinator._async_update_data()

        # Act: Add a device to the first gateway and recover the second.
        coordinator._known_devices.append(discovered)
        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=[
                _refresh_result([first, discovered]),
                _refresh_result([failing]),
            ]
        )
        await coordinator._async_update_data()

    # Assert: The recovered device keeps its original anonymous number.
    assert [record.getMessage() for record in caplog.records] == [
        "Device #2 is unavailable (ViConnectionError)",
        "Device #2 is back online",
    ]


@pytest.mark.asyncio
async def test_data_coordinator_logs_full_device_outage_and_recovery_once(
    hass: HomeAssistant, mock_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a full device outage does not repeat device or coordinator logs."""
    # Arrange: A single known device becomes unreachable for two refreshes.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]

    with caplog.at_level(
        logging.INFO, logger="custom_components.vi_climate_devices.coordinator"
    ):
        # Act: Use coordinator refreshes to include its built-in full-outage logging.
        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=ViConnectionError("device offline")
        )
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert not coordinator.is_device_available("gw-main_device-0")

        mock_client.refresh_gateway_devices = AsyncMock(
            return_value=_refresh_result([known_device])
        )
        await coordinator.async_refresh()
        await coordinator.async_refresh()

    # Assert: Each device and coordinator transition is emitted once.
    assert coordinator.is_device_available("gw-main_device-0")
    assert [record.getMessage() for record in caplog.records] == [
        "Device #1 is unavailable (ViConnectionError)",
        "Error fetching vi_climate_devices_data data: setup_not_ready",
        "Device #1 is back online",
        "Fetching vi_climate_devices_data data recovered",
    ]


@pytest.mark.asyncio
async def test_data_coordinator_raises_reauth_when_device_update_loses_auth(
    hass: HomeAssistant, mock_client
) -> None:
    """Test refresh raises ConfigEntryAuthFailed when device polling loses auth."""
    # Arrange: Seed one known device and make the update raise ViAuthError.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=ViAuthError("token expired")
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]

    # Act and assert: The auth failure is a translated Home Assistant reauth error.
    with pytest.raises(ConfigEntryAuthFailed) as error:
        await coordinator._async_update_data()

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "authentication_failed"
    assert error.value.translation_placeholders is None
    assert isinstance(error.value.__cause__, ViAuthError)


@pytest.mark.asyncio
async def test_data_coordinator_propagates_oauth_reauth_error(
    hass: HomeAssistant, mock_client
) -> None:
    """Test polling preserves an OAuth error that requires reauthentication."""
    # Arrange: Seed a device and reject its refresh token during polling.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    reauth_error = _make_reauth_error()
    mock_client.refresh_gateway_devices = AsyncMock(side_effect=reauth_error)
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]

    # Act and Assert: Home Assistant receives the original reauth-class error.
    with pytest.raises(OAuth2TokenRequestReauthError) as raised_error:
        await coordinator._async_update_data()
    assert raised_error.value is reauth_error


@pytest.mark.asyncio
async def test_data_coordinator_propagates_transient_oauth_error(
    hass: HomeAssistant, mock_client
) -> None:
    """Test polling preserves a transient OAuth error for coordinator retry."""
    # Arrange: Seed a device and simulate a temporary token endpoint failure.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    token_error = _make_token_error()
    mock_client.refresh_gateway_devices = AsyncMock(side_effect=token_error)
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]

    # Act and Assert: Home Assistant receives the original retryable error.
    with pytest.raises(OAuth2TokenRequestError) as raised_error:
        await coordinator._async_update_data()
    assert raised_error.value is token_error


@pytest.mark.asyncio
async def test_data_coordinator_does_not_log_recovery_before_aborted_refresh_commits(
    hass: HomeAssistant, mock_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an OAuth-aborted refresh does not prematurely recover a device."""
    # Arrange: Device A was unavailable before device B aborts the next refresh.
    recovered_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    auth_failed_device = _build_device(device_id="device-1", gateway_serial="gw-backup")
    token_error = _make_token_error()
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=[_refresh_result([recovered_device]), token_error]
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [recovered_device, auth_failed_device]
    coordinator._failed_device_keys = {"gw-main_device-0"}

    with (
        caplog.at_level(
            logging.INFO, logger="custom_components.vi_climate_devices.coordinator"
        ),
        pytest.raises(OAuth2TokenRequestError) as raised_error,
    ):
        # Act and assert: Abort before committing the partially refreshed state.
        await coordinator._async_update_data()

    # Assert: Retain availability and defer the recovery transition log.
    assert raised_error.value is token_error
    assert not coordinator.is_device_available("gw-main_device-0")
    assert [record.getMessage() for record in caplog.records] == []


@pytest.mark.asyncio
async def test_confirmed_write_survives_partial_failure_and_recovery(
    hass: HomeAssistant, mock_client
) -> None:
    """Keep confirmed state while only the failed device becomes unavailable."""
    # Arrange: Seed two discovered devices with a confirmed slope for the first.
    device_key = "gw-main_device-0"
    other_key = "gw-main_device-1"
    feature_name = "heating.circuits.0.heating.curve.slope"
    initial_device = _build_curve_device(slope=0.7, shift=0.0)
    written_device = _build_curve_device(slope=1.2, shift=0.0)
    recovered_device = _build_curve_device(slope=1.3, shift=0.0)
    other_device = replace(initial_device, id="device-1")
    other_written_device = replace(written_device, id="device-1")
    _stub_inventory(mock_client, [initial_device, other_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=_refresh_result([initial_device, other_device])
    )
    coordinator = _build_coordinator(hass, mock_client)
    await coordinator.async_refresh()
    entity = ViClimateNumber(
        coordinator, device_key, feature_name, NumberEntityDescription(key=feature_name)
    )
    other_entity = ViClimateNumber(
        coordinator, other_key, feature_name, NumberEntityDescription(key=feature_name)
    )
    mock_client.set_feature = AsyncMock(return_value=written_device)
    await coordinator.async_set_feature(device_key, feature_name, 1.2)

    # Act: The written device fails to poll while the second device stays reachable.
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=_refresh_result(
            [other_device], {"device-0": ViConnectionError("device offline")}
        )
    )
    await coordinator.async_refresh()

    # Assert: Preserve the confirmed write internally and isolate availability.
    assert coordinator.data[device_key] is written_device
    assert not entity.available
    assert other_entity.available

    # Act: Confirm a new slope for the reachable second device.
    mock_client.set_feature = AsyncMock(return_value=other_written_device)
    await coordinator.async_set_feature(other_key, feature_name, 1.2)

    # Assert: The second device updates without recovering the first.
    assert other_entity.native_value == 1.2
    assert not entity.available

    # Act: Recover the failed device and publish its current state.
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=_refresh_result([recovered_device, other_written_device])
    )
    await coordinator.async_refresh()

    # Assert: Recovery polls the retained confirmed state and restores availability.
    assert mock_client.refresh_gateway_devices.call_args.args[0][0] is written_device
    assert entity.available
    assert entity.native_value == 1.3
    assert other_entity.available

    # Act: Update the recovered device.
    mock_client.set_feature.return_value = _build_curve_device(slope=1.4, shift=0.0)
    await coordinator.async_set_feature(device_key, feature_name, 1.4)

    # Assert: The write starts from the device confirmed by recovery.
    assert mock_client.set_feature.call_args.args[0] is recovered_device
    assert entity.native_value == 1.4


@pytest.mark.asyncio
async def test_refresh_waits_for_write_and_polls_confirmed_device(
    hass: HomeAssistant, mock_client
) -> None:
    """A queued refresh and subsequent write both use the latest device state."""
    # Arrange: Discover two devices and block a write before it is confirmed.
    device_key = "gw-main_device-0"
    feature_name = "heating.circuits.0.heating.curve.slope"
    initial_device = _build_curve_device(slope=0.7, shift=0.0)
    written_device = _build_curve_device(slope=1.2, shift=0.0)
    other_device = replace(initial_device, id="device-1")
    _stub_inventory(mock_client, [initial_device, other_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=_refresh_result([initial_device, other_device])
    )
    coordinator = _build_coordinator(hass, mock_client)
    await coordinator.async_refresh()
    write_started = asyncio.Event()
    allow_write_to_finish = asyncio.Event()

    async def mock_set_feature(
        device: Device, feature: Feature, value: object
    ) -> Device:
        write_started.set()
        await allow_write_to_finish.wait()
        return written_device

    mock_client.set_feature = AsyncMock(side_effect=mock_set_feature)
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=_successful_gateway_refresh
    )

    # Act: Queue a refresh while the write is still in flight.
    write_task = asyncio.create_task(
        coordinator.async_set_feature(device_key, feature_name, 1.2)
    )
    await write_started.wait()
    refresh_task = asyncio.create_task(coordinator.async_refresh())
    await asyncio.sleep(0)
    mock_client.refresh_gateway_devices.assert_not_called()
    allow_write_to_finish.set()
    await asyncio.gather(write_task, refresh_task)

    # Assert: The refresh retains the confirmed state for a subsequent command.
    assert coordinator.data[device_key] is written_device
    assert mock_client.refresh_gateway_devices.call_args.args[0][0] is written_device
    await coordinator.async_set_feature(device_key, feature_name, 1.2)
    assert mock_client.set_feature.call_args.args[0] is written_device


@pytest.mark.asyncio
async def test_data_coordinator_serializes_writes_per_device(
    hass: HomeAssistant, mock_client
) -> None:
    """Test a queued write resolves its feature from the previous write result."""
    # Arrange: Queue a curve-shift write behind a blocked curve-slope write.
    device_key = "gw-main_device-0"
    initial_device = _build_curve_device(slope=0.7, shift=0.0)
    slope_updated_device = _build_curve_device(slope=1.2, shift=0.0)
    final_device = _build_curve_device(slope=1.2, shift=0.4)
    first_write_started = asyncio.Event()
    allow_first_write_to_finish = asyncio.Event()
    calls: list[tuple[Device, Feature, object]] = []

    async def mock_set_feature(
        device: Device, feature: Feature, value: object
    ) -> Device:
        calls.append((device, feature, value))
        if feature.name.endswith("slope"):
            first_write_started.set()
            await allow_first_write_to_finish.wait()
            return slope_updated_device
        return final_device

    mock_client.set_feature = AsyncMock(side_effect=mock_set_feature)
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {device_key: initial_device}

    # Act: Start two writes for command parameters sharing one device.
    slope_write = asyncio.create_task(
        coordinator.async_set_feature(
            device_key,
            "heating.circuits.0.heating.curve.slope",
            1.2,
        )
    )
    await first_write_started.wait()
    shift_write = asyncio.create_task(
        coordinator.async_set_feature(
            device_key,
            "heating.circuits.0.heating.curve.shift",
            0.4,
        )
    )
    await asyncio.sleep(0)
    allow_first_write_to_finish.set()
    await asyncio.gather(slope_write, shift_write)

    # Assert: The queued write uses the device returned by the first command.
    assert calls[1][0] is slope_updated_device
    assert calls[1][1].value == 0.0
    assert coordinator.data[device_key] is final_device


@pytest.mark.asyncio
async def test_platform_commands_share_current_device_state(
    hass: HomeAssistant, mock_client
) -> None:
    """Test select and switch actions serialize through the shared coordinator."""
    # Arrange: Block a select command before dispatching a switch command.
    device_key = "gw-main_device-0"
    select_feature_name = "heating.circuits.0.operating.programs.active"
    switch_feature_name = "heating.dhw.oneTimeCharge.active"
    initial_device = _build_select_and_switch_device("eco", False)
    select_updated_device = _build_select_and_switch_device("heating", False)
    final_device = _build_select_and_switch_device("heating", True)
    first_write_started = asyncio.Event()
    allow_first_write_to_finish = asyncio.Event()
    calls: list[tuple[Device, Feature, object]] = []

    async def mock_set_feature(
        device: Device, feature: Feature, value: object
    ) -> Device:
        calls.append((device, feature, value))
        if feature.name == select_feature_name:
            first_write_started.set()
            await allow_first_write_to_finish.wait()
            return select_updated_device
        return final_device

    mock_client.set_feature = AsyncMock(side_effect=mock_set_feature)
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {device_key: initial_device}
    select_entity = ViClimateSelect(
        coordinator,
        device_key,
        select_feature_name,
        SelectEntityDescription(key=select_feature_name),
    )
    switch_entity = ViClimateSwitch(
        coordinator,
        device_key,
        switch_feature_name,
        SwitchEntityDescription(key=switch_feature_name),
    )
    with (
        patch.object(select_entity, "async_write_ha_state"),
        patch.object(switch_entity, "async_write_ha_state"),
    ):
        # Act: Start platform actions concurrently while the first write is in flight.
        select_write = asyncio.create_task(select_entity.async_select_option("heating"))
        await asyncio.sleep(0)
        if select_write.done():
            select_write.result()
        await first_write_started.wait()
        switch_write = asyncio.create_task(switch_entity.async_turn_on())
        await asyncio.sleep(0)
        allow_first_write_to_finish.set()
        await asyncio.gather(select_write, switch_write)

        # Assert: The switch action received the device confirmed by the select action.
        assert calls[1][0] is select_updated_device
        assert calls[1][1].name == switch_feature_name
        assert calls[1][2] is True
        assert coordinator.data[device_key] is final_device


@pytest.mark.asyncio
async def test_data_coordinator_does_not_overwrite_a_write_with_stale_refresh(
    hass: HomeAssistant, mock_client
) -> None:
    """Test a write waits for an in-progress refresh before updating coordinator data."""
    # Arrange: Start a refresh whose response still contains the old curve slope.
    device_key = "gw-main_device-0"
    initial_device = _build_curve_device(slope=0.7, shift=0.0)
    refreshed_device = _build_curve_device(slope=0.7, shift=0.0)
    written_device = _build_curve_device(slope=1.2, shift=0.0)
    refresh_started = asyncio.Event()
    allow_refresh_to_finish = asyncio.Event()

    async def mock_refresh_gateway_devices(
        devices: list[Device],
    ) -> GatewayDeviceRefreshResult:
        refresh_started.set()
        await allow_refresh_to_finish.wait()
        return _refresh_result([refreshed_device])

    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=mock_refresh_gateway_devices
    )
    mock_client.set_feature = AsyncMock(return_value=written_device)
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {device_key: initial_device}
    coordinator._known_devices = [initial_device]

    # Act: Begin a refresh, then write a new slope before its stale response returns.
    refresh_task = asyncio.create_task(coordinator.async_refresh())
    await refresh_started.wait()
    write_task = asyncio.create_task(
        coordinator.async_set_feature(
            device_key,
            "heating.circuits.0.heating.curve.slope",
            1.2,
        )
    )
    await asyncio.sleep(0)
    assert mock_client.set_feature.call_count == 0
    allow_refresh_to_finish.set()
    await asyncio.gather(refresh_task, write_task)

    # Assert: The completed write remains the coordinator's current device data.
    updated_feature = coordinator.data[device_key].get_feature(
        "heating.circuits.0.heating.curve.slope"
    )
    assert updated_feature is not None
    assert updated_feature.value == 1.2


@pytest.mark.asyncio
async def test_data_coordinator_notifies_entities_after_successful_write(
    hass: HomeAssistant, mock_client
) -> None:
    """Test a successful write publishes the updated device to listeners."""
    # Arrange: Register a listener for a device whose curve slope will change.
    device_key = "gw-main_device-0"
    initial_device = _build_curve_device(slope=0.7, shift=0.0)
    updated_device = _build_curve_device(slope=1.2, shift=0.0)
    mock_client.set_feature = AsyncMock(return_value=updated_device)
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {device_key: initial_device}
    listener_data: list[Device] = []
    coordinator.async_add_listener(
        lambda: listener_data.append(coordinator.data[device_key])
    )

    try:
        # Act: Set the slope through the shared coordinator write path.
        await coordinator.async_set_feature(
            device_key,
            "heating.circuits.0.heating.curve.slope",
            1.2,
        )

        # Assert: Every coordinator entity receives the new immutable device object.
        assert listener_data == [updated_device]
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_frequent_writes_preserve_scheduled_poll(
    hass: HomeAssistant, mock_client, freezer
) -> None:
    """Commands publish immediately without postponing measurement refreshes."""
    # Arrange: Start a coordinator and observe its listener and poll activity.
    coordinator = _build_coordinator(hass, mock_client)
    await coordinator.async_refresh()
    device_key = next(iter(coordinator.data))
    feature_name = "heating.circuits.0.heating.curve.slope"
    listener = MagicMock()
    remove_listener = coordinator.async_add_listener(listener)
    mock_client.refresh_gateway_devices = AsyncMock(
        wraps=mock_client.refresh_gateway_devices
    )

    try:
        # Act: Keep issuing commands more frequently than the 90-second poll.
        for tick in range(1, 13):
            freezer.tick(timedelta(seconds=30))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            await coordinator.async_set_feature(device_key, feature_name, 1.2)

            # Assert: Each command notifies immediately; polls still happen on time.
            scheduled_poll_count = tick // 3
            assert listener.call_count == tick + scheduled_poll_count
            assert (
                mock_client.refresh_gateway_devices.await_count == scheduled_poll_count
            )
            feature = coordinator.data[device_key].get_feature(feature_name)
            assert feature is not None
            assert feature.value == 1.2
    finally:
        remove_listener()
        await coordinator.async_shutdown()

    # Act: Advance time after listener removal and coordinator shutdown.
    listener.reset_mock()
    mock_client.refresh_gateway_devices.reset_mock()
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    # Assert: No poll or notification survives removal and shutdown.
    listener.assert_not_called()
    mock_client.refresh_gateway_devices.assert_not_awaited()


@pytest.mark.parametrize("is_token_failure", [False, True])
@pytest.mark.asyncio
async def test_write_after_full_outage_preserves_availability_until_poll(
    hass: HomeAssistant, mock_client, freezer, is_token_failure: bool
) -> None:
    """Only device refreshes restore availability after device or token failures."""
    # Arrange: Discover two devices and observe their public entity state.
    initial_device = _build_curve_device(slope=0.7, shift=0.0)
    other_device = replace(initial_device, id="device-1")
    written_device = _build_curve_device(slope=1.2, shift=0.0)
    _stub_inventory(mock_client, [initial_device, other_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=_successful_gateway_refresh
    )
    coordinator = _build_coordinator(hass, mock_client)
    await coordinator.async_refresh()
    feature_name = "heating.circuits.0.heating.curve.slope"
    entity = ViClimateNumber(
        coordinator,
        "gw-main_device-0",
        feature_name,
        NumberEntityDescription(key=feature_name),
    )
    other_entity = ViClimateNumber(
        coordinator,
        "gw-main_device-1",
        feature_name,
        NumberEntityDescription(key=feature_name),
    )
    observed_states: list[tuple[bool, bool, float | None]] = []
    remove_listener = coordinator.async_add_listener(
        lambda: observed_states.append(
            (entity.available, other_entity.available, entity.native_value)
        )
    )
    mock_client.refresh_gateway_devices.side_effect = (
        _make_token_error() if is_token_failure else ViConnectionError("offline")
    )
    try:
        # Act: A scheduled poll fails globally.
        freezer.tick(timedelta(minutes=3))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

        # Assert: Both entities are unavailable after the failed poll.
        assert not coordinator.last_update_success
        last_exception = coordinator.last_exception
        assert observed_states == [(False, False, 0.7)]

        # Act: A command succeeds for the first device.
        mock_client.set_feature = AsyncMock(return_value=written_device)
        await coordinator.async_set_feature("gw-main_device-0", feature_name, 1.2)

        # Assert: Publish confirmed values without claiming either device recovered.
        assert observed_states[-1] == (False, False, 1.2)
        assert len(observed_states) == 2
        assert not coordinator.last_update_success
        assert coordinator.last_exception is last_exception

        # Act: The next poll confirms only the written device is reachable.
        mock_client.refresh_gateway_devices.side_effect = None
        mock_client.refresh_gateway_devices.return_value = _refresh_result(
            [written_device], {"device-1": ViConnectionError("other device offline")}
        )
        freezer.tick(timedelta(minutes=3))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

        # Assert: Only the written device becomes available.
        assert observed_states[-1] == (True, False, 1.2)
        assert (
            mock_client.refresh_gateway_devices.call_args_list[-1].args[0][0]
            is written_device
        )

        # Act: The final poll confirms both devices are reachable.
        mock_client.refresh_gateway_devices.side_effect = _successful_gateway_refresh
        freezer.tick(timedelta(minutes=3))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

        # Assert: Both entities are available again.
        assert observed_states[-1] == (True, True, 1.2)
    finally:
        remove_listener()
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_periodic_inventory_failure_keeps_known_devices_polling_with_backoff(
    hass: HomeAssistant, mock_client, freezer
) -> None:
    """Transient 24h inventory failures keep known devices online and back off."""
    # Arrange: One known device is healthy while the 24h inventory fails transiently.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    new_device = _build_device(device_id="device-1", gateway_serial="gw-new")
    mock_client.get_installations = AsyncMock(
        side_effect=ViConnectionError("discovery endpoint down")
    )
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=_refresh_result([known_device])
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]
    coordinator._last_inventory_at = dt_util.utcnow() - INVENTORY_INTERVAL

    # Act: Run the poll where the periodic inventory is due and fails.
    first_data = await coordinator._async_update_data()

    # Assert: The known device still refreshes and remains available.
    assert first_data == {"gw-main_device-0": known_device}
    assert coordinator.is_device_available("gw-main_device-0")
    assert mock_client.get_installations.await_count == 1
    assert mock_client.refresh_gateway_devices.await_count == 1

    # Act: Run the next 90-second poll while the inventory retry backoff is active.
    freezer.tick(timedelta(seconds=90))
    second_data = await coordinator._async_update_data()

    # Assert: Inventory is not retried early; regular polling continues.
    assert second_data == {"gw-main_device-0": known_device}
    assert mock_client.get_installations.await_count == 1
    assert mock_client.refresh_gateway_devices.await_count == 2

    # Act: Advance past the retry backoff and let inventory recover with a new device.
    freezer.tick(INVENTORY_RETRY_INTERVAL)
    _stub_inventory(mock_client, [known_device, new_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=[
            _refresh_result([known_device]),
            _refresh_result([new_device]),
        ]
    )
    third_data = await coordinator._async_update_data()

    # Assert: The retry merges the newly discovered device and resets the backoff.
    assert third_data == {
        "gw-main_device-0": known_device,
        "gw-new_device-1": new_device,
    }
    assert coordinator._inventory_retry_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inventory_error", "expected_exception"),
    [
        pytest.param(ViAuthError("revoked"), ConfigEntryAuthFailed, id="vi-auth-error"),
        pytest.param(
            _make_reauth_error(), OAuth2TokenRequestReauthError, id="oauth-reauth-error"
        ),
        pytest.param(
            ViRateLimitError("limited", retry_after=600.0),
            UpdateFailed,
            id="rate-limit-error",
        ),
    ],
)
async def test_periodic_inventory_propagates_auth_and_rate_limit_errors(
    hass: HomeAssistant,
    mock_client,
    inventory_error: Exception,
    expected_exception: type[Exception],
) -> None:
    """Auth and rate-limit failures during periodic inventory abort immediately."""
    # Arrange: A due periodic inventory hits an auth or rate-limit failure.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    mock_client.get_installations = AsyncMock(side_effect=inventory_error)
    mock_client.refresh_gateway_devices = AsyncMock()
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]
    coordinator._last_inventory_at = dt_util.utcnow() - INVENTORY_INTERVAL

    # Act and assert: The failure aborts before polling gateways.
    with pytest.raises(expected_exception) as raised:
        await coordinator._async_update_data()

    mock_client.refresh_gateway_devices.assert_not_awaited()
    if isinstance(inventory_error, ViRateLimitError):
        assert isinstance(raised.value, UpdateFailed)
        assert raised.value.retry_after == 600.0


@pytest.mark.asyncio
async def test_empty_inventory_waits_for_daily_interval_instead_of_polling_discovery(
    hass: HomeAssistant, mock_client, freezer
) -> None:
    """An account with zero non-ignored devices does not re-run discovery every 90s."""
    # Arrange: Initial discovery finds only an ignored gateway entry.
    ignored_device = _build_device(
        device_id="gateway", gateway_serial="gw-main", model_id="Gateway"
    )
    _stub_inventory(mock_client, [ignored_device])
    coordinator = _build_coordinator(hass, mock_client)

    # Act: Run initial discovery and a follow-up poll 90 seconds later.
    first_data = await coordinator._async_update_data()
    freezer.tick(timedelta(seconds=90))
    second_data = await coordinator._async_update_data()

    # Assert: Discovery ran once and was skipped on the 90-second poll.
    assert first_data == {}
    assert second_data == {}
    mock_client.get_installations.assert_awaited_once()

    # Act: Advance 24 hours and expose a real device in the account.
    freezer.tick(INVENTORY_INTERVAL)
    real_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    _stub_inventory(mock_client, [real_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=_refresh_result([real_device])
    )
    third_data = await coordinator._async_update_data()

    # Assert: The periodic inventory runs after 24 hours and picks up the new device.
    assert third_data == {"gw-main_device-0": real_device}
    mock_client.get_installations.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_retry_after", "expected_retry_after"),
    [
        pytest.param(600.0, 600.0, id="honors-longer-retry-after"),
        pytest.param(5.0, 90.0, id="clamps-short-retry-after-to-poll-interval"),
        pytest.param(0.0, 90.0, id="clamps-zero-retry-after-to-poll-interval"),
        pytest.param(
            None,
            RATE_LIMIT_FALLBACK_RETRY_AFTER.total_seconds(),
            id="uses-fallback-when-retry-after-missing",
        ),
    ],
)
async def test_gateway_rate_limit_stops_remaining_gateways_and_forwards_retry_after(
    hass: HomeAssistant,
    mock_client,
    api_retry_after: float | None,
    expected_retry_after: float | None,
) -> None:
    """HTTP 429 aborts remaining gateway calls and passes retry_after to HA."""
    # Arrange: Two gateways exist; the first returns a rate-limit error.
    first_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    second_device = _build_device(device_id="device-1", gateway_serial="gw-backup")
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=ViRateLimitError("Rate Limit Exceeded", retry_after=api_retry_after)
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [first_device, second_device]

    # Act and assert: Only the first gateway is called and retry_after is forwarded.
    with pytest.raises(UpdateFailed) as error:
        await coordinator._async_update_data()

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "setup_not_ready"
    assert error.value.retry_after == expected_retry_after
    mock_client.refresh_gateway_devices.assert_awaited_once_with([first_device])


@pytest.mark.asyncio
async def test_coordinator_scheduler_waits_for_rate_limit_retry_after(
    hass: HomeAssistant, mock_client, freezer
) -> None:
    """Home Assistant postpones the next poll until Retry-After has elapsed."""
    # Arrange: A coordinator with an active listener hits HTTP 429 with Retry-After=600s.
    known_device = _build_device(device_id="device-0", gateway_serial="gw-main")
    mock_client.refresh_gateway_devices = AsyncMock(
        side_effect=ViRateLimitError("Rate Limit Exceeded", retry_after=600.0)
    )
    coordinator = _build_coordinator(hass, mock_client)
    coordinator._known_devices = [known_device]
    remove_listener = coordinator.async_add_listener(MagicMock())

    try:
        # Act: Trigger the rate-limited refresh, then advance past normal 90s cadence.
        await coordinator.async_refresh()
        assert mock_client.refresh_gateway_devices.await_count == 1

        freezer.tick(timedelta(seconds=300))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

        # Assert: No poll fires during the 600-second Retry-After window.
        assert mock_client.refresh_gateway_devices.await_count == 1

        # Act: Advance past the full 600-second Retry-After delay.
        mock_client.refresh_gateway_devices.side_effect = None
        mock_client.refresh_gateway_devices.return_value = _refresh_result(
            [known_device]
        )
        freezer.tick(timedelta(seconds=305))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

        # Assert: Polling resumes after the Retry-After window and recovers.
        assert mock_client.refresh_gateway_devices.await_count == 2
        assert coordinator.last_update_success
    finally:
        remove_listener()
        await coordinator.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["set_feature", "run_command"])
async def test_write_auth_errors_start_reauth_flow_immediately(
    hass: HomeAssistant, mock_client, operation: str
) -> None:
    """Start Home Assistant reauth immediately when a write hits ViAuthError."""
    # Arrange: Set up the integration with a real config entry.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "abc"})
    entry.add_to_hass(hass)
    mock_client.set_feature = AsyncMock(side_effect=ViAuthError("secret-token"))
    mock_client.run_command = AsyncMock(side_effect=ViAuthError("secret-token"))

    with (
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=mock_client,
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch("custom_components.vi_climate_devices.HAAuth"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = entry.runtime_data
        device_key, device = next(iter(coordinator.data.items()))
        feature_name = device.features[0].name

        # Act: Trigger an auth error on a write without waiting for the next poll.
        write_coro = (
            coordinator.async_set_feature(device_key, feature_name, 1)
            if operation == "set_feature"
            else coordinator.async_run_command(device_key, feature_name, "setLevel", {})
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await write_coro
        await hass.async_block_till_done()

        # Assert: A reauth flow is already in progress for the config entry.
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert any(
            (context := flow.get("context")) is not None
            and context.get("source") == SOURCE_REAUTH
            and context.get("entry_id") == entry.entry_id
            for flow in flows
        )

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_coordinator_error_logs_omit_raw_exception_details(
    hass: HomeAssistant, mock_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Log exception types without leaking raw client messages or URLs."""
    # Arrange: Prepare a coordinator with one device and secret canary strings.
    device = _build_device(device_id="device-0", gateway_serial="gw-main")
    coordinator = _build_coordinator(hass, mock_client)
    coordinator.data = {"gw-main_device-0": device}
    coordinator._known_devices = [device]

    with caplog.at_level(
        logging.DEBUG, logger="custom_components.vi_climate_devices.coordinator"
    ):
        mock_client.set_feature = AsyncMock(
            side_effect=ViAuthError("secret-write-token")
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator.async_set_feature(
                "gw-main_device-0", device.features[0].name, 1
            )

        mock_client.run_command = AsyncMock(
            side_effect=ViAuthError("secret-command-token")
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator.async_run_command(
                "gw-main_device-0", device.features[0].name, "cmd", {}
            )

        mock_client.get_installations = AsyncMock(
            side_effect=ViAuthError("secret-discovery-auth")
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator.async_get_full_inventory()

        mock_client.get_installations = AsyncMock(
            side_effect=ViRateLimitError("https://api.example/secret-rate-limit")
        )
        with pytest.raises(UpdateFailed):
            await coordinator.async_get_full_inventory()

        mock_client.get_installations = AsyncMock(
            side_effect=ViConnectionError("secret-discovery-error")
        )
        with pytest.raises(UpdateFailed):
            await coordinator.async_get_full_inventory()

        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=ViAuthError("secret-refresh-auth")
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

        mock_client.refresh_gateway_devices = AsyncMock(
            side_effect=ViRateLimitError("secret-refresh-rate-limit")
        )
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    # Assert: No raw exception detail leaks while exception classes are logged.
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for canary in (
        "secret-write-token",
        "secret-command-token",
        "secret-discovery-auth",
        "secret-rate-limit",
        "secret-discovery-error",
        "secret-refresh-auth",
        "secret-refresh-rate-limit",
    ):
        assert canary not in logged
    assert "ViAuthError" in logged
    assert "ViRateLimitError" in logged
    assert "ViConnectionError" in logged
