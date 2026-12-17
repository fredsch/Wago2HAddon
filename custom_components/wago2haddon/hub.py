"""Central hub for a single Wago PLC: Modbus, UDP, heartbeat and dispatch."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import (
    CMD_DALI_GET,
    CMD_DALI_SET,
    CMD_GET_VERSION,
    CMD_HEARTBEAT,
    CMD_SET_SERVER_IP,
    DEFAULT_MONITOR_INTERVAL,
    DOMAIN,
    MSG_INPUT_PREFIX,
    MODBUS_SLAVE_ID,
    OUTPUT_READBACK_OFFSET,
    RESYNC_MAX_SPAN,
    UDP_BIND_ATTEMPTS,
)
from .helpers import output_address, readback_addresses
from .models import WagoIO
from .modbus_tcp import ModbusError, ModbusTcpClient

_LOGGER = logging.getLogger(__name__)


class UdpBindError(Exception):
    """The UDP listener port could not be bound."""


def detect_local_ip(target: str) -> str | None:
    """Return the local IP that would be used to reach ``target``."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target, 9))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(
        self,
        on_datagram: Callable[[str, str], None],
        on_lost: Callable[[], None] | None = None,
    ) -> None:
        self._on_datagram = on_datagram
        self._on_lost = on_lost
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        # A datagram normally carries one "WAGO INT ..." message, but process
        # every NUL/newline-separated part defensively so none is ever dropped.
        for chunk in data.replace(b"\n", b"\x00").split(b"\x00"):
            text = chunk.decode("latin-1", "replace").strip()
            if text:
                self._on_datagram(text, addr[0])

    def error_received(self, exc) -> None:  # type: ignore[override]
        _LOGGER.debug("UDP error: %s", exc)

    def connection_lost(self, exc) -> None:  # type: ignore[override]
        if self._on_lost is not None:
            self._on_lost()


class WagoHub:
    """Owns all communication with one Wago PLC."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        host: str,
        modbus_port: int,
        udp_port: int,
        heartbeat_interval: float,
        local_ip: str | None,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.host = host
        self.udp_port = udp_port
        self.heartbeat_interval = heartbeat_interval
        self.local_ip = local_ip or detect_local_ip(host)

        self._modbus = ModbusTcpClient(host, modbus_port, slave=MODBUS_SLAVE_ID)
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._udp_closed: asyncio.Event = asyncio.Event()
        self._heartbeat_task: asyncio.Task | None = None
        self._monitor_task: asyncio.Task | None = None

        # var -> list of callbacks(state: bool) for input dispatch (UDP edges)
        self._input_listeners: dict[int, list[Callable[[bool], None]]] = {}

        # var -> callbacks(state) receiving periodic resync results (Modbus)
        self._output_state_watchers: dict[int, list[Callable[[bool], None]]] = {}
        self._input_state_watchers: dict[int, list[Callable[[bool], None]]] = {}
        self._resync_lock = asyncio.Lock()

        # Only datagrams coming from the PLC itself are trusted. Resolved to IP
        # address(es) in async_setup(); the configured host is used until then.
        self._plc_ips: set[str] = {host}
        self._rejected_ips: set[str] = set()

        # availability change subscribers (connectivity sensor, etc.)
        self._availability_listeners: list[Callable[[bool], None]] = []

        # serialized DALI GET support
        self._dali_lock = asyncio.Lock()
        self._dali_pending: deque[asyncio.Future] = deque()

        # version query support
        self._version_lock = asyncio.Lock()
        self._version_pending: deque[asyncio.Future] = deque()
        self.sw_version: str | None = None

        self.available = False

    # -- lifecycle ------------------------------------------------------------
    async def async_setup(self) -> None:
        """Open sockets and start the heartbeat.

        Does not raise when the PLC is merely offline (Modbus unreachable), but
        raises :class:`UdpBindError` when the UDP port cannot be bound: without
        it no heartbeat can be sent, so the PLC would resume its internal
        program while Home Assistant also drives the outputs.
        """
        with contextlib.suppress(ModbusError):
            await self._modbus.connect()
            self.available = True

        loop = self.hass.loop

        # Resolve the PLC address so incoming datagrams can be authenticated
        # by source IP (the host may have been entered as a hostname).
        try:
            infos = await loop.getaddrinfo(self.host, None, family=socket.AF_INET)
            resolved = {info[4][0] for info in infos}
            if resolved:
                self._plc_ips = resolved
        except OSError as err:
            _LOGGER.debug("Could not resolve PLC host %s: %s", self.host, err)

        # Bind a SINGLE exclusive socket to receive the PLC's input packets.
        #
        # IMPORTANT: do NOT use reuse_port. On Linux SO_REUSEPORT makes the
        # kernel load-balance incoming datagrams across *every* socket bound to
        # the port, so a socket lingering from a previous setup (after a reload,
        # update or restart) would silently steal a share of the PLC's input
        # notifications - causing intermittently "missed" clicks. An exclusive
        # bind guarantees every packet reaches this one socket.
        self._udp_closed.clear()
        self._udp_transport = None
        last_err: OSError | None = None
        for attempt in range(UDP_BIND_ATTEMPTS):
            try:
                self._udp_transport, _ = await loop.create_datagram_endpoint(
                    lambda: _UdpProtocol(self._handle_datagram, self._udp_closed.set),
                    local_addr=("0.0.0.0", self.udp_port),
                )
                break
            except OSError as err:
                # Port still held by the previous socket during a reload; wait
                # for it to be released, then retry.
                last_err = err
                _LOGGER.debug(
                    "UDP bind attempt %d/%d failed: %s",
                    attempt + 1, UDP_BIND_ATTEMPTS, err,
                )
                await asyncio.sleep(0.5)
        if self._udp_transport is None:
            # Refuse to run half-way: no UDP socket means no heartbeat, so the
            # PLC would resume its internal program and fight Home Assistant
            # for the outputs. Home Assistant retries the setup automatically.
            await self._modbus.close()
            self.available = False
            raise UdpBindError(
                f"UDP port {self.udp_port} is already in use (a running Calaos "
                f"server, or another program?): {last_err}"
            )
        self._heartbeat_task = loop.create_task(self._heartbeat_loop())
        self._monitor_task = loop.create_task(self._monitor_loop())

        # Best-effort: read the Calaos program version so it can be shown on the
        # device page. Non-blocking beyond a short timeout.
        if self.available:
            self.set_sw_version(await self.get_version())

        _LOGGER.info(
            "Wago hub %s ready (local_ip=%s, udp=%d, version=%s)",
            self.host, self.local_ip, self.udp_port, self.sw_version,
        )

    async def async_shutdown(self) -> None:
        for task in (self._heartbeat_task, self._monitor_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._udp_transport:
            self._udp_transport.close()
            # Wait for the socket to be fully released so a subsequent reload can
            # rebind the port cleanly (avoids two sockets briefly sharing it).
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._udp_closed.wait(), timeout=2.0)
            self._udp_transport = None
        await self._modbus.close()

    # -- heartbeat ------------------------------------------------------------
    async def _heartbeat_loop(self) -> None:
        """Keep the PLC in server mode so its internal program stays suspended."""
        while True:
            try:
                if self.local_ip:
                    self._udp_send(f"{CMD_SET_SERVER_IP} {self.local_ip}")
                self._udp_send(CMD_HEARTBEAT)
            except Exception as err:  # noqa: BLE001 - never kill the loop
                _LOGGER.debug("heartbeat send failed: %s", err)
            await asyncio.sleep(self.heartbeat_interval)

    async def _monitor_loop(self) -> None:
        """Track Online/Offline and resynchronise entity states periodically.

        Every cycle reads all watched outputs and inputs in a few batched Modbus
        requests. This both proves the PLC is reachable and corrects any drift
        (a lost UDP edge, or outputs changed while the PLC was running its own
        program during a network outage).
        """
        while True:
            await asyncio.sleep(DEFAULT_MONITOR_INTERVAL)
            try:
                await self._modbus.connect()
                if self._output_state_watchers or self._input_state_watchers:
                    ok = await self.async_resync()
                else:
                    # nothing to resync: cheap side-effect-free probe
                    await self._modbus.read_coils(0, 1)
                    ok = True
                # this cycle already resynced, no need for another one
                self._set_available(ok, resync=False)
            except ModbusError:
                self._set_available(False)

    # -- availability ---------------------------------------------------------
    @callback
    def register_availability(
        self, cb: Callable[[bool], None]
    ) -> Callable[[], None]:
        self._availability_listeners.append(cb)

        def _unregister() -> None:
            if cb in self._availability_listeners:
                self._availability_listeners.remove(cb)

        return _unregister

    @callback
    def _set_available(self, value: bool, resync: bool = True) -> None:
        changed = value != self.available
        self.available = value
        if not changed:
            return
        if value:
            _LOGGER.info("Wago PLC %s is back online", self.host)
            if resync:
                # states may have changed while unreachable: re-read them now
                self.hass.async_create_task(self.async_resync())
        else:
            _LOGGER.warning("Wago PLC %s is unreachable", self.host)
        for cb in list(self._availability_listeners):
            try:
                cb(value)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("availability listener failed")
        # refresh the version whenever the PLC (re)appears
        if value and self.sw_version is None:
            self.hass.async_create_task(self._refresh_version())

    async def _refresh_version(self) -> None:
        self.set_sw_version(await self.get_version())

    @callback
    def set_sw_version(self, version: str | None) -> None:
        """Store the Calaos program version and push it to the device page.

        The device page shows the version captured in DeviceInfo when the
        entities were created; if it is only known later (PLC offline at
        startup), the device registry must be updated explicitly.
        """
        if not version or version == self.sw_version:
            return
        self.sw_version = version
        registry = dr.async_get(self.hass)
        # Identifiers are only unique per config entry since HA 2026.9: look
        # the device up within this entry (never `async_get_device`).
        device = registry.async_get_device_by_identifier(
            (DOMAIN, self.host), self.entry_id
        )
        if device is not None and device.sw_version != version:
            registry.async_update_device(device.id, sw_version=version)

    # -- UDP ------------------------------------------------------------------
    def _udp_send(self, command: str) -> None:
        if self._udp_transport is None:
            return
        # calaos_base sends the string with a trailing NUL (length + 1)
        self._udp_transport.sendto(command.encode("latin-1") + b"\x00",
                                   (self.host, self.udp_port))

    @callback
    def _handle_datagram(self, text: str, src_ip: str) -> None:
        # Security: anything on the LAN can send UDP to port 4646. Only trust
        # the PLC, otherwise a spoofed "WAGO INT" could trigger automations.
        if src_ip not in self._plc_ips:
            if src_ip not in self._rejected_ips:
                self._rejected_ips.add(src_ip)
                _LOGGER.warning(
                    "Ignoring UDP message from %s: not the Wago PLC (%s)",
                    src_ip, ", ".join(sorted(self._plc_ips)),
                )
            return
        if text.startswith(MSG_INPUT_PREFIX):
            # "WAGO INT <var> <0|1>"
            parts = text.split()
            if len(parts) >= 4:
                try:
                    var = int(parts[2])
                    state = parts[3] == "1"
                except ValueError:
                    return
                self._dispatch_input(var, state)
        elif text.startswith(CMD_GET_VERSION):
            # response "WAGO_GET_VERSION <H>.<L> <model>"
            if self._version_pending:
                fut = self._version_pending.popleft()
                if not fut.done():
                    fut.set_result(text)
        elif text.startswith(CMD_DALI_GET):
            # response "WAGO_DALI_GET <status 0/1> <dimm%>"
            if self._dali_pending:
                fut = self._dali_pending.popleft()
                if not fut.done():
                    fut.set_result(text)

    # -- input dispatch -------------------------------------------------------
    @callback
    def register_input(self, var: int, cb: Callable[[bool], None]) -> Callable[[], None]:
        self._input_listeners.setdefault(var, []).append(cb)

        def _unregister() -> None:
            listeners = self._input_listeners.get(var)
            if listeners and cb in listeners:
                listeners.remove(cb)

        return _unregister

    @callback
    def _dispatch_input(self, var: int, state: bool) -> None:
        for cb in self._input_listeners.get(var, []):
            try:
                cb(state)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("input listener for var %d failed", var)

    # -- state resynchronisation ----------------------------------------------
    @staticmethod
    def _register(
        table: dict[int, list[Callable[[bool], None]]],
        var: int,
        cb: Callable[[bool], None],
    ) -> Callable[[], None]:
        table.setdefault(var, []).append(cb)

        def _unregister() -> None:
            listeners = table.get(var)
            if listeners and cb in listeners:
                listeners.remove(cb)
                if not listeners:
                    del table[var]

        return _unregister

    @callback
    def register_output_state(
        self, var: int, cb: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Receive the real output state on every resync."""
        return self._register(self._output_state_watchers, var, cb)

    @callback
    def register_input_state(
        self, var: int, cb: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Receive the real input line state on every resync."""
        return self._register(self._input_state_watchers, var, cb)

    @staticmethod
    def _chunks(variables: list[int]) -> list[tuple[int, int]]:
        """Group sorted vars into (start, count) spans of at most RESYNC_MAX_SPAN."""
        spans: list[tuple[int, int]] = []
        start = prev = None
        for var in variables:
            if start is None:
                start = prev = var
            elif var - start < RESYNC_MAX_SPAN:
                prev = var
            else:
                spans.append((start, prev - start + 1))
                start = prev = var
        if start is not None:
            spans.append((start, prev - start + 1))
        return spans

    async def _read_coil_map(self, variables: set[int], output: bool) -> dict[int, bool]:
        """Batch-read coils for ``variables``; falls back to per-var reads."""
        result: dict[int, bool] = {}
        offset = OUTPUT_READBACK_OFFSET if output else 0
        for start, count in self._chunks(sorted(variables)):
            try:
                bits = await self._modbus.read_coils(start + offset, count)
                for var in variables:
                    if start <= var < start + count:
                        result[var] = bits[var - start]
                continue
            except ModbusError as err:
                if not self._modbus.connected:
                    # Transport failure (PLC unreachable): abort immediately
                    # instead of timing out once per variable.
                    raise
                # Exception response (e.g. a gap in the address range): the
                # link is fine, so fall back to reading this span var by var.
                _LOGGER.debug(
                    "batch read %d+%d (output=%s) refused, per-var fallback: %s",
                    start, count, output, err,
                )
            for var in variables:
                if start <= var < start + count:
                    state = (
                        await self.read_digital_output(var)
                        if output
                        else await self.read_digital_input(var)
                    )
                    if state is not None:
                        result[var] = state
                    elif not self._modbus.connected:
                        raise ModbusError("connection lost during resync")
        return result

    async def async_resync(self) -> bool:
        """Re-read every watched output and input and push the real states.

        Returns True if at least one value could be read (PLC reachable).
        """
        async with self._resync_lock:
            try:
                outputs = await self._read_coil_map(
                    set(self._output_state_watchers), True
                )
                inputs = await self._read_coil_map(
                    set(self._input_state_watchers), False
                )
            except ModbusError as err:
                _LOGGER.debug("resync aborted: %s", err)
                return False
        for table, values in (
            (self._output_state_watchers, outputs),
            (self._input_state_watchers, inputs),
        ):
            for var, state in values.items():
                for cb in list(table.get(var, [])):
                    try:
                        cb(state)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("resync listener for var %d failed", var)
        expected = bool(self._output_state_watchers or self._input_state_watchers)
        return bool(outputs or inputs) or not expected

    # -- Modbus helpers (address translation matches calaos_base) -------------
    async def read_digital_input(self, var: int) -> bool | None:
        try:
            return await self._modbus.read_coil(var)
        except ModbusError as err:
            _LOGGER.debug("read_digital_input(%d) failed: %s", var, err)
            return None

    async def set_digital_output(
        self, var: int, wago_841: bool, value: bool, knx: bool = False
    ) -> bool:
        addr = output_address(var, wago_841, knx)
        try:
            await self._modbus.write_coil(addr, value)
            self._set_available(True)
            return True
        except ModbusError as err:
            _LOGGER.warning("set_digital_output(%d)=%s failed: %s", var, value, err)
            self._set_available(False)
            return False

    async def read_digital_output(self, var: int) -> bool | None:
        """Read an output coil back (offset 0x200, fall back to raw var).

        ``var`` is the read-back base address (see ``helpers.readback_base``).
        """
        for addr in readback_addresses(var):
            try:
                return await self._modbus.read_coil(addr)
            except ModbusError:
                continue
        return None

    async def read_analog(self, var: int, signed: bool = True) -> int | None:
        try:
            if signed:
                return await self._modbus.read_register_signed(var)
            return (await self._modbus.read_holding_registers(var, 1))[0]
        except ModbusError as err:
            _LOGGER.debug("read_analog(%d) failed: %s", var, err)
            return None

    # -- DALI -----------------------------------------------------------------
    def dali_set(self, line: int, group: int, address: int,
                 dimm_percent: int, fade_time: int) -> None:
        dimm_percent = max(0, min(100, int(dimm_percent)))
        self._udp_send(
            f"{CMD_DALI_SET} {line} {group} {address} {dimm_percent} {fade_time}"
        )

    async def dali_get(self, line: int, address: int,
                       timeout: float = 2.0) -> tuple[bool, int] | None:
        """Query a DALI ballast state. Returns (is_on, dimm_percent) or None."""
        async with self._dali_lock:
            fut: asyncio.Future = self.hass.loop.create_future()
            self._dali_pending.append(fut)
            self._udp_send(f"{CMD_DALI_GET} {line} {address}")
            try:
                text = await asyncio.wait_for(fut, timeout)
            except TimeoutError:
                if fut in self._dali_pending:
                    self._dali_pending.remove(fut)
                return None
            parts = text.split()
            if len(parts) >= 3:
                try:
                    return parts[1] != "0", int(parts[2])
                except ValueError:
                    return None
            return None

    # -- version --------------------------------------------------------------
    async def get_version(self, timeout: float = 3.0) -> str | None:
        """Query the Calaos program version. Returns e.g. "2.3" or None."""
        if self._udp_transport is None:
            return None
        async with self._version_lock:
            fut: asyncio.Future = self.hass.loop.create_future()
            self._version_pending.append(fut)
            self._udp_send(CMD_GET_VERSION)
            try:
                text = await asyncio.wait_for(fut, timeout)
            except TimeoutError:
                if fut in self._version_pending:
                    self._version_pending.remove(fut)
                return None
            # "WAGO_GET_VERSION <H>.<L> <model>"
            parts = text.split()
            if len(parts) >= 2:
                return parts[1]
            return None


@dataclass
class WagoData:
    """Runtime data of a config entry (``entry.runtime_data``)."""

    hub: WagoHub
    devices: list[WagoIO]
    scan_interval: int
    multi_click_ms: int
    long_press_ms: int
    restore_state: bool


type WagoConfigEntry = ConfigEntry[WagoData]
