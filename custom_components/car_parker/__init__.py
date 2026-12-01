"""Car Parker integration — SF street-sweeping reminder."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv

from . import downloader
from .const import (
    ATTR_BLOCK,
    ATTR_ENTITY_ID,
    ATTR_LATITUDE,
    ATTR_LIMITS,
    ATTR_LONGITUDE,
    ATTR_SIDE,
    ATTR_STREET,
    ATTR_TEXT,
    CONF_CAR_TRACKER,
    DOMAIN,
    LOCATION_MISMATCH_THRESHOLD_M,
    SERVICE_CLEAR,
    SERVICE_CONFIRM_SIDE,
    SERVICE_PARK_AT_CAR,
    SERVICE_PARK_HERE,
    SERVICE_PARK_MANUAL,
    SERVICE_PICK_BLOCK,
    SERVICE_SYNC_DATA,
    STATUS_PARKED,
)
from .coordinator import CarParkerCoordinator
from .parking_geo import dist_m

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]

PARK_HERE_SCHEMA = vol.Schema(
    vol.Any(
        vol.Schema(
            {
                vol.Required(ATTR_LATITUDE): vol.Coerce(float),
                vol.Required(ATTR_LONGITUDE): vol.Coerce(float),
            }
        ),
        vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id}),
    )
)

PICK_BLOCK_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_STREET): cv.string,
        vol.Optional(ATTR_LIMITS): cv.string,
    }
)

CONFIRM_SIDE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_SIDE): vol.In(
            [
                "North", "South", "East", "West",
                "NorthEast", "NorthWest", "SouthEast", "SouthWest",
            ]
        )
    }
)

PARK_MANUAL_SCHEMA = vol.Schema(
    vol.Any(
        vol.Schema({vol.Required(ATTR_TEXT): cv.string}),
        vol.Schema(
            {
                vol.Required(ATTR_STREET): cv.string,
                vol.Optional(ATTR_BLOCK): cv.string,
                vol.Required(ATTR_SIDE): cv.string,
            }
        ),
    )
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data_dir = Path(hass.config.config_dir) / "car_parker"
    coordinator = CarParkerCoordinator(hass, data_dir, entry)
    await coordinator.async_setup()
    await coordinator.async_config_entry_first_refresh()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_options))
    _register_services(hass)
    return True


async def _async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when the urgency thresholds change in the UI."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.data[DOMAIN]:
            _unregister_services(hass)
    return unload_ok


def _any_coordinator(hass: HomeAssistant) -> CarParkerCoordinator | None:
    bucket = hass.data.get(DOMAIN, {})
    return next(iter(bucket.values()), None) if bucket else None


def _resolve_coords(
    hass: HomeAssistant, data: dict[str, Any]
) -> tuple[float, float] | None:
    """Return (lat, lng) from a direct lat/lng payload or an entity's state.

    No freshness check here — whatever the tracker currently reports is
    exactly what the user wants logged as "where my car is right now".
    binary_sensor.car_away_from_parked_spot is the ongoing check for
    whether that position has since drifted from the saved spot.
    """
    if ATTR_LATITUDE in data and ATTR_LONGITUDE in data:
        return float(data[ATTR_LATITUDE]), float(data[ATTR_LONGITUDE])
    entity_id = data.get(ATTR_ENTITY_ID)
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        _LOGGER.warning("park_here: entity %s not found", entity_id)
        return None
    lat = state.attributes.get("latitude")
    lng = state.attributes.get("longitude")
    if lat is None or lng is None:
        _LOGGER.warning(
            "park_here: entity %s has no latitude/longitude attributes", entity_id
        )
        return None
    return float(lat), float(lng)


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_PARK_HERE):
        return

    async def _notify_refusal(message: str) -> None:
        await hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": "Car Parker",
                "message": message,
                "notification_id": f"{DOMAIN}_refused",
            },
            blocking=False,
        )

    def _already_parked_here(coord, lat: float, lng: float) -> float | None:
        """Return the distance (m) to the confirmed spot if a new GPS fix
        would just re-park the car where it already is; else None.

        A confirmed spot is only ever a `parked` state that was saved with
        coordinates (the GPS flows); a manually-typed spot has no lat/lng
        and is never considered a match. The threshold is the same one
        binary_sensor.car_away_from_parked_spot uses to decide the car has
        moved, so "hasn't moved" means the same thing everywhere.
        """
        data = coord.data or {}
        if (
            data.get("status") != STATUS_PARKED
            or data.get("lat") is None
            or data.get("lng") is None
        ):
            return None
        d = dist_m(data["lat"], data["lng"], lat, lng)
        return d if d <= LOCATION_MISMATCH_THRESHOLD_M else None

    async def _park_at_coords(coord, lat: float, lng: float, label: str) -> None:
        # Refuse to clobber a confirmed spot with a fresh pick-block prompt
        # when the fix we were handed is where the car is already logged.
        # This is what happens when a cloud car tracker flaps
        # unavailable -> ignition_off and an ignition-off automation fires
        # park_at_car again: the car never moved, so the spot (block, side,
        # sweep schedule, time limit) must survive. To re-pick the block at
        # the same location, call car_parker.clear first.
        same_spot_m = _already_parked_here(coord, lat, lng)
        if same_spot_m is not None:
            _LOGGER.info(
                "%s: fix is %dm from the confirmed spot (<= %dm) — car hasn't "
                "moved, keeping the existing spot",
                label, same_spot_m, LOCATION_MISMATCH_THRESHOLD_M,
            )
            await _notify_refusal(
                f"**{label}** kept your existing spot: the new GPS fix is only "
                f"{round(same_spot_m)}m from where the car is already logged as "
                f"parked. Tap **Clear spot** first if you want to re-pick the block."
            )
            return

        def _do() -> None:
            tl = coord.tl_lookup.find_nearest(lat, lng)
            time_limit = tl.to_dict() if tl else None
            nearby = coord.geo_lookup.find_nearby_blocks(lat, lng, max_blocks=5)
            coord.manager.save_tentative(lat, lng, nearby, time_limit)

        try:
            await hass.async_add_executor_job(_do)
        except Exception as err:
            _LOGGER.error("%s failed: %s", label, err)
        await coord.async_refresh()

    async def _park_here(call: ServiceCall) -> None:
        coord = _any_coordinator(hass)
        if not coord:
            return
        coords = _resolve_coords(hass, dict(call.data))
        if not coords:
            raise vol.Invalid("park_here requires latitude/longitude or entity_id")
        lat, lng = coords
        await _park_at_coords(coord, lat, lng, "park_here")

    async def _park_at_car(call: ServiceCall) -> None:
        coord = _any_coordinator(hass)
        if not coord:
            return
        tracker = coord._entry.options.get(CONF_CAR_TRACKER)
        if not tracker:
            _LOGGER.warning(
                "park_at_car: no car tracker configured (set one in the "
                "Car Parker options)"
            )
            await _notify_refusal(
                "**park_at_car** didn't park: no car tracker is configured. "
                "Set one in the Car Parker options."
            )
            return
        coords = _resolve_coords(hass, {ATTR_ENTITY_ID: tracker})
        if not coords:
            _LOGGER.warning(
                "park_at_car: tracker %s has no latitude/longitude", tracker
            )
            await _notify_refusal(
                f"**park_at_car** didn't park: tracker `{tracker}` has no "
                f"latitude/longitude right now."
            )
            return
        lat, lng = coords
        await _park_at_coords(coord, lat, lng, "park_at_car")

    async def _pick_block(call: ServiceCall) -> None:
        coord = _any_coordinator(hass)
        if not coord:
            return
        try:
            await hass.async_add_executor_job(
                coord.manager.pick_block,
                call.data[ATTR_STREET],
                call.data.get(ATTR_LIMITS),
            )
        except (ValueError, TypeError) as err:
            _LOGGER.error("pick_block failed: %s", err)
        await coord.async_refresh()

    async def _confirm_side(call: ServiceCall) -> None:
        coord = _any_coordinator(hass)
        if not coord:
            return
        try:
            await hass.async_add_executor_job(
                coord.manager.confirm_side, call.data[ATTR_SIDE]
            )
        except ValueError as err:
            _LOGGER.error("confirm_side failed: %s", err)
        await coord.async_refresh()

    async def _park_manual(call: ServiceCall) -> None:
        coord = _any_coordinator(hass)
        if not coord:
            return
        data = dict(call.data)

        def _do() -> None:
            if ATTR_TEXT in data:
                location = coord.manager.parser.parse(data[ATTR_TEXT])
                if not location:
                    raise ValueError(
                        f"Could not parse location: {data[ATTR_TEXT]!r}"
                    )
                coord.manager.save_parking_location(location)
            else:
                coord.manager.save_structured_location(
                    street=data[ATTR_STREET],
                    block_limits=data.get(ATTR_BLOCK),
                    side=data[ATTR_SIDE],
                )

        try:
            await hass.async_add_executor_job(_do)
        except Exception as err:
            _LOGGER.error("park_manual failed: %s", err)
        await coord.async_refresh()

    async def _clear(call: ServiceCall) -> None:
        coord = _any_coordinator(hass)
        if not coord:
            return
        await hass.async_add_executor_job(coord.manager.clear)
        await coord.async_refresh()

    async def _sync_data(call: ServiceCall) -> None:
        coord = _any_coordinator(hass)
        if not coord:
            return
        try:
            await downloader.download_all(hass, coord._data_dir)
            await coord.reload()
        except Exception as err:
            _LOGGER.error("sync_data failed: %s", err)
        await coord.async_refresh()

    hass.services.async_register(DOMAIN, SERVICE_PARK_HERE, _park_here, schema=PARK_HERE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_PARK_AT_CAR, _park_at_car)
    hass.services.async_register(DOMAIN, SERVICE_PICK_BLOCK, _pick_block, schema=PICK_BLOCK_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_CONFIRM_SIDE, _confirm_side, schema=CONFIRM_SIDE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_PARK_MANUAL, _park_manual, schema=PARK_MANUAL_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_CLEAR, _clear)
    hass.services.async_register(DOMAIN, SERVICE_SYNC_DATA, _sync_data)


def _unregister_services(hass: HomeAssistant) -> None:
    for svc in (
        SERVICE_PARK_HERE,
        SERVICE_PARK_AT_CAR,
        SERVICE_PICK_BLOCK,
        SERVICE_CONFIRM_SIDE,
        SERVICE_PARK_MANUAL,
        SERVICE_CLEAR,
        SERVICE_SYNC_DATA,
    ):
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)
