"""Base entity for Wago2HAddon."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, RESYNC_GRACE
from .helpers import readback_base
from .hub import WagoHub
from .models import DigitalOutput, WagoIO


class WagoEntity(Entity):
    """Common base for all Wago entities."""

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(self, hub: WagoHub, io: WagoIO) -> None:
        self._hub = hub
        self._io = io
        self._attr_unique_id = f"{hub.host}_{io.io_id}"
        # IO entities keep their Calaos name ("Room - Name"). Entities with
        # has_entity_name=True (the per-PLC diagnostics) use a translated name
        # (translation_key) shown after the device name instead.
        if not self._attr_has_entity_name:
            self._attr_name = f"{io.room} - {io.name}" if io.room else io.name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, hub.host)},
            name=f"Wago PLC {hub.host}",
            manufacturer="Wago",
            model="750-881 (Calaos Codesys)",
            sw_version=hub.sw_version,
            configuration_url=f"http://{hub.host}",
        )

    @property
    def available(self) -> bool:
        return self._hub.available

    async def async_added_to_hass(self) -> None:
        """Follow the PLC Online/Offline state.

        Subclasses overriding this method MUST call
        ``await super().async_added_to_hass()``.
        """
        await super().async_added_to_hass()
        self.async_on_remove(
            self._hub.register_availability(self._on_hub_availability)
        )

    @callback
    def _on_hub_availability(self, _available: bool) -> None:
        # Re-publish so HA re-evaluates `available` (greys out / restores).
        self.async_write_ha_state()

    async def _async_initial_read(self) -> None:
        """Read the real state from the PLC once (override in subclasses)."""

    async def async_initial_read_when_online(self) -> None:
        """Run :meth:`_async_initial_read` now, or as soon as the PLC is online.

        When the PLC is offline at startup, each read would wait for a
        connection timeout, one entity after the other (the Modbus client is
        serialized), which could stall Home Assistant's startup for minutes.
        The read is therefore deferred to the moment the PLC comes back.
        """
        if self._hub.available:
            await self._async_initial_read()
            return

        unsub: Callable[[], None] | None = None

        @callback
        def _on_availability(online: bool) -> None:
            nonlocal unsub
            if not online or unsub is None:
                return
            unsub()
            unsub = None
            self.hass.async_create_task(self._async_initial_read())

        unsub = self._hub.register_availability(_on_availability)

        @callback
        def _cleanup() -> None:
            if unsub is not None:
                unsub()

        self.async_on_remove(_cleanup)


class WagoDigitalOutputEntity(WagoEntity):
    """Shared on/off logic for relay outputs (light and switch platforms).

    The real coil state is read at startup and then re-checked on every hub
    resync, so Home Assistant never keeps showing a state the PLC does not
    have (e.g. after the PLC ran its own program during a network outage).
    """

    def __init__(self, hub: WagoHub, io: DigitalOutput) -> None:
        super().__init__(hub, io)
        self._io: DigitalOutput = io
        self._attr_is_on = False
        self._last_command = 0.0
        # address the PLC is read back from (includes the KNX offset)
        self._readback_var = readback_base(io.var, io.knx)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._hub.register_output_state(self._readback_var, self._on_resync)
        )
        # Startup read only when the PLC is reachable: otherwise the hub
        # resync that runs as soon as it comes back sets the real state.
        if self._hub.available:
            state = await self._hub.read_digital_output(self._readback_var)
            if state is not None:
                self._attr_is_on = state
                self.async_write_ha_state()

    @callback
    def _on_resync(self, state: bool) -> None:
        # A resync read may have been taken just before our own command was
        # applied: never let it overwrite a fresh command.
        if time.monotonic() - self._last_command < RESYNC_GRACE:
            return
        if state != self._attr_is_on:
            self._attr_is_on = state
            self.async_write_ha_state()

    async def _async_set(self, value: bool) -> None:
        self._last_command = time.monotonic()
        if not await self._hub.set_digital_output(
            self._io.var, self._io.wago_841, value, self._io.knx
        ):
            raise HomeAssistantError(
                f"{self.name}: the Wago PLC {self._hub.host} did not accept "
                "the command (unreachable?)"
            )
        self._attr_is_on = value
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)
