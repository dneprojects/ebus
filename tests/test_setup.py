"""Setup, link supervision and registry tests (run under
pytest-homeassistant-custom-component; skipped where Home Assistant is not
installed)."""
import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from aioebus.active import ReadError
from aioebus.engine import EbusEngine
from aioebus.frame import SYN
from aioebus.passive import MessageRegistry
from aioebus.runner import EngineRunner
from aioebus.scan import ScanResult
from aioebus.transport import RECEIVED, encode_symbol
from aioebus.values import values_of
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.sensor.recorder import DEFAULT_STATISTICS
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ebus import climate
from custom_components.ebus.binary_sensor import EbusAdapterSignal
from custom_components.ebus.const import DOMAIN
from custom_components.ebus.coordinator import EbusCoordinator
from custom_components.ebus.device import ADAPTER_IDENTIFIER
from custom_components.ebus.sensor import EbusAdapterSensor, EbusSensor

_DATA = {"host": "1.2.3.4", "port": 9999}


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


def _entry(minor_version: int = 2) -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, data=_DATA, version=1, minor_version=minor_version)


async def test_unreachable_adapter_retries_setup(hass: HomeAssistant):
    entry = _entry()
    entry.add_to_hass(hass)
    with patch("aioebus.link.asyncio.open_connection",
               AsyncMock(side_effect=OSError("unreachable"))):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


def _closed_link(syn: bool = False):
    reader = asyncio.StreamReader()
    if syn:  # the bus was alive before the drop
        reader.feed_data(encode_symbol(RECEIVED, SYN))
    reader.feed_eof()  # the adapter closed the connection
    writer = MagicMock()
    writer.drain = AsyncMock()
    return reader, writer


class _CountingEofReader:
    """A reader at EOF that counts reads; a busy loop trips the guard instead of
    hanging the test (the old loop never yielded, so no timeout could fire)."""

    def __init__(self):
        self.calls = 0

    async def read(self, _n: int) -> bytes:
        self.calls += 1
        if self.calls > 50:
            raise AssertionError("busy loop on EOF")
        return b""


async def test_link_closed_during_scan_retries_setup(hass: HomeAssistant):
    # an EOF must end the scan (not spin on read() returning b"") and retry setup
    entry = _entry()
    entry.add_to_hass(hass)
    reader = _CountingEofReader()
    _r, writer = _closed_link()
    with patch("aioebus.link.asyncio.open_connection",
               AsyncMock(return_value=(reader, writer))):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert reader.calls == 1


async def test_link_closed_during_discovery_retries_setup(hass: HomeAssistant):
    # the bus was alive, then the adapter closed the link mid-discovery
    entry = _entry()
    entry.add_to_hass(hass)
    with patch("aioebus.link.asyncio.open_connection",
               AsyncMock(return_value=_closed_link(syn=True))):
        async with asyncio.timeout(5):  # at once, not after every probe's timeout
            await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


def _open_link(*symbols: bytes):
    """A link that delivers ``symbols`` and then stays open and quiet."""
    reader = asyncio.StreamReader()
    for symbol in symbols:
        reader.feed_data(symbol)
    writer = MagicMock()
    writer.drain = AsyncMock()
    return reader, writer


async def test_silent_bus_retries_setup_instead_of_scanning(hass: HomeAssistant):
    # heating off: the adapter is reachable but no eBUS symbol arrives
    entry = _entry()
    entry.add_to_hass(hass)
    reader, writer = _open_link()
    scan = AsyncMock()
    with patch("aioebus.link.asyncio.open_connection",
               AsyncMock(return_value=(reader, writer))), \
         patch("aioebus.discovery.TRAFFIC_WAIT", 0.05), \
         patch.object(EbusEngine, "scan", scan):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    scan.assert_not_called()
    writer.close.assert_called()


async def test_no_answer_from_known_devices_retries_setup(hass: HomeAssistant, hass_storage):
    # the bus is alive but its devices are still booting: keep them, try again
    entry = _entry()
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id,
                                           identifiers={(DOMAIN, "08")})
    with patch("aioebus.link.asyncio.open_connection",
               AsyncMock(return_value=_open_link(encode_symbol(RECEIVED, SYN)))), \
         patch.object(EbusEngine, "scan", AsyncMock(side_effect=ReadError("no answer"))):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert f"ebus_addrs_{entry.entry_id}" not in hass_storage  # nothing forgotten
    assert dr.async_get(hass).async_get_device_by_identifier((DOMAIN, "08"), entry.entry_id)


async def test_values_become_unavailable_after_a_long_outage(hass: HomeAssistant):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.devices = {0x08: ScanResult(0xB5, "Vaillant", "HMU00", "0902", "5103", 902, 5103)}
    await coord.async_load_definitions()
    field = next(f for m in coord.read_messages for f in values_of(m)
                 if m.name == "EnergyGeneratedHc")
    flow = EbusSensor(coord, field)
    coord.engine = EbusEngine(AsyncMock(), AsyncMock(), MessageRegistry([]))
    coord.engine.cache[flow._key] = 35.0
    coord.engine.stats.connected = False
    coord._link_down_since = time.monotonic() - 300
    coord.data = await coord._async_update_data()
    assert flow.available and not coord.bus_stale
    coord._link_down_since = time.monotonic() - 601
    coord.data = await coord._async_update_data()  # the update itself still succeeds
    assert coord.bus_stale and not flow.available
    # the link's own entities keep reporting (and refreshing) during the outage
    assert EbusAdapterSignal(coord).available
    assert EbusAdapterSensor(coord, "host", "adapter_host", lambda c: "x",
                             None, None, None, None).available
    coord.engine.stats.connected = True  # back: values are current again
    coord.data = await coord._async_update_data()
    assert coord._link_down_since is None and flow.available


async def test_values_are_current_again_as_soon_as_the_link_is_back(hass: HomeAssistant):
    # an update interval beyond the outage limit: the next update is far off
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.engine = EbusEngine(AsyncMock(), AsyncMock(), MessageRegistry([]))
    coord._link_down_since = time.monotonic() - 601
    assert coord.bus_stale
    coord.engine.stats.connected = True  # reconnected; no update since
    assert not coord.bus_stale and coord._link_down_since is None


async def test_values_of_a_device_silent_too_long_become_unavailable(hass: HomeAssistant):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.devices = {0x08: ScanResult(0xB5, "Vaillant", "HMU00", "0902", "5103", 902, 5103)}
    await coord.async_load_definitions()
    field = next(f for m in coord.read_messages for f in values_of(m)
                 if m.name == "EnergyGeneratedHc")
    sensor = EbusSensor(coord, field)
    coord.engine = EbusEngine(AsyncMock(), AsyncMock(), MessageRegistry([]))
    coord.engine.stats.connected = True
    coord.engine.cache[sensor._key] = 35.0
    coord.data = await coord._async_update_data()
    now = time.monotonic()
    coord._started = now - 100  # just started, nothing heard yet: the restored value counts
    assert sensor.available
    coord._started = now - 1000  # not heard since the start, long ago
    assert not sensor.available
    coord.engine.heard[0x08] = now - 10  # it answered again
    assert sensor.available
    coord.engine.heard[0x08] = now - 1000  # silent again while the link is fine
    assert not sensor.available and not coord.bus_stale
    assert not coord.device_silent("adapter") and not coord.device_silent("26")


async def test_a_lost_link_marks_the_outage_once(hass: HomeAssistant):
    # the runner reconnects; the coordinator keeps when the outage began
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    opener = AsyncMock(side_effect=lambda *a, **k: _closed_link())
    with patch("aioebus.link.asyncio.open_connection", opener):
        coord.engine = EbusEngine()
        runner = EngineRunner(coord.engine, coord._open_link, backoff=0,
                              on_lost=coord._on_link_lost)
        await runner.start()
        async with asyncio.timeout(2):
            while opener.call_count < 3:  # dropped twice, reconnected each time
                await asyncio.sleep(0.01)
        first = coord._link_down_since
        async with asyncio.timeout(2):
            while opener.call_count < 5:
                await asyncio.sleep(0.01)
        runner.close()
    assert first is not None and coord._link_down_since == first  # the outage start
    assert coord._link_lost_logged


async def test_registry_listener_ignores_other_integrations(hass: HomeAssistant):
    entry = _entry()
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    reg = er.async_get(hass)
    ours = reg.async_get_or_create("sensor", DOMAIN, "ebus_08_X_X", config_entry=entry)
    theirs = reg.async_get_or_create("sensor", "other", "x", config_entry=other)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    with patch.object(coord._rescope, "async_schedule_call") as schedule:
        for entity_id, action, changes in (
            (theirs.entity_id, "create", None),
            (theirs.entity_id, "update", {"disabled_by": None}),
            (ours.entity_id, "update", {"name": None}),  # not an enable/disable
        ):
            data = {"action": action, "entity_id": entity_id}
            if changes is not None:
                data["changes"] = changes
            coord._on_registry_update(Event(er.EVENT_ENTITY_REGISTRY_UPDATED, data))
        schedule.assert_not_called()
        coord._on_registry_update(Event(er.EVENT_ENTITY_REGISTRY_UPDATED,
                                        {"action": "create", "entity_id": ours.entity_id}))
        coord._on_registry_update(Event(er.EVENT_ENTITY_REGISTRY_UPDATED, {
            "action": "update", "entity_id": ours.entity_id,
            "changes": {"disabled_by": None}}))
        assert schedule.call_count == 2


async def test_past_period_energy_is_a_total(hass: HomeAssistant):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.devices = {0x15: ScanResult(0xB5, "Vaillant", "CTLV3", "0808", "8004", 808, 8004)}
    coord.data = {}
    await coord.async_load_definitions()
    sensors = {f.msg.name: EbusSensor(coord, f)
               for m in coord.read_messages for f in values_of(m)}
    last = sensors["PrEnergySumHcLastMonth"]
    # a total without reset: a lower next month is no new consumption cycle
    assert last.state_class is SensorStateClass.TOTAL and last.last_reset is None
    assert last.device_class is SensorDeviceClass.ENERGY
    # statistics recorded while it was total_increasing stay valid (same kind)
    old = DEFAULT_STATISTICS[SensorStateClass.TOTAL_INCREASING]
    new = DEFAULT_STATISTICS[SensorStateClass.TOTAL]
    assert (new.mean_type, new.types) == (old.mean_type, old.types)
    hmu = {0x08: ScanResult(0xB5, "Vaillant", "HMU00", "0902", "5103", 902, 5103)}
    coord.devices = hmu
    await coord.async_load_definitions()
    gen = next(f for m in coord.read_messages for f in values_of(m)
               if m.name == "EnergyGeneratedHc")
    assert EbusSensor(coord, gen).state_class is SensorStateClass.TOTAL_INCREASING


async def test_warm_start_drops_values_of_unknown_registers(hass: HomeAssistant):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.devices = {0x08: ScanResult(0xB5, "Vaillant", "HMU00", "0902", "5103", 902, 5103)}
    await coord.async_load_definitions()
    coord.engine = EbusEngine(AsyncMock(), AsyncMock(),
                              MessageRegistry(coord.catalog.all_messages()))
    stored = {"values": [[["08", "FlowTemp", "FlowTemp"], 40.5],
                         [["08", "SupplyTempWeighted", "SupplyTempWeighted"], 31.0],
                         [["18", "FlowTemp", "FlowTemp"], 38.0]]}
    with patch.object(coord._cache._store, "async_load", AsyncMock(return_value=stored)):
        await coord._cache.async_restore(coord.engine)
    # the retired register of the scanned device goes; the device at 18 merely
    # missed this scan and keeps its values for the next start
    assert coord.engine.cache == {("08", "FlowTemp", "FlowTemp"): 40.5,
                                  ("18", "FlowTemp", "FlowTemp"): 38.0}


async def test_climate_zone_added_once_its_data_arrives(hass: HomeAssistant):
    # a fresh install has no cached values: the zone must still appear later
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.update_interval = None  # no refresh timer in this test
    coord.devices = {0x15: ScanResult(0xB5, "Vaillant", "CTLV3", "0808", "8004", 808, 8004)}
    coord.data = {}
    await coord.async_load_definitions()
    entry.runtime_data = coord
    added: list = []
    await climate.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    assert added == []
    coord.async_set_updated_data({("15", "Z1RoomTemp", "Z1RoomTemp"): 21.5})
    assert [e.unique_id for e in added] == [f"{entry.entry_id}_15_z1_climate"]
    coord.async_set_updated_data({("15", "Z1RoomTemp", "Z1RoomTemp"): 21.0})
    assert len(added) == 1  # added once, not on every update


async def test_a_passive_value_gets_its_sensor_once_the_bus_carries_it(hass: HomeAssistant):
    # VR71 relays: the controller sends FF for an unused one, which never gets a
    # sensor; a switched one appears with its first value; a polled read at once
    from custom_components.ebus import sensor
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.update_interval = None  # no refresh timer in this test
    coord.devices = {0x26: ScanResult(0xB5, "Vaillant", "VR_71", "0203", "5904", 203, 5904)}
    coord.data = {}
    await coord.async_load_definitions()
    entry.runtime_data = coord
    added: list = []
    await sensor.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    labels = {e._field.label for e in added if isinstance(e, EbusSensor)}
    assert "SensorData1 s1" in labels
    assert not any(label.startswith(("SetActorState", "Mc1Operation")) for label in labels)
    coord.async_set_updated_data({("26", "SetActorState", "SetActorState r6"): "on",
                                  ("26", "SetActorState", "SetActorState r1"): None})
    new = [e._field.label for e in added if isinstance(e, EbusSensor)
           and e._field.label.startswith("SetActorState")]
    assert new == ["SetActorState r6"]
    coord.async_set_updated_data({("26", "SetActorState", "SetActorState r6"): "off"})
    assert sum(1 for e in added if isinstance(e, EbusSensor)
               and e._field.label == "SetActorState r6") == 1  # added once


async def test_a_registered_passive_sensor_is_added_at_setup(hass: HomeAssistant):
    from custom_components.ebus import sensor
    from custom_components.ebus.ids import entity_uid
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.update_interval = None
    coord.devices = {0x26: ScanResult(0xB5, "Vaillant", "VR_71", "0203", "5904", 203, 5904)}
    coord.data = {}
    await coord.async_load_definitions()
    entry.runtime_data = coord
    msg = next(m for m in coord.read_messages if m.name == "SetActorState")
    uid = entity_uid(coord.uid_prefix, msg, "SetActorState r1")
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, uid, config_entry=entry)
    added: list = []
    await sensor.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    assert "SetActorState r1" in {e._field.label for e in added if isinstance(e, EbusSensor)}


async def test_stale_device_can_be_removed_while_the_entry_is_not_loaded(hass: HomeAssistant):
    from custom_components.ebus import async_remove_config_entry_device
    entry = _entry()
    entry.add_to_hass(hass)  # never set up: no runtime data
    devices = dr.async_get(hass)
    stale = devices.async_get_or_create(config_entry_id=entry.entry_id,
                                        identifiers={(DOMAIN, "fe")})
    adapter = devices.async_get_or_create(config_entry_id=entry.entry_id,
                                          identifiers={ADAPTER_IDENTIFIER})
    assert await async_remove_config_entry_device(hass, entry, stale)
    assert not await async_remove_config_entry_device(hass, entry, adapter)


def test_cache_save_fires_between_the_fastest_updates():
    # each update re-arms the delayed save: a delay above the shortest interval
    # (10 s, options flow) would postpone it forever
    from custom_components.ebus import cache
    assert cache.SAVE_DELAY < 10


async def test_catalog_downloads_through_home_assistant(hass: HomeAssistant, aioclient_mock):
    # definitions the CDN serves come through HA's own HTTP session and are cached
    # under .storage (kept across updates and restarts, never in the integration)
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    assert str(coord.catalog.cache_dir) == hass.config.path(".storage", "ebus_defs")
    aioclient_mock.get("https://ebus.github.io/en/vaillant/52.vr_70.csv", text="r,,,X")
    aioclient_mock.get("https://ebus.github.io/en/vaillant/missing.csv", status=404)
    aioclient_mock.get("https://ebus.github.io/en/vaillant/down.csv", exc=TimeoutError())
    assert await coord._fetch_text("https://ebus.github.io/en/vaillant/52.vr_70.csv") == "r,,,X"
    assert await coord._fetch_text("https://ebus.github.io/en/vaillant/missing.csv") == ""
    assert await coord._fetch_text("https://ebus.github.io/en/vaillant/down.csv") is None


async def test_unreviewed_definitions_leave_on_demand_reads_off(hass: HomeAssistant):
    # a CDN/user definition brings every register: plain 'r' reads (read on demand)
    # start disabled, polled ('r1'..) and passive ('u') ones enabled
    from aioebus.catalog import Definition
    from aioebus.messages import parse_csv
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    msgs = parse_csv("type,circuit,level,name,comment,qq,zz,pbsb,id\n"
                     "r,,,OnDemand,,,52,b509,0d0100,value,,UCH,,,\n"
                     "r2,,,Polled,,,52,b509,0d0200,value,,UCH,,,\n"
                     "u,,,Passive,,,52,b509,0d0300,value,,UCH,,,\n")
    coord.catalog._defs[0x52] = Definition("cdn", "vaillant/52.vr_70.csv")
    enabled = {m.name: EbusSensor(coord, values_of(m)[0]).entity_registry_enabled_default
               for m in msgs}
    assert enabled == {"OnDemand": False, "Polled": True, "Passive": True}
    coord.catalog._defs[0x52] = Definition("bundled", "vr_71.json")
    assert EbusSensor(coord, values_of(msgs[0])[0]).entity_registry_enabled_default


async def test_removing_the_last_entry_drops_the_definition_cache(hass: HomeAssistant, tmp_path):
    from custom_components.ebus import async_remove_entry
    hass.config.config_dir = str(tmp_path)
    cache = Path(hass.config.path(".storage", "ebus_defs"))
    (cache / "en" / "vaillant").mkdir(parents=True)
    (cache / "en" / "vaillant" / "52.vr_70.csv").write_text("x", encoding="utf-8")
    first, second = _entry(), _entry()
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    await async_remove_entry(hass, first)
    assert cache.exists()  # still used by the other entry
    await hass.config_entries.async_remove(first.entry_id)
    await async_remove_entry(hass, second)
    assert not cache.exists()


async def test_a_known_device_found_later_reloads_the_entry(hass: HomeAssistant):
    from aioebus.discovery import Device
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.engine = MagicMock()
    vr71 = ScanResult(0xB5, "Vaillant", "VR_71", "0203", "5904", 203, 5904)

    async def answers(engine, addresses, delays):
        assert list(addresses) == [0x26]
        yield Device(0x26, vr71)

    with patch("custom_components.ebus.coordinator.find_later", answers), \
            patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await coord._late_find([0x26])
    reload.assert_called_once_with(entry.entry_id)


async def test_the_controller_is_polled_with_a_gap(hass: HomeAssistant):
    from custom_components.ebus.entities import CONTROLLER_POLL_GAP_S
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.devices = {0x15: ScanResult(0xB5, "Vaillant", "CTLV3", "0808", "8004", 808, 8004),
                     0x08: ScanResult(0xB5, "Vaillant", "HMU00", "0902", "5103", 902, 5103)}
    coord.data = {}
    await coord.async_load_definitions()
    sch = coord._build_scheduler()

    def drain(now):
        handed = []
        while (item := sch.next_due(now)) is not None:
            handed.append(item.msg.zz)
            sch.mark(item.msg.zz, item.msg.name, now)
        return handed

    first = drain(0.0)
    assert first.count("15") == 1 and first.count("08") > 1  # the heat pump is not held back
    assert drain(CONTROLLER_POLL_GAP_S - 1) == []  # the controller rests
    assert drain(CONTROLLER_POLL_GAP_S).count("15") == 1
    curve = sch._items[("15", "Hc1HeatCurve")]
    assert sch.interval(curve) >= 3600


async def test_the_adapter_shows_the_bus_load_and_poll_rates(hass: HomeAssistant):
    from custom_components.ebus.sensor import _ADAPTER_SENSORS
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.devices = {0x15: ScanResult(0xB5, "Vaillant", "CTLV3", "0808", "8004", 808, 8004)}
    coord.data = {}
    await coord.async_load_definitions()
    coord.engine = EbusEngine(AsyncMock(), AsyncMock(), MessageRegistry([]))
    now = time.monotonic()
    meter = coord.engine.meter
    meter.symbol(SYN, now - 30)
    for _ in range(1800):  # 1800 data symbols in 30 s: a quarter of 240 a second
        meter.symbol(0x10, now - 15)
    meter.poll(0x15, now - 20)
    meter.poll(0x08, now - 10)
    meter.foreign_unanswered(0x15, now - 5)
    meter.foreign_unanswered(0x0B, now - 4)  # a probe of an empty address
    values = {slug: get(coord) for slug, _key, get, *_ in _ADAPTER_SENSORS}
    assert values["busauslastung"] == 25.0
    assert values["abfragen_pro_minute"] == 4.0  # 2 polls in the 30 s seen so far
    assert values["regler_abfragen_pro_minute"] == 2.0
    assert values["fremdabfragen_ohne_antwort_pro_minute"] == 2.0


async def test_a_device_seen_sending_gets_its_sent_rate_sensor(hass: HomeAssistant):
    # the gateway (master f1, device f6) sends on its own; a master without a
    # scanned device (an unknown sender) gets none
    from custom_components.ebus import sensor
    from custom_components.ebus.sensor import EbusSentSensor
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.update_interval = None
    coord.devices = {0xF6: ScanResult(0xB5, "Vaillant", "NETX3", "0128", "1803", 128, 1803)}
    coord.data = {}
    coord.engine = EbusEngine()
    await coord.async_load_definitions()
    entry.runtime_data = coord
    added: list = []
    await sensor.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    assert not [e for e in added if isinstance(e, EbusSentSensor)]
    now = time.monotonic()
    coord.engine.meter.symbol(SYN, now - 30)
    for t in range(6):
        coord.engine.meter.sent(0xF1, now - 30 + t)
    coord.engine.meter.sent(0x71, now)  # no device scanned behind it
    coord.engine.meter.sent(0xF6, now)  # a garbled sender: the device's slave address
    coord.async_set_updated_data({})
    coord.async_set_updated_data({})  # added once
    sent = [e for e in added if isinstance(e, EbusSentSensor)]
    assert len(sent) == 1
    assert sent[0].unique_id.endswith("_f6_gesendete_telegramme_pro_minute")
    assert sent[0].native_value == 12.0  # 6 in the 30 s seen, scaled to a minute


async def test_a_sent_rate_sensor_from_before_is_there_at_once(hass: HomeAssistant):
    # registered in an earlier run: added at the start, not only once the
    # device sends again (else unavailable until then); never twice
    from custom_components.ebus import sensor
    from custom_components.ebus.ids import sent_uid
    from custom_components.ebus.sensor import EbusSentSensor
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.update_interval = None
    coord.devices = {0xF6: ScanResult(0xB5, "Vaillant", "NETX3", "0128", "1803", 128, 1803),
                     0x26: ScanResult(0xB5, "Vaillant", "VR_71", "0203", "5904", 203, 5904)}
    coord.data = {}
    coord.engine = EbusEngine()
    await coord.async_load_definitions()
    entry.runtime_data = coord
    reg = er.async_get(hass)
    for zz in ("f6", "99"):  # 99: a device no longer on the bus
        reg.async_get_or_create("sensor", DOMAIN, sent_uid(coord.uid_prefix, zz),
                                config_entry=entry)
    added: list = []
    await sensor.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    sent = [e for e in added if isinstance(e, EbusSentSensor)]
    assert [e.unique_id for e in sent] == [sent_uid(coord.uid_prefix, "f6")]
    assert sent[0].native_value is None  # nothing seen on the bus yet
    now = time.monotonic()
    coord.engine.meter.symbol(SYN, now - 30)
    coord.engine.meter.sent(0xF1, now)
    coord.async_set_updated_data({})
    assert len([e for e in added if isinstance(e, EbusSentSensor)]) == 1
    assert sent[0].native_value == 2.0


async def test_the_known_devices_are_present_from_the_start(hass: HomeAssistant):
    # a device silent since the start is still a device: a command lost to it
    # is a fault, not a controller probing an empty address
    from aioebus.acks import NO_ACK, AckFault

    from custom_components.ebus.ack_watch import AckWatch
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.devices = {0xF6: ScanResult(0xB5, "Vaillant", "NETX3", "0128", "1803", 128, 1803),
                     0x26: ScanResult(0xB5, "Vaillant", "VR_71", "0203", "5904", 203, 5904)}
    coord.engine = EbusEngine()
    coord.acks = AckWatch(hass, entry.entry_id, lambda: coord.devices, dict)
    with patch.object(EbusCoordinator, "_ask_web", AsyncMock(return_value=False)),          patch.object(EbusCoordinator, "_translate", AsyncMock()),          patch.object(EbusCoordinator, "_late_identify", AsyncMock()):
        await coord._finish_setup(translate_inline=True)
    assert coord.engine.present == {0xF6, 0xF1, 0x26}
    for zz in (0x26, 0x0B):  # the VR 71, an empty address
        coord.engine._record_fault(AckFault(0.0, 0x10, zz, "b510", b"", NO_ACK))
    assert [f.zz for f in coord.engine.ack_faults] == [0x26]
    assert coord.engine.stats.probes == 1


async def test_a_gateway_is_left_alone(hass: HomeAssistant):
    # VR 940f (NETX3): no register of it is polled or written, its old register
    # entities go, its identification sensors stay
    from custom_components.ebus.entities import is_gateway
    entry = _entry()
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    coord.update_interval = None
    netx = ScanResult(0xB5, "Vaillant", "NETX3", "0128", "1803", 128, 1803)
    vr71 = ScanResult(0xB5, "Vaillant", "VR_71", "0203", "5904", 203, 5904)
    assert is_gateway(netx) and not is_gateway(vr71) and not is_gateway(None)
    coord.devices = {0xF6: netx, 0x26: vr71}
    reg = er.async_get(hass)
    old = reg.async_get_or_create("sensor", DOMAIN, coord.uid("f6", "Currenterror", "Currenterror"),
                                  config_entry=entry)
    ident = reg.async_get_or_create("sensor", DOMAIN, coord.uid("f6", "artikelnummer"),
                                    config_entry=entry)
    await coord.async_load_definitions()
    assert coord.gateways == {0xF6}
    assert coord.read_messages and all(m.zz.lower() != "f6" for m in coord.read_messages)
    assert any(m.zz.lower() == "26" for m in coord.read_messages)
    assert all(m.zz.lower() != "f6" for m in coord.write_messages)
    assert reg.async_get(old.entity_id) is None
    assert reg.async_get(ident.entity_id) is not None


async def test_our_bus_address_and_yielding_to_a_gateway(hass: HomeAssistant):
    from custom_components.ebus.const import CONF_SOURCE_ADDRESS
    entry = MockConfigEntry(domain=DOMAIN, data=_DATA, version=1, minor_version=2,
                            options={CONF_SOURCE_ADDRESS: "ff"})
    entry.add_to_hass(hass)
    coord = EbusCoordinator(hass, entry, "1.2.3.4", 9999)
    assert coord.source_address == 0xFF
    coord.options = {CONF_SOURCE_ADDRESS: "26"}  # no master address: the default
    assert coord.source_address == 0x31
    coord.options = {}
    assert coord.source_address == 0x31
    coord.devices = {0xF6: ScanResult(0xB5, "Vaillant", "NETX3", "0128", "1803", 128, 1803),
                     0x26: ScanResult(0xB5, "Vaillant", "VR_71", "0203", "5904", 203, 5904)}
    coord.engine = EbusEngine()
    with patch.object(EbusCoordinator, "_ask_web", AsyncMock(return_value=False)), \
         patch.object(EbusCoordinator, "_translate", AsyncMock()), \
         patch.object(EbusCoordinator, "_late_identify", AsyncMock()):
        await coord._finish_setup(translate_inline=True)
    assert coord.engine.yield_to == {0xF1}  # the gateway's master address
