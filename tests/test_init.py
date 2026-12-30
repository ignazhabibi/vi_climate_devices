"""Tests for integration setup, unload, and auth bridge behavior."""

import dataclasses
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientConnectionError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    OAuth2TokenRequestError,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import (
    config_entry_oauth2_flow,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from vi_api_client import (
    Device,
    FixtureViClient,
    Gateway,
    GatewayDeviceRefreshResult,
    Installation,
    ViAuthError,
)

from custom_components.vi_climate_devices import (
    PLATFORMS,
    HAAuth,
    async_remove_config_entry_device,
    async_setup_entry,
)
from custom_components.vi_climate_devices.const import DOMAIN
from custom_components.vi_climate_devices.coordinator import (
    ViClimateDataUpdateCoordinator,
)


def _build_entry() -> MockConfigEntry:
    """Create a config entry with OAuth token data."""
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "token": {
                "access_token": "initial-token",
                "expires_at": 3_800_000_000,
                "refresh_token": "refresh-token",
                "token_type": "Bearer",
            }
        },
    )


def _make_reauth_error() -> OAuth2TokenRequestReauthError:
    """Create a mock OAuth2TokenRequestReauthError for testing."""
    return OAuth2TokenRequestReauthError(
        request_info=MagicMock(),
        history=(),
        status=400,
        message="Bad Request",
        headers=MagicMock(),
        domain=DOMAIN,
    )


def _make_token_error() -> OAuth2TokenRequestError:
    """Create a mock OAuth2TokenRequestError for testing."""
    return OAuth2TokenRequestError(
        request_info=MagicMock(),
        history=(),
        status=500,
        message="Internal Server Error",
        headers=MagicMock(),
        domain=DOMAIN,
    )


@pytest.mark.asyncio
async def test_async_setup_entry_raises_config_entry_auth_failed_on_reauth_error(
    hass: HomeAssistant,
) -> None:
    """Test setup raises ConfigEntryAuthFailed when the refresh token is rejected."""
    # Arrange: Register a config entry and force a reauth-class token error.
    entry = _build_entry()
    entry.add_to_hass(hass)

    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            side_effect=_make_reauth_error(),
        ),
        pytest.raises(ConfigEntryAuthFailed) as error,
    ):
        # Act: A 400-class token error triggers HA's reauth flow.
        await async_setup_entry(hass, entry)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "authentication_failed"
    assert error.value.translation_placeholders is None
    assert isinstance(error.value.__cause__, OAuth2TokenRequestReauthError)


@pytest.mark.asyncio
async def test_async_setup_entry_raises_not_ready_on_transient_token_error(
    hass: HomeAssistant,
) -> None:
    """Test setup schedules a retry for a transient OAuth token error."""
    # Arrange: Register a config entry and force a transient token error.
    entry = _build_entry()
    entry.add_to_hass(hass)

    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            side_effect=_make_token_error(),
        ),
        pytest.raises(ConfigEntryNotReady) as error,
    ):
        # Act: Attempt to set up the integration while OAuth is unavailable.
        await async_setup_entry(hass, entry)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "setup_not_ready"
    assert error.value.translation_placeholders is None
    assert isinstance(error.value.__cause__, OAuth2TokenRequestError)

    # Assert: Setup leaves no runtime data while Home Assistant schedules a retry.
    assert DOMAIN not in hass.data


@pytest.mark.asyncio
async def test_config_entry_setup_retries_when_oauth_implementation_is_unavailable(
    hass: HomeAssistant,
) -> None:
    """Test Home Assistant retries setup when OAuth implementation lookup fails."""
    # Arrange: Register an entry whose OAuth implementation is temporarily unavailable.
    entry = _build_entry()
    entry.add_to_hass(hass)

    with patch(
        "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
        side_effect=config_entry_oauth2_flow.ImplementationUnavailableError(),
    ):
        # Act: Set up the entry through Home Assistant's config-entry lifecycle.
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Assert: Home Assistant leaves the entry queued for a later retry.
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_error", [ClientConnectionError(), TimeoutError()])
async def test_config_entry_setup_retries_when_oauth_token_refresh_transport_fails(
    hass: HomeAssistant, transport_error: ClientConnectionError | TimeoutError
) -> None:
    """Test Home Assistant retries setup after OAuth refresh transport failures."""
    # Arrange: Register an entry whose expired-token refresh cannot reach Viessmann.
    entry = _build_entry()
    entry.data["token"]["expires_at"] = 0
    entry.add_to_hass(hass)

    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            side_effect=transport_error,
        ),
    ):
        # Act: Set up the entry through Home Assistant's config-entry lifecycle.
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Assert: Home Assistant leaves the entry queued for a later retry.
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
async def test_async_setup_entry_stores_coordinator_in_entry_runtime_data(
    hass: HomeAssistant,
) -> None:
    """Test setup stores only the main coordinator in runtime data."""
    # Arrange: Build entry, coordinator, and forward-setup stub for the success path.
    entry = _build_entry()
    entry.add_to_hass(hass)
    client = MagicMock()
    auth_bridge = MagicMock()
    main_coordinator = MagicMock()
    call_order: list[str] = []
    main_coordinator.async_config_entry_first_refresh = AsyncMock(
        side_effect=lambda: call_order.append("refresh")
    )
    forward_entry_setups = AsyncMock(
        side_effect=lambda *_: call_order.append("platforms")
    )

    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch(
            "custom_components.vi_climate_devices.HAAuth",
            return_value=auth_bridge,
        ),
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=client,
        ) as mock_client_class,
        patch(
            "custom_components.vi_climate_devices.ViClimateDataUpdateCoordinator",
            return_value=main_coordinator,
        ) as mock_coordinator_class,
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            forward_entry_setups,
        ),
    ):
        # Act: Set up the integration and store runtime data for the entry.
        result = await async_setup_entry(hass, entry)

    # Assert: Setup succeeds, stores the coordinator on the entry, and forwards all platforms.
    assert result is True
    assert entry.runtime_data is main_coordinator
    assert DOMAIN not in hass.data
    mock_client_class.assert_called_once_with(auth=auth_bridge)
    mock_coordinator_class.assert_called_once_with(hass, entry, client)
    main_coordinator.async_config_entry_first_refresh.assert_awaited_once()
    forward_entry_setups.assert_awaited_once_with(entry, PLATFORMS)
    assert call_order == ["refresh", "platforms"]


def _build_removal_device() -> Device:
    """Return the inventory device corresponding to the removal test registry id."""
    return Device(
        id="device-0",
        gateway_serial="gw-main",
        installation_id="installation-1",
        model_id="Vitocal250A",
        device_type="heating",
        status="online",
        features=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inventory", "expected_result"),
    [
        ([_build_removal_device()], False),
        ([], True),
        (UpdateFailed(), False),
        (TimeoutError(), False),
    ],
)
async def test_device_removal_requires_a_fresh_conclusive_absent_inventory(
    hass: HomeAssistant,
    mock_client: FixtureViClient,
    inventory: list[Device] | UpdateFailed | TimeoutError,
    expected_result: bool,
) -> None:
    """Test removal only succeeds when fresh inventory conclusively lacks device."""
    # Arrange: Register a Home Assistant device associated with this config entry.
    entry = _build_entry()
    entry.add_to_hass(hass)
    coordinator = ViClimateDataUpdateCoordinator(hass, entry, mock_client)
    if isinstance(inventory, Exception):
        coordinator.async_get_full_inventory = AsyncMock(side_effect=inventory)
    else:
        coordinator.async_get_full_inventory = AsyncMock(return_value=inventory)
    entry.runtime_data = coordinator
    device_entry = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "gw-main-device-0")},
    )

    # Act: Ask the integration whether Home Assistant may remove the device.
    result = await async_remove_config_entry_device(hass, entry, device_entry)

    # Assert: Presence and incomplete inventory both reject removal.
    assert result is expected_result
    coordinator.async_get_full_inventory.assert_awaited_once()


@pytest.mark.asyncio
async def test_device_removal_returns_false_after_unload(
    hass: HomeAssistant, mock_client: FixtureViClient
) -> None:
    """Reject device removal cleanly when the config entry is unloaded."""
    # Arrange: Set up and then unload the integration so runtime_data is gone.
    entry = _build_entry()
    entry.add_to_hass(hass)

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
        device_registry = dr.async_get(hass)
        device_entry = dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        )[0]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    # Act: Call the removal callback on the unloaded entry.
    result = await async_remove_config_entry_device(hass, entry, device_entry)

    # Assert: Removal is rejected safely without an AttributeError.
    assert result is False


@pytest.mark.asyncio
async def test_removed_device_is_evicted_from_coordinator_and_not_resurrected(
    hass: HomeAssistant, mock_client: FixtureViClient
) -> None:
    """Evict a removed device from coordinator state so polls do not resurrect it."""
    # Arrange: Set up the integration with two devices on the same gateway.
    base_device = (await mock_client.get_full_installation_status("99999"))[0]
    removed_device = dataclasses.replace(base_device, id="0")
    retained_device = dataclasses.replace(base_device, id="1")
    mock_client.get_installations = AsyncMock(
        return_value=[
            Installation(id=base_device.installation_id, description="", alias="")
        ]
    )
    mock_client.get_gateways = AsyncMock(
        return_value=[
            Gateway(
                serial=base_device.gateway_serial,
                version="1.0",
                status="Online",
                installation_id=base_device.installation_id,
            )
        ]
    )
    mock_client.get_devices = AsyncMock(return_value=[removed_device, retained_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=GatewayDeviceRefreshResult([removed_device, retained_device], {})
    )
    entry = _build_entry()
    entry.add_to_hass(hass)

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
    removed_key = f"{removed_device.gateway_serial}_{removed_device.id}"
    retained_key = f"{retained_device.gateway_serial}_{retained_device.id}"
    coordinator._failed_device_keys.add(removed_key)
    coordinator._device_log_numbers[removed_key] = 1
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    removed_identifier = (
        DOMAIN,
        f"{removed_device.gateway_serial}-{removed_device.id}",
    )
    device_entry = next(
        (
            entry_device
            for entry_device in dr.async_entries_for_config_entry(
                device_registry, entry.entry_id
            )
            if removed_identifier in entry_device.identifiers
        ),
        None,
    )
    assert device_entry is not None

    # Act: Confirm the device is absent in fresh inventory and remove it as HA does.
    mock_client.get_devices = AsyncMock(return_value=[retained_device])
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=GatewayDeviceRefreshResult([retained_device], {})
    )
    assert await async_remove_config_entry_device(hass, entry, device_entry) is True
    device_registry.async_remove_device(device_entry.id)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    # Assert: Only the retained device stays tracked and polled; removed device stays gone.
    assert [device.id for device in coordinator._known_devices] == [retained_device.id]
    assert list(coordinator.data) == [retained_key]
    assert removed_key not in coordinator._failed_device_keys
    assert removed_key not in coordinator._device_log_numbers
    mock_client.refresh_gateway_devices.assert_awaited_once_with([retained_device])
    assert (
        next(
            (
                entry_device
                for entry_device in dr.async_entries_for_config_entry(
                    device_registry, entry.entry_id
                )
                if removed_identifier in entry_device.identifiers
            ),
            None,
        )
        is None
    )

    # Act: If the removed device later reappears in coordinator data, its entities return.
    coordinator.data = {retained_key: retained_device, removed_key: removed_device}
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    # Assert: Entities for the re-added device can be registered again cleanly.
    outside_unique_id = (
        f"{removed_device.gateway_serial}-{removed_device.id}-"
        "heating.sensors.temperature.outside"
    )
    assert (
        entity_registry.async_get_entity_id("sensor", DOMAIN, outside_unique_id)
        is not None
    )

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_config_entry_lifecycle_keeps_runtime_data_when_platform_unload_fails(
    hass: HomeAssistant, mock_client: FixtureViClient
) -> None:
    """Test a failed platform unload keeps the coordinator attached to the entry."""
    entry = _build_entry()
    entry.add_to_hass(hass)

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
        # Arrange: Set up the entry through Home Assistant's lifecycle.
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        runtime_data = entry.runtime_data
        number_component = hass.data["number"]
        unload_platform = AsyncMock(side_effect=HomeAssistantError("unload failed"))

        with patch.object(number_component, "async_unload_entry", unload_platform):
            # Act: Attempt to unload the config entry through Home Assistant.
            result = await hass.config_entries.async_unload(entry.entry_id)

    # Assert: The failure is reported and runtime data stays registered.
    assert result is False
    assert entry.runtime_data is runtime_data
    assert DOMAIN not in hass.data
    unload_platform.assert_awaited_once_with(entry)
    await runtime_data.async_shutdown()


@pytest.mark.asyncio
async def test_haauth_async_get_access_token_returns_refreshed_token(
    hass: HomeAssistant,
) -> None:
    """Test the auth bridge returns the refreshed Home Assistant access token."""
    # Arrange: Provide a Home Assistant OAuth session with a valid token payload.
    oauth_session = MagicMock()
    oauth_session.hass = hass
    oauth_session.token = {"access_token": "fresh-token"}
    oauth_session.async_ensure_token_valid = AsyncMock(return_value=None)
    websession = object()

    with patch(
        "custom_components.vi_climate_devices.async_get_clientsession",
        return_value=websession,
    ):
        auth_bridge = HAAuth(oauth_session)

    # Act: Request the access token through the auth bridge.
    token = await auth_bridge.async_get_access_token()

    # Assert: The bridge reuses the refreshed token and cached aiohttp session.
    assert token == "fresh-token"
    assert auth_bridge.websession is websession
    oauth_session.async_ensure_token_valid.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token_data", "error_message"),
    [
        (object(), "OAuth token is malformed"),
        ([], "OAuth token has no valid access token"),
        ({"access_token": 1}, "OAuth token has no valid access token"),
    ],
)
async def test_haauth_rejects_invalid_access_token_data(
    hass: HomeAssistant, token_data: object, error_message: str
) -> None:
    """Test the auth bridge rejects persisted tokens without a usable access token."""
    # Arrange: Home Assistant's untyped persisted token is malformed or incomplete.
    oauth_session = MagicMock()
    oauth_session.hass = hass
    oauth_session.token = token_data
    oauth_session.async_ensure_token_valid = AsyncMock(return_value=None)

    with patch(
        "custom_components.vi_climate_devices.async_get_clientsession",
        return_value=object(),
    ):
        auth_bridge = HAAuth(oauth_session)

    # Act and Assert: The client-facing bridge consistently reports an auth error.
    with pytest.raises(ViAuthError, match=error_message):
        await auth_bridge.async_get_access_token()


@pytest.mark.asyncio
async def test_haauth_propagates_reauth_token_error(
    hass: HomeAssistant,
) -> None:
    """Test the auth bridge preserves a reauth-class OAuth error."""
    # Arrange: Provide a session that fails with a reauth-class error.
    reauth_error = _make_reauth_error()
    oauth_session = MagicMock()
    oauth_session.hass = hass
    oauth_session.token = {"access_token": "stale-token"}
    oauth_session.async_ensure_token_valid = AsyncMock(
        side_effect=reauth_error,
    )

    with patch(
        "custom_components.vi_climate_devices.async_get_clientsession",
        return_value=object(),
    ):
        auth_bridge = HAAuth(oauth_session)

    # Act and Assert: The coordinator can classify the original reauth error.
    with pytest.raises(OAuth2TokenRequestReauthError) as raised_error:
        await auth_bridge.async_get_access_token()
    assert raised_error.value is reauth_error


@pytest.mark.asyncio
async def test_haauth_propagates_transient_token_error(
    hass: HomeAssistant,
) -> None:
    """Test the auth bridge preserves a transient OAuth token error."""
    # Arrange: Provide a session that fails with a transient token error.
    token_error = _make_token_error()
    oauth_session = MagicMock()
    oauth_session.hass = hass
    oauth_session.token = {"access_token": "stale-token"}
    oauth_session.async_ensure_token_valid = AsyncMock(
        side_effect=token_error,
    )

    with patch(
        "custom_components.vi_climate_devices.async_get_clientsession",
        return_value=object(),
    ):
        auth_bridge = HAAuth(oauth_session)

    # Act and Assert: The coordinator can classify the original transient error.
    with pytest.raises(OAuth2TokenRequestError) as raised_error:
        await auth_bridge.async_get_access_token()
    assert raised_error.value is token_error


@pytest.mark.asyncio
async def test_unload_stops_polling_after_commands(
    hass: HomeAssistant, mock_client: FixtureViClient, freezer
) -> None:
    """Unloading real platforms removes polling after confirmed service writes."""
    entry = _build_entry()
    entry.add_to_hass(hass)
    mock_client.refresh_gateway_devices = AsyncMock(
        wraps=mock_client.refresh_gateway_devices
    )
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
        first_coordinator = entry.runtime_data
        assert first_coordinator.config_entry is entry
        assert DOMAIN not in hass.data
        entity_id = "number.e3_vitocal_16_heating_curve_slope"
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": 1.2},
            blocking=True,
        )
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "1.2"

        # Confirm polling is active before unloading the real entity platforms.
        mock_client.refresh_gateway_devices.reset_mock()
        freezer.tick(timedelta(minutes=3))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        mock_client.refresh_gateway_devices.assert_awaited_once()

        # Reload the same entry and verify it owns one fresh coordinator.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        second_coordinator = entry.runtime_data
        assert second_coordinator is not first_coordinator

        mock_client.refresh_gateway_devices.reset_mock()
        freezer.tick(timedelta(minutes=3))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        mock_client.refresh_gateway_devices.assert_awaited_once()

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert not hasattr(entry, "runtime_data")

        # No request remains scheduled after unload, even across several intervals.
        mock_client.refresh_gateway_devices.reset_mock()
        freezer.tick(timedelta(minutes=9))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        mock_client.refresh_gateway_devices.assert_not_awaited()
