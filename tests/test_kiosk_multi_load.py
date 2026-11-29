"""Two- and three-gang panels: every wired load is a separate Home Assistant light.

The first gang keeps the original ``light.load`` entity ("Wired light"), so a single-gang panel
and existing automations are unchanged. Further gangboxes are ``load_1`` ("Wired light 2") and
``load_2`` ("Wired light 3"), like the existing ``load_power_1`` diagnostics.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.test_kiosk_discovery_withdraw import NODE, _kiosk_mqtt
from tests.test_kiosk_overrides import mqtt_mod  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parent.parent

DIMMER = {"display_name": "Hallway", "on": "1", "intensity": "500", "max_intensity_value": "1000"}
DIMMER_2 = {"display_name": "Porch", "on": "0", "intensity": "250", "max_intensity_value": "1000"}
DIMMER_3 = {"display_name": "Dining", "on": "1", "intensity": "750", "max_intensity_value": "1000"}
RELAY = {"display_name": "Fan", "on": "0"}
ALWAYS_ON = {"display_name": "Kitchen", "power": "665", "temperature": "47"}


def _variable(value: str) -> Any:
    return types.SimpleNamespace(value=value, timestamp=1, externally_settable=True)


class FakeBus:
    """A Brilliant bus with a few gangboxes; ``set`` updates the stored variables."""

    device_id = "panel"

    def __init__(
        self, gangs: dict[str, dict[str, str]], writes: list[tuple[str, dict[str, str]]]
    ) -> None:
        self.gangs, self.writes = gangs, writes

    def device(self) -> Any:
        return types.SimpleNamespace(peripherals=dict.fromkeys(self.gangs))

    def peripheral(self, name: str) -> Any:
        if name not in self.gangs:
            raise RuntimeError(f"get_peripheral: Unknown peripheral '{name}' (code 4)")
        return types.SimpleNamespace(
            variables={k: _variable(v) for k, v in self.gangs[name].items()}
        )

    def set(self, name: str, values: dict[str, str]) -> None:
        self.writes.append((name, dict(values)))
        self.gangs[name].update(values)

    def close(self) -> None:
        pass


@pytest.fixture
def bridge_module() -> Iterator[Any]:
    """Load ha-kiosk-bridge.py with a stub brilliant_bus built from the test's gangs."""
    saved = sys.modules.get("brilliant_bus")
    path = sys.path[:]
    writes: list[tuple[str, dict[str, str]]] = []

    def load(gangs: dict[str, dict[str, str]]) -> types.ModuleType:
        class StubBus(FakeBus):
            def __init__(self, name: str = "") -> None:
                # Copy the variables: ``set`` must not mutate the test's DIMMER constants.
                super().__init__({peripheral: dict(v) for peripheral, v in gangs.items()}, writes)

        stub = types.ModuleType("brilliant_bus")
        stub.Bus = StubBus  # type: ignore[attr-defined]
        sys.modules["brilliant_bus"] = stub
        loader = importlib.machinery.SourceFileLoader(
            "ha_kiosk_bridge_multi_under_test", str(ROOT / "kiosk" / "ha-kiosk-bridge.py")
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        module.writes = writes
        return module

    try:
        yield load
    finally:
        sys.path[:] = path
        if saved is None:
            sys.modules.pop("brilliant_bus", None)
        else:
            sys.modules["brilliant_bus"] = saved


# ---------------------------------------------------------------- bridge


def test_bridge_lists_every_gang_in_gang_order(bridge_module: Any) -> None:
    bridge = bridge_module(
        {
            "gangbox_peripheral_0": DIMMER,
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    assert bridge.control.loads() == [
        ("", "", "gangbox_peripheral_0"),
        ("_1", " 2", "gangbox_peripheral_1"),
        ("_2", " 3", "gangbox_peripheral_2"),
    ]


def test_bridge_single_gang_keeps_the_original_load(bridge_module: Any) -> None:
    bridge = bridge_module({"gangbox_peripheral_0": DIMMER})
    assert bridge.control.loads() == [("", "", "gangbox_peripheral_0")]
    assert bridge.control.state() == {
        "on": True,
        "brightness": 50,
        "dimmable": False,
        "power": None,
        "name": "Hallway",
    }


def test_bridge_lists_the_other_gangs_when_the_first_is_absent(bridge_module: Any) -> None:
    bridge = bridge_module(
        {
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    assert bridge.control.loads() == [
        ("_1", " 2", "gangbox_peripheral_1"),
        ("_2", " 3", "gangbox_peripheral_2"),
    ]


def test_bridge_addresses_the_right_gang(bridge_module: Any) -> None:
    bridge = bridge_module(
        {
            "gangbox_peripheral_0": DIMMER,
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    assert bridge.control.apply({"on": False}, "gangbox_peripheral_2")["on"] is False
    assert bridge.control.apply({"brightness": 30}, "gangbox_peripheral_1")["brightness"] == 30
    assert bridge.writes == [
        ("gangbox_peripheral_2", {"on": "0"}),
        ("gangbox_peripheral_1", {"intensity": "300", "on": "1"}),
    ]
    # The first gang was not touched.
    assert bridge.control.state()["brightness"] == 50


def test_bridge_handles_relay_only_and_always_on_loads(bridge_module: Any) -> None:
    bridge = bridge_module(
        {
            "gangbox_peripheral_0": ALWAYS_ON,
            "gangbox_peripheral_1": RELAY,
        }
    )
    always = bridge.control.state("gangbox_peripheral_0")
    assert (always["on"], always["brightness"], always["name"]) == (None, None, "Kitchen")
    relay = bridge.control.state("gangbox_peripheral_1")
    assert (relay["on"], relay["brightness"]) == (False, None)
    with pytest.raises(ValueError, match="always-on"):
        bridge.control.apply({"on": True}, "gangbox_peripheral_0")
    with pytest.raises(ValueError, match="not dimmable"):
        bridge.control.apply({"brightness": 40}, "gangbox_peripheral_1")


# ---------------------------------------------------------------- MQTT


class MultiControl:
    """The part of the bridge's LoadControl that the MQTT link uses."""

    def __init__(self, gangs: dict[str, dict[str, str]]) -> None:
        self.gangs = gangs
        self.applied: list[tuple[str, dict[str, Any]]] = []

    def peripherals(self) -> list[str]:
        return [*self.gangs, "homekit_peripheral", "ble_peripheral"]

    def variables(self, peripheral: str = "gangbox_peripheral_0") -> dict[str, str]:
        return dict(self.gangs[peripheral])

    def apply(
        self, req: dict[str, Any], peripheral: str = "gangbox_peripheral_0"
    ) -> dict[str, Any]:
        self.applied.append((peripheral, dict(req)))
        return {}


def _config(k: Any, key: str) -> dict[str, Any] | None:
    topic = f"homeassistant/light/{NODE}/{key}/config"
    for t, payload, retain in k.c.published:
        if t == topic and payload and retain:
            return json.loads(payload)
    return None


def _withdrawn(k: Any, key: str) -> bool:
    return (f"homeassistant/light/{NODE}/{key}/config", "", True) in k.c.published


def test_mqtt_publishes_one_light_per_gang(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {})
    k.control = MultiControl(
        {
            "gangbox_peripheral_0": DIMMER,
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    k.publish_discovery()

    first, second, third = (_config(k, key) for key in ("load", "load_1", "load_2"))
    assert first and second and third
    assert [c["name"] for c in (first, second, third)] == [
        "Wired light",
        "Wired light 2",
        "Wired light 3",
    ]
    for key, cfg in (("load", first), ("load_1", second), ("load_2", third)):
        assert cfg["state_topic"] == f"brilliant_kiosk/{NODE}/{key}/state"
        assert cfg["command_topic"] == f"brilliant_kiosk/{NODE}/{key}/set"
        assert cfg["brightness"] is True
        assert cfg["brightness_scale"] == 100
    alias = _config(k, "load_0")
    assert alias
    assert alias["name"] == "Wired light 0"
    assert alias["enabled_by_default"] is False
    assert alias["state_topic"] == first["state_topic"]
    assert alias["command_topic"] == first["command_topic"]
    assert alias["brightness"] is True


def test_mqtt_single_gang_light_keeps_the_original_payload(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {})
    k.control = MultiControl({"gangbox_peripheral_0": DIMMER})
    k.publish_discovery()
    assert _config(k, "load") == {
        "unique_id": f"{NODE}_load",
        "object_id": f"{NODE}_load",
        "availability_topic": f"brilliant_kiosk/{NODE}/availability",
        "device": {
            "identifiers": [NODE],
            "name": "Kitchen Brilliant panel",
            "manufacturer": "Brilliant",
            "model": "Brilliant Control (HA kiosk)",
        },
        "name": "Wired light",
        "schema": "json",
        "state_topic": f"brilliant_kiosk/{NODE}/load/state",
        "command_topic": f"brilliant_kiosk/{NODE}/load/set",
        "brightness": True,
        "brightness_scale": 100,
    }
    assert _config(k, "load_0") and _config(k, "load_0")["enabled_by_default"] is False


def test_mqtt_relay_only_load_has_no_brightness(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {})
    k.control = MultiControl({"gangbox_peripheral_0": RELAY})
    k.publish_discovery()
    cfg = _config(k, "load")
    assert cfg
    assert "brightness" not in cfg and "brightness_scale" not in cfg
    alias = _config(k, "load_0")
    assert alias and "brightness" not in alias and "brightness_scale" not in alias


def test_mqtt_always_on_gang_is_withdrawn_but_other_gangs_are_published(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {})
    k.control = MultiControl(
        {
            "gangbox_peripheral_0": ALWAYS_ON,
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    k.publish_discovery()
    assert _withdrawn(k, "load")
    assert _withdrawn(k, "load_0")
    assert _config(k, "load") is None
    assert _config(k, "load_1") and _config(k, "load_2")
    assert not k.has_load()


def test_mqtt_absent_first_gang_withdraws_load_and_publishes_the_others(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {})
    k.control = MultiControl(
        {
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    k.publish_discovery()
    assert _withdrawn(k, "load")
    assert _withdrawn(k, "load_0")
    assert _config(k, "load") is None
    assert _config(k, "load_1") and _config(k, "load_2")
    assert not k.has_load()


def test_mqtt_polls_each_gang_state(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {})
    k.control = MultiControl(
        {
            "gangbox_peripheral_0": DIMMER,
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    k.publish_discovery()
    k.brilliant_on, k.motion_until = False, 0.0
    k.next_diag = time.time() + 3600
    k._poll()
    states = {
        topic.rsplit("/", 2)[-2]: json.loads(payload)
        for topic, payload, _ in k.c.published
        if topic.startswith(f"brilliant_kiosk/{NODE}/load") and topic.endswith("/state")
    }
    assert states == {
        "load": {"state": "ON", "brightness": 50},
        "load_1": {"state": "OFF", "brightness": 25},
        "load_2": {"state": "ON", "brightness": 75},
    }


def test_mqtt_routes_each_command_to_its_gang(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {})
    control = MultiControl(
        {
            "gangbox_peripheral_0": DIMMER,
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    k.control = control
    k.publish_discovery()

    def send(key: str, payload: dict[str, Any]) -> None:
        msg = types.SimpleNamespace(
            topic=f"brilliant_kiosk/{NODE}/{key}/set", payload=json.dumps(payload).encode()
        )
        k._on_message(None, None, msg)

    send("load", {"state": "OFF"})
    send("load_1", {"brightness": 20})
    send("load_2", {"state": "ON"})
    assert control.applied == [
        ("gangbox_peripheral_0", {"on": False}),
        ("gangbox_peripheral_1", {"brightness": 20}),
        ("gangbox_peripheral_2", {"on": True}),
    ]


def test_mqtt_kiosk_mode_withdraws_every_load(
    mqtt_mod: types.ModuleType,  # noqa: F811
    tmp_path: Path,
) -> None:
    k = _kiosk_mqtt(mqtt_mod, tmp_path, {"KIOSK_MQTT": "kiosk", "MQTT_DEVICE_ID": "other"})
    k.control = MultiControl(
        {
            "gangbox_peripheral_0": DIMMER,
            "gangbox_peripheral_1": DIMMER_2,
            "gangbox_peripheral_2": DIMMER_3,
        }
    )
    k.publish_discovery()
    for key in ("load", "load_0", "load_1", "load_2"):
        assert _withdrawn(k, key)
        assert _config(k, key) is None
