"""The base of the entities that show bus values (not the adapter's own)."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Final

from aioebus.messages import MessageDef
from homeassistant.core import HassJob, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import EbusCoordinator

# seconds until a controller has recalculated what a change set in effect
SETTLE_S: Final = 5.0


class EbusBusEntity(CoordinatorEntity[EbusCoordinator]):
    """A value from the bus: unavailable once the link has been down too long
    for the last value to count as current (see EbusCoordinator.bus_stale), or
    its device has given no sign for too long (EbusCoordinator.device_silent)."""

    _attr_has_entity_name = True
    _device_zz: int  # the bus address of the device it belongs to

    def _set_device(self, zz: int) -> None:
        """Attach the entity to the device at this bus address."""
        self._device_zz = zz
        self._attr_device_info = self.coordinator.device_info(zz)

    @property
    def available(self) -> bool:
        # evaluated for every entity at every update: keep it cheap
        return (super().available and not self.coordinator.bus_stale
                and not self.coordinator.device_silent(self._device_zz))


class EbusSettlingEntity(EbusBusEntity):
    """A bus entity whose changes take effect on the controller with a delay:
    what a change touched is read at once, and what the controller derives from
    it again a few seconds later."""

    _reread: Callable[[], None] | None = None  # cancels the pending read
    _settling: tuple[MessageDef | None, ...] = ()

    async def _read_change(self, now: tuple[MessageDef | None, ...],
                           settled: tuple[MessageDef | None, ...]) -> None:
        await self.coordinator.async_read_now(*now)
        self._cancel_reread()
        if self.hass is not None and any(settled):
            self._settling = settled
            self._reread = async_call_later(self.hass, SETTLE_S, HassJob(
                self._read_settled, "ebus re-read after a change", cancel_on_shutdown=True))

    @callback
    def _read_settled(self, _now: datetime) -> None:
        self._reread = None
        self.hass.async_create_background_task(
            self.coordinator.async_read_now(*self._settling), "ebus re-read after a change")

    def _cancel_reread(self) -> None:
        if self._reread is not None:
            self._reread()
            self._reread = None

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_reread()
        await super().async_will_remove_from_hass()


def legacy_temperatures(cls: type, base: type) -> None:
    """A Home Assistant before the native temperature API (2026.8) reads the
    unit and both temperatures under their old names: give them to it, so a
    newer one does not see the deprecated names."""
    if hasattr(base, "native_current_temperature"):
        return
    cls._attr_temperature_unit = cls._attr_native_temperature_unit  # type: ignore[attr-defined]
    for name in ("current_temperature", "target_temperature"):
        native = getattr(cls, "native_" + name)
        setattr(cls, name, property(native.fget))
