"""Vacuum entity for Narwal robot vacuum."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.vacuum import (
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import NarwalConfigEntry
from .const import CLEAN_MODE_MAP, FAN_SPEED_LIST, FAN_SPEED_MAP, FAN_SPEED_REVERSE, MOP_HUMIDITY_MAP
from .coordinator import NarwalCoordinator
from .entity import NarwalEntity
from .narwal_client import CleanMode, FanLevel, MopHumidity
from .narwal_client.map_renderer import image_to_grid
from .narwal_client.zones import cells_of, fit_zone
from .narwal_client.models import (
    ACTIVITY_CLEANING,
    ACTIVITY_DOCKED,
    ACTIVITY_ERROR,
    ACTIVITY_IDLE,
    ACTIVITY_PAUSED,
    ACTIVITY_RETURNING,
)

try:  # Home Assistant 2026.3+: native "clean area" (rooms mapped to HA areas)
    from homeassistant.components.vacuum import Segment

    _CLEAN_AREA = VacuumEntityFeature.CLEAN_AREA
except ImportError:  # pragma: no cover - older Home Assistant
    Segment = None  # type: ignore[assignment,misc]
    _CLEAN_AREA = VacuumEntityFeature(0)

_LOGGER = logging.getLogger(__name__)

_ACTIVITY = {
    ACTIVITY_CLEANING: VacuumActivity.CLEANING,
    ACTIVITY_DOCKED: VacuumActivity.DOCKED,
    ACTIVITY_IDLE: VacuumActivity.IDLE,
    ACTIVITY_PAUSED: VacuumActivity.PAUSED,
    ACTIVITY_RETURNING: VacuumActivity.RETURNING,
    ACTIVITY_ERROR: VacuumActivity.ERROR,
}

# vacuum.send_command commands that map straight onto a client method.
_SIMPLE_COMMANDS = {
    "wash_mop": "wash_mop",
    "dry_mop": "dry_mop",
    "wash_and_dry_mop": "wash_and_dry_mop",
    "empty_dustbin": "empty_dustbin",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NarwalConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([NarwalVacuum(entry.runtime_data)])


class NarwalVacuum(NarwalEntity, StateVacuumEntity):
    """Representation of a Narwal robot vacuum."""

    _attr_translation_key = "narwal"
    _attr_supported_features = (
        VacuumEntityFeature.STATE
        | VacuumEntityFeature.START
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.PAUSE
        | VacuumEntityFeature.RETURN_HOME
        | VacuumEntityFeature.FAN_SPEED
        | VacuumEntityFeature.LOCATE
        | VacuumEntityFeature.SEND_COMMAND
        | VacuumEntityFeature.MAP
        | _CLEAN_AREA
    )
    _attr_fan_speed_list = FAN_SPEED_LIST

    def __init__(self, coordinator: NarwalCoordinator) -> None:
        super().__init__(coordinator, "vacuum")
        self._segments_issue_raised = False

    @property
    def activity(self) -> VacuumActivity:
        return _ACTIVITY.get(self.state_data.activity, VacuumActivity.IDLE)

    @property
    def fan_speed(self) -> str | None:
        level = self.state_data.fan_level
        return FAN_SPEED_REVERSE.get(level) if level else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self.state_data
        attrs: dict[str, Any] = {
            "status": state.status_text,
            "rooms": {r.room_id: r.display_name for r in state.rooms},
            # Rooms marked no-go in the Narwal app; cleaning them is refused.
            "no_go_rooms": sorted(state.no_go_room_ids),
        }
        if state.current_room_id and state.is_cleaning:
            room = next((r for r in state.rooms if r.room_id == state.current_room_id), None)
            attrs["current_room"] = room.display_name if room else state.current_room_id
        if state.mop_humidity:
            attrs["mop_humidity"] = state.mop_humidity.name.lower()
        return attrs

    # ---- basic control -------------------------------------------------

    async def async_start(self) -> None:
        client = self.coordinator.client
        if self.state_data.is_paused:
            await self._run(client.resume())
        else:
            await self._run(client.start_clean(
                mode=self.coordinator.selected_clean_mode,
                passes=self.coordinator.clean_passes,
            ))
        await self.coordinator.async_request_refresh()

    async def async_stop(self, **kwargs: Any) -> None:
        await self._run(self.coordinator.client.stop())
        await self.coordinator.async_request_refresh()

    async def async_pause(self) -> None:
        await self._run(self.coordinator.client.pause())
        await self.coordinator.async_request_refresh()

    async def async_return_to_base(self, **kwargs: Any) -> None:
        await self._run(self.coordinator.client.return_to_base())
        await self.coordinator.async_request_refresh()

    async def async_locate(self, **kwargs: Any) -> None:
        await self._run(self.coordinator.client.locate())

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        level = FAN_SPEED_MAP.get(fan_speed)
        if level is None:
            raise ServiceValidationError(f"Unknown fan speed {fan_speed!r}; use one of {FAN_SPEED_LIST}")
        await self._run(self.coordinator.client.set_fan_speed(level))
        self.async_write_ha_state()

    # ---- rooms ---------------------------------------------------------

    async def async_get_segments(self) -> list[Any]:
        """Rooms for Home Assistant's area mapping (vacuum.clean_area)."""
        state = self.state_data
        if not state.rooms:
            await self.coordinator.client.fetch_rooms()
        return [
            Segment(id=str(r.room_id), name=r.display_name)
            for r in self.state_data.rooms
        ]

    async def async_clean_segments(self, segment_ids: list[str], **kwargs: Any) -> None:
        room_ids = [int(s) for s in segment_ids]
        await self._clean_rooms(room_ids)

    async def _clean_rooms(
        self,
        room_ids: list[int],
        mode: CleanMode | None = None,
        fan: FanLevel | None = None,
        mop: MopHumidity | None = None,
        passes: int | None = None,
    ) -> None:
        known = {r.room_id for r in self.state_data.rooms}
        unknown = [r for r in room_ids if known and r not in known]
        if unknown:
            raise ServiceValidationError(f"Unknown room id(s) {unknown}; known rooms: {sorted(known)}")
        await self._run(self.coordinator.client.start_clean(
            room_ids=room_ids,
            mode=mode or self.coordinator.selected_clean_mode,
            fan_level=fan,
            mop_humidity=mop,
            passes=passes or self.coordinator.clean_passes,
        ))
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._check_segments_changed()
        super()._handle_coordinator_update()

    @callback
    def _check_segments_changed(self) -> None:
        """Raise HA's repair issue when the robot's rooms change after mapping."""
        if Segment is None or self.registry_entry is None or self._segments_issue_raised:
            return
        last_seen = self.last_seen_segments
        rooms = self.state_data.rooms
        if last_seen is None or not rooms:
            return
        current = {(str(r.room_id), r.display_name) for r in rooms}
        if current != {(s.id, s.name) for s in last_seen}:
            self.async_create_segments_issue()
            self._segments_issue_raised = True

    # ---- send_command --------------------------------------------------

    async def async_send_command(
        self, command: str, params: dict[str, Any] | list[Any] | None = None, **kwargs: Any,
    ) -> None:
        """Extra commands.

        clean_rooms  params: rooms: [ids], mode: "Vacuum & Mop", fan_speed:
                     "Strong", mop_humidity: "wet", passes: 2 (all optional
                     except rooms)
        clean_zones  params: zones: [[x1, y1, x2, y2], ...] as fractions (0-1)
                     of the map camera image from its top-left corner, plus
                     the same optional mode / fan_speed / mop_humidity /
                     passes as clean_rooms; each zone is shrunk to the floor
                     and kept off the dock; dry_run: true only logs the request
        wash_mop | dry_mop | wash_and_dry_mop | empty_dustbin
        """
        p = params if isinstance(params, dict) else {}
        if command == "clean_rooms":
            rooms = p.get("rooms") or []
            if not rooms:
                raise ServiceValidationError("clean_rooms needs params.rooms (a list of room ids)")
            await self._clean_rooms([int(r) for r in rooms], **_clean_options(p))
        elif command == "clean_zones":
            await self._clean_zones(p.get("zones") or [], dry_run=bool(p.get("dry_run")), **_clean_options(p))
        elif command in _SIMPLE_COMMANDS:
            await self._run(getattr(self.coordinator.client, _SIMPLE_COMMANDS[command])())
        else:
            raise ServiceValidationError(
                f"Unknown command {command!r}; supported: clean_rooms, clean_zones, "
                f"{', '.join(_SIMPLE_COMMANDS)}"
            )

    async def _clean_zones(self, zones: list[Any], dry_run: bool = False, **options: Any) -> None:
        """Clean rectangles drawn on the map image (fractions of its size)."""
        if not zones:
            raise ServiceValidationError("clean_zones needs params.zones: [[x1, y1, x2, y2], ...]")
        snapshot = self.state_data.map
        if snapshot is None:
            # Robot asleep at startup: wake it first, map reads never do.
            client = self.coordinator.client
            if client.probably_asleep():
                await self._run(client.wake())
            await client.fetch_rooms()
            snapshot = self.state_data.map
        if snapshot is None:
            raise ServiceValidationError("Map not loaded yet; can't place zones")
        rects = []
        for zone in zones:
            try:
                x1, y1, x2, y2 = (float(v) for v in zone)
            except (TypeError, ValueError):
                raise ServiceValidationError(f"Bad zone {zone!r}; use [x1, y1, x2, y2] (0-1)") from None
            if not all(0.0 <= v <= 1.0 for v in (x1, y1, x2, y2)) or x1 == x2 or y1 == y2:
                raise ServiceValidationError(
                    f"Bad zone {zone!r}; corners are fractions (0-1) of the map image and must differ"
                )
            # Shrunk to the floor and kept off the dock (the robot refuses a zone
            # with the dock inside); the card previews this via narwal/fit_zones.
            fitted = fit_zone(snapshot, cells_of(*image_to_grid(snapshot, x1, y1), *image_to_grid(snapshot, x2, y2)))
            if fitted is None:
                raise ServiceValidationError(f"Zone {zone!r} has no floor to clean (outside the map, or only the dock)")
            rects.append(tuple(float(v) for v in fitted))
        kwargs = {
            "mode": options["mode"] or self.coordinator.selected_clean_mode,
            "fan_level": options["fan"],
            "mop_humidity": options["mop"],
            "passes": options["passes"] or self.coordinator.clean_passes,
        }
        if dry_run:
            # Build the request without sending it: logged and fired as narwal_zone_dry_run.
            from .narwal_client.proto import decode
            request = self.coordinator.client.build_clean_request([], zones=rects, **kwargs)
            data = {"zones": [list(map(float, z)) for z in zones], "rects": [list(r) for r in rects],
                    "task": decode("StartClean_Request", request).get("task", {})}
            _LOGGER.warning("clean_zones dry run, nothing sent: %s", data)
            self.hass.bus.async_fire("narwal_zone_dry_run", data)
            return
        await self._run(self.coordinator.client.clean_zones(rects, **kwargs))
        await self.coordinator.async_request_refresh()


def _clean_options(p: dict[str, Any]) -> dict[str, Any]:
    """Validate the optional mode / fan_speed / mop_humidity / passes params."""
    mode_name = p.get("mode")
    if mode_name is not None and mode_name not in CLEAN_MODE_MAP:
        raise ServiceValidationError(f"Unknown mode {mode_name!r}; use one of {list(CLEAN_MODE_MAP)}")
    fan_name = p.get("fan_speed")
    if fan_name is not None and fan_name not in FAN_SPEED_MAP:
        raise ServiceValidationError(f"Unknown fan_speed {fan_name!r}; use one of {FAN_SPEED_LIST}")
    mop_name = p.get("mop_humidity")
    if mop_name is not None and mop_name not in MOP_HUMIDITY_MAP:
        raise ServiceValidationError(f"Unknown mop_humidity {mop_name!r}; use dry, normal or wet")
    return {
        "mode": CLEAN_MODE_MAP.get(mode_name) if mode_name else None,
        "fan": FAN_SPEED_MAP.get(fan_name) if fan_name else None,
        "mop": MOP_HUMIDITY_MAP.get(mop_name) if mop_name else None,
        "passes": int(p["passes"]) if p.get("passes") else None,
    }
