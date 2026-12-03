"""Websocket command narwal/fit_zones .

The card sends the zones as drawn (fractions of the live map image) and gets
back what will really be cleaned: each zone shrunk to the floor and kept off
the dock, or null. Same code as clean_zones, so the preview matches the run.
Read-only: never talks to the robot.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .narwal_client.map_renderer import image_to_grid
from .narwal_client.zones import cells_of, fit_zone, rect_to_image

_FRACTION = vol.All(vol.Coerce(float), vol.Range(min=0, max=1))


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, _fit_zones)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/fit_zones",
    vol.Required("entity_id"): str,
    vol.Required("zones"): [vol.All([_FRACTION], vol.Length(min=4, max=4))],
})
@callback
def _fit_zones(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    reg_entry = er.async_get(hass).async_get(msg["entity_id"])
    entry = hass.config_entries.async_get_entry(reg_entry.config_entry_id) if reg_entry else None
    coordinator = getattr(entry, "runtime_data", None) if entry and entry.domain == DOMAIN else None
    if coordinator is None:
        connection.send_error(msg["id"], "not_found", "Not a Narwal vacuum")
        return
    snapshot = coordinator.client.state.map
    if snapshot is None:
        # No map yet is not "no floor": clean_zones would wake the robot and
        # load it. null makes the card show the zones as drawn.
        connection.send_result(msg["id"], {"map_id": None, "zones": None})
        return
    out = []
    for x1, y1, x2, y2 in msg["zones"]:
        fitted = fit_zone(snapshot, cells_of(*image_to_grid(snapshot, x1, y1), *image_to_grid(snapshot, x2, y2)))
        out.append(rect_to_image(snapshot, fitted) if fitted else None)
    connection.send_result(msg["id"], {"map_id": snapshot.map_id, "zones": out})
