"""Sensor platform: one entity per decodable read field of every scanned device,
and per heating zone what applies in it now."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Final, cast

from aioebus.catalog import ClimateZone
from aioebus.codecs import has_numeric_value
from aioebus.frame import is_master
from aioebus.messages import MessageDef
from aioebus.values import Value, closes_period, values_of
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfInformation, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import EbusConfigEntry
from .ack_watch import slave_of
from .adapter import wifi
from .const import DOMAIN
from .coordinator import EbusCoordinator
from .device import adapter_device_info
from .entities import (
    NO_VALUE_STATES,
    cop_of,
    cop_sources,
    disabled_field_labels,
    icon_for,
    options_of,
    shown,
)
from .entity import EbusBusEntity
from .ids import cop_uid, entity_uid, sent_uid, zone_state_uid
from .zone_state import STATES, in_use, zone_state

_UNIT_CLASS: Final[dict[str, tuple[SensorDeviceClass | None, SensorStateClass | None]]] = {
    "°C": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "bar": (SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT),
    "%": (None, SensorStateClass.MEASUREMENT),
    "kW": (SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT),
    "W": (SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT),
    "kWh": (SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING),
}


# the adapter's own diagnostic sensors (unique_id slug -- kept from the former
# German names --, translation key, value, unit, device class, state class, icon),
# attached to the adapter device alongside the connection sensor
_AdapterSpec = tuple[str, str, Callable[[EbusCoordinator], StateType], str | None,
                     SensorDeviceClass | None, SensorStateClass | None, str | None]


def _hours(value: object) -> StateType:
    return round(value / 3600, 1) if isinstance(value, int | float) else None


def _megabytes(value: object) -> StateType:
    return round(value / 1_000_000, 2) if isinstance(value, int | float) else None


# always available: derived from the engine / connection
_PER_MINUTE: Final = "1/min"
_ADAPTER_SENSORS: Final[list[_AdapterSpec]] = [
    ("host", "adapter_host", lambda c: f"{c.host}:{c.port}",
     None, None, None, "mdi:ip-network"),
    ("telegramme", "adapter_telegrams",
     lambda c: c.engine.stats.telegrams if c.engine else None,
     None, None, SensorStateClass.TOTAL_INCREASING, "mdi:bus"),
    ("abfragen_beantwortet", "adapter_polls_answered",
     lambda c: c.engine.stats.polls_ok if c.engine else None,
     None, None, SensorStateClass.TOTAL_INCREASING, "mdi:check-network"),
    ("abfragen_ohne_antwort", "adapter_polls_unanswered",
     lambda c: c.engine.stats.polls_failed if c.engine else None,
     None, None, SensorStateClass.TOTAL_INCREASING, "mdi:network-off"),
    ("werte_zwischengespeichert", "adapter_cached_values",
     lambda c: len(c.engine.cache) if c.engine else None,
     None, None, SensorStateClass.MEASUREMENT, "mdi:database"),
    # the last minute on the bus: how full it is, how much we ask, and how often
    # another master (e.g. the controller's gateway) is left without an answer
    ("busauslastung", "adapter_bus_load",
     lambda c: c.engine.meter.utilization(time.monotonic()) if c.engine else None,
     PERCENTAGE, None, SensorStateClass.MEASUREMENT, "mdi:gauge"),
    ("abfragen_pro_minute", "adapter_polls_rate",
     lambda c: c.engine.meter.polls_per_minute(time.monotonic()) if c.engine else None,
     _PER_MINUTE, None, SensorStateClass.MEASUREMENT, "mdi:swap-vertical"),
    ("regler_abfragen_pro_minute", "adapter_controller_polls_rate",
     lambda c: c.controller_polls_per_minute(),
     _PER_MINUTE, None, SensorStateClass.MEASUREMENT, "mdi:thermostat"),
    ("fremdabfragen_ohne_antwort_pro_minute", "adapter_foreign_unanswered_rate",
     lambda c: c.foreign_unanswered_per_minute(),
     _PER_MINUTE, None, SensorStateClass.MEASUREMENT, "mdi:network-strength-off-outline"),
    # a command (a device's or ours) its receiver did not acknowledge cleanly (refused,
    # not acknowledged, taken only on the resend, or its answer refused)
    ("quittungsfehler_pro_minute", "adapter_ack_faults_rate",
     lambda c: c.ack_faults_per_minute(),
     _PER_MINUTE, None, SensorStateClass.MEASUREMENT, "mdi:message-alert-outline"),
]

# only when the adapter exposes its web API (eBUS Adapter Shield / ebusd-ESP).
# uptime and free memory are converted to h / MB up front (no state class, so
# the unit is just a display unit and HA raises no "unit changed" statistics flag)
_ADAPTER_WEB_SENSORS: Final[list[_AdapterSpec]] = [
    ("wlan_signal", "adapter_wifi_signal",
     lambda c: cast(StateType, wifi(c.adapter_status).get("rssi")), "dBm",
     SensorDeviceClass.SIGNAL_STRENGTH, SensorStateClass.MEASUREMENT, None),
    ("laufzeit", "adapter_uptime", lambda c: _hours(c.adapter_status.get("uptime")),
     UnitOfTime.HOURS, SensorDeviceClass.DURATION, None, "mdi:timer-outline"),
    ("freier_speicher", "adapter_free_memory",
     lambda c: _megabytes(c.adapter_status.get("heap")),
     UnitOfInformation.MEGABYTES, SensorDeviceClass.DATA_SIZE, None, "mdi:memory"),
]


PARALLEL_UPDATES = 0  # the coordinator updates; the engine queues writes


async def async_setup_entry(
    hass: HomeAssistant, entry: EbusConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    registry = er.async_get(hass)
    entities: list[SensorEntity] = []
    # a passive value (what another master sends) appears once the bus carries
    # it: a channel the sender marks unused (e.g. a VR71 relay sent as FF) never
    # does; one registered before stays
    unseen: list[Value] = []
    for msg in coordinator.read_messages:
        for field in values_of(msg):
            uid = entity_uid(coordinator.uid_prefix, field.msg, field.label)
            if msg.is_passive and registry.async_get_entity_id("sensor", DOMAIN, uid) is None:
                unseen.append(field)
            else:
                entities.append(EbusSensor(coordinator, field))
    entities += [EbusAdapterSensor(coordinator, *spec) for spec in _ADAPTER_SENSORS]
    async_add_entities(entities)

    @callback
    def _add_seen() -> None:
        seen = [f for f in unseen if coordinator.data.get(f.cache_key) is not None]
        if seen:
            for field in seen:
                unseen.remove(field)
            async_add_entities(EbusSensor(coordinator, f) for f in seen)

    _add_seen()
    if unseen:
        entry.async_on_unload(coordinator.async_add_listener(_add_seen))

    # an adapter with a web UI adds its own metrics, also once its web API
    # answers later (it may have been slow at setup)
    web_added = False

    @callback
    def _add_web_sensors() -> None:
        nonlocal web_added
        if not web_added and coordinator.adapter_status:
            web_added = True
            async_add_entities(
                EbusAdapterSensor(coordinator, *spec) for spec in _ADAPTER_WEB_SENSORS)

    _add_web_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_web_sensors))

    # per-device Vaillant identification (article/serial), static diagnostic
    # values; one read later at runtime adds its sensors then
    identified: set[int] = set()

    @callback
    def _add_ident_sensors() -> None:
        new: list[SensorEntity] = []
        for zz, ident in coordinator.idents.items():
            if zz in identified:
                continue
            identified.add(zz)
            new.append(EbusIdentSensor(
                coordinator, zz, "artikelnummer", "ident_article", ident.article, "mdi:barcode"))
            new.append(EbusIdentSensor(
                coordinator, zz, "seriennummer", "ident_serial", ident.serial, "mdi:identifier"))
            if ident.year:
                week = f" KW{ident.week:02d}" if ident.week else ""
                new.append(EbusIdentSensor(
                    coordinator, zz, "baujahr", "ident_manufactured",
                    f"{ident.year}{week}", "mdi:calendar"))
        if new:
            async_add_entities(new)

    _add_ident_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_ident_sensors))

    # what a device that sends on its own (controller, gateway, ...) sent in the
    # last minute; added once it was seen sending, one registered before at once
    # (else it is unavailable after a start until the device sends again)
    senders = {(zz - 5) & 0xFF for zz in coordinator.devices
               if is_master((zz - 5) & 0xFF) and registry.async_get_entity_id(
                   "sensor", DOMAIN, sent_uid(coordinator.uid_prefix, f"{zz:02x}")) is not None}
    if senders:
        async_add_entities(EbusSentSensor(coordinator, qq) for qq in senders)

    @callback
    def _add_sent_sensors() -> None:
        if coordinator.engine is None:
            return
        # a master only (a garbled telegram can name a device's slave address
        # as its sender, whose sensor id would be its master's)
        new = [qq for qq in coordinator.engine.meter.senders
               if qq not in senders and is_master(qq) and slave_of(qq) in coordinator.devices]
        if new:
            senders.update(new)
            async_add_entities(EbusSentSensor(coordinator, qq) for qq in new)

    _add_sent_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_sent_sensors))

    # a heat pump's coefficient of performance now
    async_add_entities(
        EbusCopSensor(coordinator, address, *sources)
        for address in coordinator.catalog.addresses
        if (sources := cop_sources(coordinator.catalog.messages(address))) is not None)

    # what applies in a heating zone now; added with the zone's thermostat, once
    # one of its registers has a value
    pending = coordinator.catalog.zones()

    @callback
    def _add_zone_states() -> None:
        active = [z for z in pending if in_use(coordinator.data, z)]
        if active:
            for zone in active:
                pending.remove(zone)
            async_add_entities(EbusZoneStateSensor(coordinator, z) for z in active)

    _add_zone_states()
    if pending:
        entry.async_on_unload(coordinator.async_add_listener(_add_zone_states))


class EbusSensor(EbusBusEntity, SensorEntity):
    """A single decoded eBUS register value."""

    def __init__(self, coordinator: EbusCoordinator, field: Value) -> None:
        super().__init__(coordinator)
        self._field = field
        self._key = field.cache_key
        zz = coordinator.catalog.owner(field.msg)
        self._attr_unique_id = entity_uid(coordinator.uid_prefix, field.msg, field.label)
        self._attr_translation_key = field.key
        self._attr_icon = icon_for(field.field, field.msg.name)
        self._no_value = NO_VALUE_STATES.get(field.msg.name)
        # channels known to be unconnected on this device type (from the def
        # metadata, so the decision is static at registration) are off by default
        definition = coordinator.catalog.definition(zz)
        dead = disabled_field_labels(definition)
        # an unreviewed definition (user file, CDN) brings every register: its
        # read-on-demand ones (plain 'r', which ebusd does not poll either) start
        # disabled, so a new device does not flood the bus; polled and passive
        # ones show up at once
        on_demand = (definition is not None and definition.source != "bundled"
                     and field.msg.direction == "r")
        self._attr_entity_registry_enabled_default = field.label not in dead and not on_demand

        if field.field.values:  # value table -> enum sensor with its labels
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = options_of(field.field)
        else:
            unit = field.field.unit
            if unit:
                self._attr_native_unit_of_measurement = unit
            dev_cls, unit_state = _UNIT_CLASS.get(unit, (None, None))
            self._attr_device_class = dev_cls
            # a numeric reading gets long-term statistics: energy accumulates
            # (total_increasing), everything else is a measurement; text, date/
            # time and flag fields stay without a state class
            if has_numeric_value(field.field.type) and self._no_value is None:
                state = unit_state or SensorStateClass.MEASUREMENT
                if state is SensorStateClass.TOTAL_INCREASING and closes_period(field.msg):
                    # a closed period's total is a fixed figure, no running
                    # counter: as total (no last_reset) its history keeps every
                    # period's figure and stays compatible with statistics
                    # recorded before; its sum is no energy-dashboard source
                    state = SensorStateClass.TOTAL
                self._attr_state_class = state

        self._attr_device_info = coordinator.device_info(zz)

    @property
    def native_value(self) -> StateType:
        value = self.coordinator.data.get(self._key)
        if value is None and self._no_value is not None:
            return self._no_value
        # an ENUM sensor must only report one of its declared options; _attr_options
        # is set only for those and raises when unset (HA cached-property backing),
        # so read it defensively -- a non-enum sensor has no options to enforce
        options = getattr(self, "_attr_options", None)
        if options is not None and value not in options:
            return None
        return cast(StateType, shown(value, self._field.field.unit))

    @property
    def available(self) -> bool:
        return super().available and self._key in self.coordinator.data


class EbusZoneStateSensor(EbusBusEntity, SensorEntity):
    """What applies in a heating zone now: off, manual, a time slot, setback,
    Eco, quick veto, away (see zone_state)."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATES
    _attr_translation_key = "zone_state"
    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator: EbusCoordinator, zone: ClimateZone) -> None:
        super().__init__(coordinator)
        self._zone = zone
        self._attr_translation_placeholders = {"n": str(zone.n)}
        self._attr_unique_id = zone_state_uid(coordinator.uid_prefix, zone.zz, zone.n)
        self._attr_device_info = coordinator.device_info(int(zone.zz, 16))

    @property
    def native_value(self) -> StateType:
        return zone_state(self.coordinator.data, self._zone, dt_util.now())


class EbusCopSensor(EbusBusEntity, SensorEntity):
    """A heat pump's heat output over its electric power right now."""

    _attr_translation_key = "cop"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:gauge"

    def __init__(self, coordinator: EbusCoordinator, address: int,
                 heat: MessageDef, power: MessageDef) -> None:
        super().__init__(coordinator)
        self._heat = values_of(heat)[0].cache_key
        self._power = values_of(power)[0].cache_key
        self._attr_unique_id = cop_uid(coordinator.uid_prefix, f"{address:02x}")
        self._attr_device_info = coordinator.device_info(address)

    @property
    def native_value(self) -> StateType:
        data = self.coordinator.data
        return cop_of(data.get(self._heat), data.get(self._power))


class EbusAdapterSensor(CoordinatorEntity[EbusCoordinator], SensorEntity):
    """A diagnostic reading about the adapter link itself (not a bus register)."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: EbusCoordinator,
        slug: str,
        key: str,
        value: Callable[[EbusCoordinator], StateType],
        unit: str | None,
        device_class: SensorDeviceClass | None,
        state_class: SensorStateClass | None,
        icon: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._value = value
        self._attr_translation_key = key
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        if icon is not None:
            self._attr_icon = icon
        self._attr_unique_id = coordinator.uid("adapter", slug)
        self._attr_device_info = adapter_device_info()

    @property
    def native_value(self) -> StateType:
        return self._value(self.coordinator)


class EbusSentSensor(CoordinatorEntity[EbusCoordinator], SensorEntity):
    """The telegrams a device sent on its own in the last minute (e.g. whether
    a gateway talks to its controller), counted passively."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "sent_rate"
    _attr_native_unit_of_measurement = _PER_MINUTE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:send-outline"

    def __init__(self, coordinator: EbusCoordinator, qq: int) -> None:
        super().__init__(coordinator)
        self._qq = qq  # its master address; the device is its slave address
        zz = slave_of(qq)
        self._attr_unique_id = sent_uid(coordinator.uid_prefix, f"{zz:02x}")
        self._attr_device_info = coordinator.device_info(zz)

    @property
    def native_value(self) -> StateType:
        engine = self.coordinator.engine
        return engine.meter.sent_per_minute(time.monotonic(), self._qq) if engine else None


class EbusIdentSensor(CoordinatorEntity[EbusCoordinator], SensorEntity):
    """A static identification value (article/serial/year) read once at setup."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: EbusCoordinator, zz: int, slug: str, key: str, value: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._val = value
        self._attr_translation_key = key
        self._attr_icon = icon
        self._attr_unique_id = coordinator.uid(f"{zz:02x}", slug)
        self._attr_device_info = coordinator.device_info(zz)

    @property
    def native_value(self) -> StateType:
        return self._val
