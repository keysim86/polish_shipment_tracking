from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    CoreState,
    EVENT_HOMEASSISTANT_STARTED,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.components import websocket_api
import voluptuous as vol

from .const import (
    ATTR_TRACKING_NUMBER,
    CONF_COURIER,
    DATA_CARRIER_NUMBERS,
    DATA_FOLLOWED,
    DATA_IGNORED,
    DOMAIN,
    INTEGRATION_VERSION,
    PLATFORMS,
    SERVICE_GET_DPD_MANAGEMENT_URL,
    SERVICE_IGNORE_SHIPMENT,
    SERVICE_TRACK_SHIPMENT,
    SERVICE_UNIGNORE_SHIPMENT,
    SIGNAL_ALLEGRO_UPDATED,
)
from .frontend import JSModuleRegistration
from .coordinator import ShipmentCoordinator
from .followed import FollowedShipments
from .helpers import get_parcel_id
from .ignored import KEY_MAX_LENGTH, KEY_MIN_LENGTH, IgnoredShipments, is_valid_key, normalize_tracking_number

_LOGGER = logging.getLogger(__name__)


async def _async_migrate_unique_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Account-scope per-parcel entity unique_ids.

    Old scheme `{courier}_{number}` (and `_refresh`/`_manage` variants) was not
    scoped per account, so two accounts of the same courier collided. Rewrite to
    `{courier}_{entry_id}_{number}`. Idempotent and per-entry; the refresh-all
    button already carries the entry_id so it is left untouched.
    """
    courier = entry.data.get(CONF_COURIER)
    if not courier:
        return
    prefix = f"{courier}_"
    scoped_prefix = f"{courier}_{entry.entry_id}"

    @callback
    def _migrator(entity_entry: er.RegistryEntry) -> dict | None:
        uid = entity_entry.unique_id or ""
        if not uid.startswith(prefix) or uid.startswith(scoped_prefix):
            return None
        rest = uid[len(prefix):]
        return {"new_unique_id": f"{courier}_{entry.entry_id}_{rest}"}

    await er.async_migrate_entries(hass, entry.entry_id, _migrator)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Shared by every shipment service. Any user can call the services, so
# oversized strings and control characters are refused before they reach the
# stored ignore list, its attribute and the log. The characters are not
# restricted further: the sensors publish tracking numbers exactly as the
# courier returns them, and cards send them back unchanged. _tracking_number
# also requires a few letters or digits, the form the ignore list stores.
TRACKING_NUMBER_SCHEMA = vol.All(
    cv.string,
    vol.Strip,
    vol.Length(min=KEY_MIN_LENGTH, max=KEY_MAX_LENGTH),
    vol.Match(r"^[^\x00-\x1f\x7f]+$"),
)

async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the Shipment Tracking integration."""
    hass.data.setdefault(DOMAIN, {})

    ignored = IgnoredShipments(hass)
    await ignored.async_load()
    hass.data[DOMAIN][DATA_IGNORED] = ignored

    followed = FollowedShipments(hass)
    await followed.async_load()
    hass.data[DOMAIN][DATA_FOLLOWED] = followed

    def _coordinators() -> list[ShipmentCoordinator]:
        return [c for c in hass.data[DOMAIN].values() if isinstance(c, ShipmentCoordinator)]

    def _tracking_number(call: ServiceCall) -> str:
        tracking_number = call.data[ATTR_TRACKING_NUMBER].strip()
        # The ignore list stores the normalized form (ASCII letters and digits):
        # require one it can keep and later un-ignore.
        if not is_valid_key(normalize_tracking_number(tracking_number)):
            raise ServiceValidationError(
                f"tracking_number needs {KEY_MIN_LENGTH}-{KEY_MAX_LENGTH} ASCII letters or digits"
            )
        return tracking_number

    async def async_ignore_shipment(call: ServiceCall) -> None:
        """Hide a shipment on every account until it is un-ignored."""
        tracking_number = _tracking_number(call)
        key = normalize_tracking_number(tracking_number)
        holders = [
            c
            for c in _coordinators()
            if any(
                normalize_tracking_number(get_parcel_id(parcel, c.courier)) == key
                for parcel in (c.data or [])
            )
        ]
        courier = holders[0].courier if holders else None
        sources = [c.entry.entry_id for c in holders]
        if not ignored.async_ignore(tracking_number, courier, sources):
            return
        for coordinator in _coordinators():
            coordinator.async_apply_ignore_list()

    async def async_unignore_shipment(call: ServiceCall) -> None:
        """Track an ignored shipment again."""
        tracking_number = _tracking_number(call)
        if not ignored.async_unignore(tracking_number):
            return
        # The parcel was dropped from coordinator data, so it has to be refetched.
        for coordinator in _coordinators():
            await coordinator.async_request_refresh()

    async def async_track_shipment(call: ServiceCall) -> None:
        """Track a shipment the courier's list does not return (InPost)."""
        tracking_number = "".join(_tracking_number(call).split())
        # First account that can fetch it wins, so it is never followed twice.
        for coordinator in _coordinators():
            if await coordinator.async_track_shipment(tracking_number):
                return
        raise ServiceValidationError(f"No InPost account can fetch shipment {tracking_number}")

    async def async_get_dpd_management_url(call: ServiceCall) -> ServiceResponse:
        """Return DPD's page where the delivery of one parcel is changed.

        A capability link: it goes to the caller only, never on the event bus.
        """
        tracking_number = _tracking_number(call)
        key = normalize_tracking_number(tracking_number)
        for coordinator in _coordinators():
            if coordinator.courier != "dpd":
                continue
            for parcel in coordinator.data or []:
                number = get_parcel_id(parcel, "dpd")
                if not number or normalize_tracking_number(number) != key:
                    continue
                try:
                    url = await coordinator.async_dpd_management_url(number)
                except Exception as err:
                    raise HomeAssistantError(f"DPD did not return the parcel page: {err}") from err
                if not url:
                    raise HomeAssistantError("DPD did not return the parcel page")
                return {"url": url}
        raise ServiceValidationError(f"No DPD account has shipment {tracking_number}")

    service_schema = vol.Schema({vol.Required(ATTR_TRACKING_NUMBER): TRACKING_NUMBER_SCHEMA})
    hass.services.async_register(
        DOMAIN, SERVICE_TRACK_SHIPMENT, async_track_shipment, schema=service_schema
    )
    hass.services.async_register(
        DOMAIN, SERVICE_IGNORE_SHIPMENT, async_ignore_shipment, schema=service_schema
    )
    hass.services.async_register(
        DOMAIN, SERVICE_UNIGNORE_SHIPMENT, async_unignore_shipment, schema=service_schema
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_DPD_MANAGEMENT_URL,
        async_get_dpd_management_url,
        schema=service_schema,
        supports_response=SupportsResponse.ONLY,
    )

    async def async_register_frontend(_event=None) -> None:
        """Register the JavaScript modules after Home Assistant startup."""
        module_register = JSModuleRegistration(hass)
        await module_register.async_register()

    # Websocket handler to expose the integration version to the frontend.
    @websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/version"})
    @websocket_api.async_response
    async def websocket_get_version(
        hass: HomeAssistant,
        connection: websocket_api.ActiveConnection,
        msg: dict,
    ) -> None:
        """Handle version requests from the frontend."""
        connection.send_result(msg["id"], {"version": INTEGRATION_VERSION})

    websocket_api.async_register_command(hass, websocket_get_version)

    # Schedule frontend registration based on HA state.
    if hass.state == CoreState.running:
        await async_register_frontend()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, async_register_frontend)

    return True

@callback
def _rededup_all_allegro(hass: HomeAssistant) -> None:
    """Re-run the cross-courier dedup of every loaded Allegro account.

    Allegro coordinators are resolved dynamically, so this works regardless
    of entry load order and covers multiple Allegro accounts.
    """
    for other in list(hass.data.get(DOMAIN, {}).values()):
        if isinstance(other, ShipmentCoordinator) and other.courier == "allegro":
            other.rededup_from_cache()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up from a config entry."""
    await _async_migrate_unique_ids(hass, entry)

    coordinator = ShipmentCoordinator(hass, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        # Don't leak the DHL-owned aiohttp session if first refresh fails.
        await coordinator.async_close()
        raise

    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Reactive Allegro dedup: when a NON-allegro courier's coordinator updates,
    # re-run every Allegro coordinator's cross-courier dedup so an Allegro copy
    # of a parcel now covered by its real courier is dropped promptly (instead
    # of waiting for Allegro's own ~15-min cycle). Allegro coordinators are
    # resolved dynamically, so this works regardless of entry load order and
    # covers multiple Allegro accounts.
    if coordinator.courier != "allegro":
        @callback
        def _rededup_allegro() -> None:
            _rededup_all_allegro(hass)

        entry.async_on_unload(coordinator.async_add_listener(_rededup_allegro))
        # The first refresh ran before this listener existed: an Allegro
        # account that loaded earlier may show this carrier's parcels.
        _rededup_allegro()
    else:
        @callback
        def _announce_allegro_update() -> None:
            async_dispatcher_send(hass, SIGNAL_ALLEGRO_UPDATED)

        entry.async_on_unload(coordinator.async_add_listener(_announce_allegro_update))
        # Carrier parcels that loaded earlier pick up the first fetch too.
        _announce_allegro_update()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    
    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_close()
            if coordinator.courier == "allegro":
                # Carrier parcels show the Allegro order of this account: drop
                # those details now instead of at their next refresh.
                async_dispatcher_send(hass, SIGNAL_ALLEGRO_UPDATED)
            else:
                # A disabled account no longer hides Allegro copies of its
                # parcels (a reload keeps its numbers, see
                # ShipmentCoordinator._carrier_tracking_numbers).
                _rededup_all_allegro(hass)

    # If no more entries, unregister frontend? 
    # Actually, keep it for now as there might be other entries.
    # The original code did some logic here for global sensor.
    
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the tracking numbers a removed carrier account returned."""
    hass.data.get(DOMAIN, {}).get(DATA_CARRIER_NUMBERS, {}).pop(entry.entry_id, None)
    # Allegro copies of that account's parcels come back right away.
    _rededup_all_allegro(hass)
