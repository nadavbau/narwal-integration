"""End-to-end tests of the Narwal integration against a fake robot."""

from __future__ import annotations

import pytest
from homeassistant.components.vacuum import VacuumActivity
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.narwal.narwal_client.proto import decode

from .conftest import push

VACUUM = "vacuum.narwal_ehf6crnrgt_narwal_vacuum"


def _eid(hass: HomeAssistant, platform: str, key: str) -> str:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, "narwal", f"abcdef1234567890abcdef1234567890_{key}")
    assert entity_id, f"no {platform} entity for {key}"
    return entity_id


@pytest.fixture
async def setup(hass: HomeAssistant, config_entry, mock_robot):
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    return config_entry.runtime_data


async def test_setup_and_states(hass: HomeAssistant, setup, robot) -> None:
    state = hass.states.get(VACUUM)
    assert state.state == VacuumActivity.DOCKED
    assert state.attributes["fan_speed"] == "Normal"
    assert state.attributes["rooms"] == {1: "Living Room", 2: "Galley", 3: "Toilet"}
    assert state.attributes["status"] == "Docked"
    assert state.attributes["no_go_rooms"] == [3]

    assert hass.states.get(_eid(hass, "sensor", "battery")).state == "87.0"
    assert hass.states.get(_eid(hass, "sensor", "detergent")).state == "installed_and_empty"
    assert hass.states.get(_eid(hass, "sensor", "consumables_due")).state == "1"
    assert hass.states.get(_eid(hass, "binary_sensor", "docked")).state == "on"
    assert hass.states.get(_eid(hass, "binary_sensor", "maintenance_due")).state == "on"
    assert hass.states.get(_eid(hass, "switch", "auto_empty")).state == "on"
    assert hass.states.get(_eid(hass, "switch", "child_lock")).state == "off"
    assert hass.states.get(_eid(hass, "switch", "do_not_disturb")).attributes["start"] == "21:00"
    assert hass.states.get(_eid(hass, "number", "volume")).state == "16.0"
    assert hass.states.get(_eid(hass, "select", "mop_dry_strength")).state == "smart"
    assert hass.states.get(_eid(hass, "select", "mop_humidity")).state == "normal"

    device = setup.client.state
    assert device.firmware_version == "v01.09.01.00"
    assert device.no_go_room_ids == {3}


async def test_start_skips_no_go_rooms(hass: HomeAssistant, setup, robot) -> None:
    await hass.services.async_call("vacuum", "start", {"entity_id": VACUUM}, blocking=True)
    req = decode("StartClean_Request", robot.requests("clean/start_clean")[-1])
    items = req["task"]["items"]
    assert [i["zone"]["zoneId"] for i in items] == [1, 2]
    assert items[0]["param"]["mode"] == "CLEAN_MODE_SWEEP_MOP_SYNC"
    assert items[0]["param"]["sweepMopSyncTime"] == 1
    assert req["task"]["taskType"] == "TASK_TYPE_GENERAL_SWEEP_MOP_SYNC"  # what the app sends


async def test_fan_speed_while_docked_applies_to_next_clean(hass: HomeAssistant, setup, robot) -> None:
    await hass.services.async_call(
        "vacuum", "set_fan_speed", {"entity_id": VACUUM, "fan_speed": "Max"}, blocking=True
    )
    assert not robot.requests("clean/set_fan_level")  # robot rejects this while docked
    assert hass.states.get(VACUUM).attributes["fan_speed"] == "Max"

    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": _eid(hass, "select", "clean_mode"), "option": "Vacuum Only"}, blocking=True,
    )
    await hass.services.async_call("vacuum", "start", {"entity_id": VACUUM}, blocking=True)
    param = decode("StartClean_Request", robot.requests("clean/start_clean")[-1])["task"]["items"][0]["param"]
    assert param == {"mode": "CLEAN_MODE_SWEEP", "fanLevel": "FAN_LEVEL_SUPER", "sweepTime": 1}


async def test_clean_rooms_command(hass: HomeAssistant, setup, robot) -> None:
    await hass.services.async_call(
        "vacuum", "send_command",
        {"entity_id": VACUUM, "command": "clean_rooms",
         "params": {"rooms": [2], "mode": "Vacuum then Mop", "fan_speed": "Strong",
                    "mop_humidity": "wet", "passes": 2}},
        blocking=True,
    )
    task = decode("StartClean_Request", robot.requests("clean/start_clean")[-1])["task"]
    assert task["taskType"] == "TASK_TYPE_GENERAL_SWEEP_THEN_MOP"
    item = task["items"][0]
    assert item["zone"] == {"zoneType": "ZONE_TYPE_ROOM", "zoneId": 2}
    assert item["param"] == {
        "mode": "CLEAN_MODE_SWEEP_THEN_MOP", "fanLevel": "FAN_LEVEL_STRONG",
        "mopHumidity": "MOP_HUMIDITY_WET", "sweepTime": 2, "mopTime": 2,
    }
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "vacuum", "send_command",
            {"entity_id": VACUUM, "command": "clean_rooms", "params": {"rooms": [99]}}, blocking=True,
        )


async def test_clean_area_segments(hass: HomeAssistant, setup, robot) -> None:
    entity = hass.data["vacuum"].get_entity(VACUUM)
    segments = await entity.async_get_segments()
    assert [(s.id, s.name) for s in segments] == [("1", "Living Room"), ("2", "Galley"), ("3", "Toilet")]
    await entity.async_clean_segments(["2"])
    req = decode("StartClean_Request", robot.requests("clean/start_clean")[-1])
    assert [i["zone"]["zoneId"] for i in req["task"]["items"]] == [2]


async def test_pushes_drive_activity(hass: HomeAssistant, setup) -> None:
    client = setup.client
    cleaning = {
        "batteryPercentage": 80.0,
        "robotTaskStatus": {"task": "TASK_TYPE_COMPOSITE_CLEAN",
                            "compositeCleanStatus": "COMPOSITE_CLEAN_STATUS_ROOM_SWEEP"},
        "fanLevel": "FAN_LEVEL_STRONG",
    }
    push(hass, client, "status/robot_base_status", "RobotBaseStatus", cleaning)
    push(hass, client, "status/working_status", "WorkingStatus",
         {"timeConsuming": 120, "coveredArea": 3.5, "cleaningZoneId": 2})
    await hass.async_block_till_done()
    state = hass.states.get(VACUUM)
    assert state.state == VacuumActivity.CLEANING
    assert state.attributes["fan_speed"] == "Strong"
    assert state.attributes["current_room"] == "Galley"
    assert hass.states.get(_eid(hass, "sensor", "cleaned_area")).state == "3.5"
    assert hass.states.get(_eid(hass, "sensor", "current_room")).state == "Galley"

    paused = {**cleaning, "robotTaskStatus": {**cleaning["robotTaskStatus"], "pauseStatus": True}}
    push(hass, client, "status/robot_base_status", "RobotBaseStatus", paused)
    await hass.async_block_till_done()
    assert hass.states.get(VACUUM).state == VacuumActivity.PAUSED

    returning = {**cleaning, "robotTaskStatus": {"task": "TASK_TYPE_RECALL",
                                                  "recallStatus": "RECALL_STATUS_BACK_TO_STATION"}}
    push(hass, client, "status/robot_base_status", "RobotBaseStatus", returning)
    await hass.async_block_till_done()
    assert hass.states.get(VACUUM).state == VacuumActivity.RETURNING

    error = {**returning, "robotTaskStatus": {"task": "TASK_TYPE_IDLE",
                                               "idleStatus": "IDLE_STATUS_OUTSIDE_STATION"},
             "errorCode": [{"identityCode": 0x01010013, "level": 2}]}
    push(hass, client, "status/robot_base_status", "RobotBaseStatus", error)
    await hass.async_block_till_done()
    assert hass.states.get(VACUUM).state == VacuumActivity.ERROR
    assert "overflow" in hass.states.get(_eid(hass, "sensor", "error")).state.lower()


async def test_settings_write(hass: HomeAssistant, setup, robot) -> None:
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": _eid(hass, "switch", "child_lock")}, blocking=True
    )
    assert decode("SetConfig_Request", robot.requests("config/set")[-1]) == {"childLockEnabled": True}
    assert hass.states.get(_eid(hass, "switch", "child_lock")).state == "on"

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": _eid(hass, "switch", "auto_empty")}, blocking=True
    )
    # An explicit False must reach the robot (absent = "unchanged").
    assert decode("SetConfig_Request", robot.requests("config/set")[-1]) == {"dustGatheringEnabled": False}

    await hass.services.async_call(
        "number", "set_value", {"entity_id": _eid(hass, "number", "volume"), "value": 40}, blocking=True
    )
    assert decode("SetConfig_Request", robot.requests("config/set")[-1]) == {"volumePercentage": 40}

    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": _eid(hass, "select", "carpet_strategy"), "option": "avoid"}, blocking=True,
    )
    assert hass.states.get(_eid(hass, "select", "carpet_strategy")).state == "avoid"

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": _eid(hass, "switch", "do_not_disturb")}, blocking=True
    )
    sent = decode("SetConfig_Request", robot.requests("config/set")[-1])
    assert sent == {"disturbMode": {"enabled": False, "beginTime": 21 * 3600, "endTime": 9 * 3600}}


async def test_buttons_and_rejection(hass: HomeAssistant, setup, robot) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": _eid(hass, "button", "wash_and_dry_mop")}, blocking=True
    )
    assert robot.requests("supply/wash_and_dry_mop")

    robot.reject.add("supply/wash_mop")
    with pytest.raises(HomeAssistantError, match="rejected"):
        await hass.services.async_call(
            "button", "press", {"entity_id": _eid(hass, "button", "wash_mop")}, blocking=True
        )


async def test_map_camera(hass: HomeAssistant, setup) -> None:
    from homeassistant.components.camera import async_get_image

    image = await async_get_image(hass, _eid(hass, "camera", "map"))
    assert image.content_type == "image/png"
    assert image.content.startswith(b"\x89PNG")


async def test_unload(hass: HomeAssistant, setup, config_entry) -> None:
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.NOT_LOADED


async def test_codes_the_app_hides_are_not_errors(hass: HomeAssistant, setup) -> None:
    """Seen live: 0x01010072 (level 1) is reported but not in the app's table."""
    idle_with_notice = {
        "batteryPercentage": 100.0,
        "robotTaskStatus": {"task": "TASK_TYPE_IDLE", "idleStatus": "IDLE_STATUS_IN_STATION"},
        "stationContactType": "STATION_CONTACT_TYPE_CONTACTED",
        "errorCode": [{"identityCode": 0x01010072, "level": 1}],
    }
    push(hass, setup.client, "status/robot_base_status", "RobotBaseStatus", idle_with_notice)
    await hass.async_block_till_done()

    assert hass.states.get(VACUUM).state == VacuumActivity.DOCKED
    assert hass.states.get(_eid(hass, "binary_sensor", "problem")).state == "off"
    error = hass.states.get(_eid(hass, "sensor", "error"))
    assert error.state == "No error"
    assert error.attributes["hidden_codes"] == ["0x01010072"]
    assert error.attributes["codes"] == []


async def test_clean_includes_map_id_without_loaded_map(hass: HomeAssistant, setup, robot) -> None:
    """The robot rejects a task without mapId (seen live); fall back to the
    map id it reports in its status when the map itself isn't loaded."""
    client = setup.client
    client.state.map = None
    robot.answer_map = False  # map fetch fails this time
    client.state.base["mapId"] = 1

    await client.start_clean([2])

    task = decode("StartClean_Request", robot.requests("clean/start_clean")[-1])["task"]
    assert task["mapId"] == 1


async def test_clean_zones_command(hass: HomeAssistant, setup, robot, monkeypatch) -> None:
    # The fake dock is one cell left of this zone: no margin around it, so the
    # zone stays whole. This test is about the request format.
    monkeypatch.setattr("custom_components.narwal.narwal_client.zones.DOCK_MARGIN_CELLS", 0)
    # Fake map: 20x10 cells, border left -10 / bottom -5, rotated 90° clockwise,
    # so the image is (10 + 16) x (20 + 16) cells including the 8-cell margin.
    # Image x runs along grid y (bottom -> top), image y along grid x.
    zone = [(8 + 2) / 26, (8 + 3) / 36, (8 + 6) / 26, (8 + 12) / 36]
    await hass.services.async_call(
        "vacuum", "send_command",
        {"entity_id": VACUUM, "command": "clean_zones",
         "params": {"zones": [zone], "mode": "Vacuum Only", "passes": 2}},
        blocking=True,
    )
    task = decode("StartClean_Request", robot.requests("clean/start_clean")[-1])["task"]
    assert task["taskType"] == "TASK_TYPE_GENERAL_SWEEP"
    (item,) = task["items"]
    # Pixel cells x 3..11, y 2..5 (outermost cell centres inside), minus the border.
    # App format: corners and outline cells, clockwise from the top-left.
    corners = [{"x": -7, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": -3}, {"x": -7, "y": -3}]
    outline = ([(x, 0) for x in range(-7, 2)] + [(1, y) for y in (-1, -2, -3)]
               + [(x, -3) for x in range(0, -8, -1)] + [(-7, y) for y in (-2, -1)])
    assert item["zone"] == {
        "zoneType": "ZONE_TYPE_ZONE", "zoneId": 1,
        "selectionBounds": corners,
        "cleaningBounds": [{"x": x, "y": y} for x, y in outline],
    }
    assert item["param"]["mode"] == "CLEAN_MODE_SWEEP"
    assert item["param"]["sweepTime"] == 2

    for bad in ([[0.1, 0.1, 0.1, 0.5]], [[0.1, 0.2, 1.5, 0.3]], [["a"]], []):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "vacuum", "send_command",
                {"entity_id": VACUUM, "command": "clean_zones", "params": {"zones": bad}},
                blocking=True,
            )


async def test_clean_zones_dry_run_and_dock(hass: HomeAssistant, setup, robot) -> None:
    sent = len(robot.requests("clean/start_clean"))
    events = []
    hass.bus.async_listen("narwal_zone_dry_run", lambda e: events.append(e))
    # Whole map: the fake dock at (-8, 0) must end up outside the zone.
    await hass.services.async_call(
        "vacuum", "send_command",
        {"entity_id": VACUUM, "command": "clean_zones",
         "params": {"zones": [[0, 0, 1, 1]], "dry_run": True}},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert len(robot.requests("clean/start_clean")) == sent
    left, bottom, right, top = events[0].data["rects"][0]
    assert right < -8 - 8 or left > -8 + 8 or top < 0 - 8 or bottom > 0 + 8
