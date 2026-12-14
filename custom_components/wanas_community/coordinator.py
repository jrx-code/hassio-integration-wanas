"""DataUpdateCoordinator for Wanas integration."""

from __future__ import annotations

import asyncio
import ctypes
import logging
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from pymodbus.client import AsyncModbusTcpClient, AsyncModbusUdpClient
from pymodbus.framer import FramerType

from .clock import decode_clock, encode_clock
from .const import (
    ALWAYS_READ_ADDRESSES,
    BUS_TIMEOUT,
    CLOCK_DATE_ADDRESS,
    CLOCK_TIME_ADDRESS,
    CONF_PROTOCOL,
    CONF_REGISTERS,
    CONF_SCAN_INTERVAL,
    CONF_SLAVE_ID,
    DEFAULT_PROTOCOL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FEATURE_DEFAULTS,
    FEATURES,
    MAX_FAILED_POLLS,
    MAX_READ_BLOCK,
    PROTOCOL_TCP,
    PROTOCOL_UDP,
    SCHEDULE_DAY_ADDRESS,
    SCHEDULE_FIRST_ADDRESS,
    SCHEDULE_REGISTER_COUNT,
    RegisterDataType,
    feature_addresses,
    get_default_registers,
)

_LOGGER = logging.getLogger(__name__)


class UnsupportedRegister(HomeAssistantError):
    """The address or required write function is unsupported by the controller."""


def _build_read_blocks(
    addresses: list[int], max_gap: int = 3, max_block: int = MAX_READ_BLOCK
) -> list[tuple[int, int]]:
    """Group sorted addresses into contiguous read blocks.

    Returns list of (start_address, count) tuples.
    Addresses within max_gap of each other are merged into one block, and no block
    grows past max_block registers - RS485 gateways in the field stop answering
    long reads, and a single unanswered read takes down every entity.
    """
    if not addresses:
        return []

    sorted_addrs = sorted(set(addresses))
    blocks: list[tuple[int, int]] = []
    block_start = sorted_addrs[0]
    block_end = sorted_addrs[0]

    for addr in sorted_addrs[1:]:
        if addr - block_end <= max_gap and addr - block_start + 1 <= max_block:
            block_end = addr
        else:
            blocks.append((block_start, block_end - block_start + 1))
            block_start = addr
            block_end = addr

    blocks.append((block_start, block_end - block_start + 1))
    return blocks


class WanasCoordinator(DataUpdateCoordinator[dict[int, int]]):
    """Coordinator to manage Modbus data fetching for Wanas."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.host: str = entry.data[CONF_HOST]
        self.port: int = entry.data[CONF_PORT]
        self.slave_id: int = entry.data[CONF_SLAVE_ID]
        self.protocol: str = entry.data.get(CONF_PROTOCOL, DEFAULT_PROTOCOL)
        self._client: AsyncModbusTcpClient | AsyncModbusUdpClient | None = None
        # One RS485 bus behind a transparent gateway: every exchange, read or write,
        # has to be the only one in flight. RTU frames carry no transaction id, so
        # overlapping requests cannot be told apart on the way back.
        self._bus = asyncio.Lock()
        # Last known schedule of every day (0 = Sunday), from a full week read. Kept in
        # step with each poll for the day register 8 selects and with every schedule
        # write, so it is re-read from the bus only at start-up and once a day.
        self.week: dict[int, list[int]] | None = None
        # Set when register 8 or 10-23 is rejected; stops further week reads.
        self.week_unsupported = False
        # Polls that failed in a row, and when one last succeeded, for diagnostics and
        # to decide when to start over with a new socket.
        self.failed_polls = 0
        self.last_poll_success: datetime | None = None
        # Cleared at the start of every poll; every read/write appends an entry
        # so diagnostics show what actually happened on the bus this cycle.
        self.bus_log: deque[dict[str, Any]] = deque(maxlen=200)

        # Build effective register map: defaults overridden by user options
        defaults = get_default_registers()
        overrides = entry.options.get(CONF_REGISTERS, {})
        self.registers: dict[str, int | str] = {**defaults, **overrides}

        # Optional modules the unit does not have: options win over the original
        # answers from the config flow, so they can be corrected later.
        self.features: dict[str, bool] = {
            name: entry.options.get(name, entry.data.get(name, FEATURE_DEFAULTS[name]))
            for name in FEATURES
        }

        # Pre-compute read blocks from address keys only (skip *_name keys).
        # Registers belonging to a module the unit does not have are dropped, unless
        # another entity that is still present also reads them.
        skip: set[int] = set()
        for name, present in self.features.items():
            if not present:
                skip |= feature_addresses(name)
        keep = {
            v for k, v in self.registers.items()
            if k.endswith("_address") and isinstance(v, int)
        } - skip
        keep |= ALWAYS_READ_ADDRESSES
        self._read_blocks = _build_read_blocks(sorted(keep))

    @property
    def read_blocks(self) -> list[tuple[int, int]]:
        """The (start, count) requests this coordinator issues, for diagnostics."""
        return list(self._read_blocks)

    def has_feature(self, feature: str | None) -> bool:
        """Whether an entity's optional module is present. Untagged entities always are."""
        return feature is None or self.features.get(feature, True)

    def _append_bus_log(
        self,
        op: str,
        address: int,
        *,
        count: int = 1,
        ok: bool,
        error: str | None = None,
    ) -> None:
        """Record one Modbus exchange for diagnostics (caller holds the bus lock)."""
        entry: dict[str, Any] = {
            "op": op,
            "address": address,
            "count": count,
            "ok": ok,
        }
        if error is not None:
            entry["error"] = error
        self.bus_log.append(entry)

    def _create_client(self) -> AsyncModbusTcpClient | AsyncModbusUdpClient:
        """Create a Modbus client based on protocol selection."""
        if self.protocol == PROTOCOL_UDP:
            return AsyncModbusUdpClient(
                host=self.host, port=self.port, framer=FramerType.SOCKET
            )
        if self.protocol == PROTOCOL_TCP:
            return AsyncModbusTcpClient(
                host=self.host, port=self.port, framer=FramerType.SOCKET
            )
        # RTU over TCP
        return AsyncModbusTcpClient(
            host=self.host, port=self.port, framer=FramerType.RTU
        )

    def _drop_client(self) -> None:
        """Close and forget the client. Dropping it without closing leaks the socket."""
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing must never mask the real error
                _LOGGER.debug("Ignoring error while closing the Modbus client", exc_info=True)

    async def _get_client(self) -> AsyncModbusTcpClient | AsyncModbusUdpClient:
        """Get or create the Modbus client."""
        if self._client is None or not self._client.connected:
            self._drop_client()
            self._client = self._create_client()
            async with asyncio.timeout(BUS_TIMEOUT):
                connected = await self._client.connect()
            if not connected:
                self._drop_client()
                raise UpdateFailed(
                    f"Failed to connect to Modbus device at {self.host}:{self.port}"
                )
        return self._client

    async def _read_registers(
        self, client: AsyncModbusTcpClient | AsyncModbusUdpClient, address: int, count: int
    ) -> list[int]:
        """Read holding registers and return values."""
        try:
            async with asyncio.timeout(BUS_TIMEOUT):
                result = await client.read_holding_registers(
                    address=address, count=count, device_id=self.slave_id
                )
        except Exception as err:
            self._append_bus_log(
                "read", address, count=count, ok=False, error=type(err).__name__
            )
            raise
        if result.isError():
            self._append_bus_log(
                "read", address, count=count, ok=False, error=str(result)
            )
            error = UnsupportedRegister if getattr(result, "exception_code", None) == 2 else UpdateFailed
            raise error(
                f"Error reading registers at address {address}: {result}"
            )
        if len(result.registers) != count:
            self._append_bus_log("read", address, count=count, ok=False, error="short response")
            raise UpdateFailed(f"Incomplete response reading {count} registers from {address}")
        self._append_bus_log("read", address, count=count, ok=True)
        return result.registers

    async def _poll_block(
        self,
        client: AsyncModbusTcpClient | AsyncModbusUdpClient,
        start: int,
        count: int,
        data: dict[int, int],
        supported: list[tuple[int, int]],
    ) -> None:
        """Split an illegal-address range and retain only ranges the unit accepts."""
        try:
            values = await self._read_registers(client, start, count)
        except UnsupportedRegister:
            if count > 1:
                half = count // 2
                await self._poll_block(client, start, half, data, supported)
                await self._poll_block(client, start + half, count - half, data, supported)
            return
        supported.append((start, count))
        data.update(enumerate(values, start))

    async def _async_update_data(self) -> dict[int, int]:
        """Fetch data from Modbus device, starting over with a new socket after repeated failures."""
        try:
            data = await self._poll()
        except UpdateFailed:
            self.failed_polls += 1
            if self.failed_polls >= MAX_FAILED_POLLS:
                _LOGGER.debug(
                    "Wanas: %s failed polls in a row, reconnecting", self.failed_polls
                )
                async with self._bus:
                    self._drop_client()
            raise
        self.failed_polls = 0
        self.last_poll_success = dt_util.utcnow()
        return data

    async def _poll(self) -> dict[int, int]:
        """Read every register block once."""
        async with self._bus:
            self.bus_log.clear()
            try:
                client = await self._get_client()
            except UpdateFailed:
                raise
            except Exception as err:
                self._drop_client()
                raise UpdateFailed(f"Connection error: {err}") from err

            data: dict[int, int] = {}
            try:
                supported: list[tuple[int, int]] = []
                for start, count in self._read_blocks:
                    await self._poll_block(client, start, count, data, supported)
                if not supported:
                    raise UpdateFailed("The controller rejected all configured registers")
                self._read_blocks = supported
            except UpdateFailed:
                raise
            except Exception as err:
                self._drop_client()
                raise UpdateFailed(f"Error fetching data: {err}") from err

        self._sync_week_from_poll(data)
        return data

    def _sync_week_from_poll(self, data: dict[int, int]) -> None:
        """Take the selected day's program from a regular poll into the week cache.

        Edits made on the unit's own panel show up here for whichever day register 8
        points at, without stepping through the week.
        """
        if self.week is None:
            return
        day = data.get(SCHEDULE_DAY_ADDRESS)
        addresses = range(SCHEDULE_FIRST_ADDRESS, SCHEDULE_FIRST_ADDRESS + SCHEDULE_REGISTER_COUNT)
        if day is None or not 0 <= day < 7 or any(a not in data for a in addresses):
            return
        self.week[day] = [data[a] for a in addresses]

    async def async_refresh_week(self) -> bool:
        """Read the whole week into the cache and tell the entities.

        A week read writes register 8 seven times. Whether the unit keeps that
        register in EEPROM is not documented, so this runs at start-up and once a
        day rather than on every poll or every time a dashboard opens.

        If the controller rejects register 8 or 10-23, remember that and skip all
        further week reads (including the daily 03:17 pass) after one warning.
        """
        if self.week_unsupported:
            return False
        try:
            week = await self.async_read_week()
        except UnsupportedRegister as err:
            self.week_unsupported = True
            self.week = None
            _LOGGER.warning(
                "Wanas: weekly schedule not supported by this controller (%s); "
                "skipping further week reads",
                err,
            )
            self.async_update_listeners()
            return False
        except HomeAssistantError as err:
            _LOGGER.warning("Wanas: could not read the weekly schedule: %s", err)
            return False
        self.week = week
        self.async_update_listeners()
        return True

    async def _write_locked(self, address: int, value: int) -> None:
        """Write one holding register. The caller must hold the bus lock."""
        try:
            client = await self._get_client()
            async with asyncio.timeout(BUS_TIMEOUT):
                result = await client.write_register(
                    address=address, value=value, device_id=self.slave_id
                )
        except Exception as err:
            self._append_bus_log("write", address, ok=False, error=type(err).__name__)
            self._drop_client()
            raise HomeAssistantError(
                f"Wanas: writing register {address} failed: {err}"
            ) from err

        if result.isError():
            # The device refused the write - a read-only register or a value out of
            # range. That is a bad request, not a broken connection, so the client
            # stays open and the user gets told what happened.
            self._append_bus_log("write", address, ok=False, error=str(result))
            error = UnsupportedRegister if getattr(result, "exception_code", None) in (1, 2) else HomeAssistantError
            raise error(
                f"Wanas: device rejected the write of {value} to register {address}: {result}"
            )
        self._append_bus_log("write", address, ok=True)

    async def _read_locked(self, address: int, count: int) -> list[int]:
        """Read holding registers for a service call. The caller must hold the bus lock."""
        try:
            client = await self._get_client()
            async with asyncio.timeout(BUS_TIMEOUT):
                result = await client.read_holding_registers(
                    address=address, count=count, device_id=self.slave_id
                )
        except Exception as err:
            self._append_bus_log(
                "read", address, count=count, ok=False, error=type(err).__name__
            )
            self._drop_client()
            raise HomeAssistantError(
                f"Wanas: reading registers {address}-{address + count - 1} failed: {err}"
            ) from err
        if result.isError():
            self._append_bus_log(
                "read", address, count=count, ok=False, error=str(result)
            )
            error = UnsupportedRegister if getattr(result, "exception_code", None) == 2 else HomeAssistantError
            raise error(
                f"Wanas: device rejected the read of registers {address}-{address + count - 1}: {result}"
            )
        if len(result.registers) != count:
            self._append_bus_log("read", address, count=count, ok=False, error="short response")
            raise HomeAssistantError(f"Wanas: incomplete read of {count} registers from {address}")
        self._append_bus_log("read", address, count=count, ok=True)
        return list(result.registers)

    async def async_write_register(self, address: int, value: int) -> None:
        """Write a value to a holding register."""
        async with self._bus:
            await self._write_locked(address, value)

        # Show the new value at once instead of waiting out the refresh debounce,
        # then confirm it against the device on the next poll.
        if self.data is not None:
            self.async_set_updated_data({**self.data, address: value})
        await self.async_request_refresh()

    async def async_write_registers(self, values: dict[int, int]) -> None:
        """Write several registers in order as one exchange nothing else can interleave with."""
        async with self._bus:
            for address, value in values.items():
                await self._write_locked(address, value)

        if self.data is not None:
            self.async_set_updated_data({**self.data, **values})
        await self.async_request_refresh()

    @asynccontextmanager
    async def _schedule_bus(self):
        """Hold the selector for the exchange; preserve the first failure if restore fails."""
        async with self._bus:
            (selected,) = await self._read_locked(SCHEDULE_DAY_ADDRESS, 1)
            if selected not in range(7):
                raise HomeAssistantError(f"Wanas: invalid schedule day {selected}")
            try:
                yield
            except (Exception, asyncio.CancelledError):
                try:
                    await self._write_locked(SCHEDULE_DAY_ADDRESS, selected)
                except HomeAssistantError as restore_error:
                    _LOGGER.warning("Wanas: could not restore the schedule day: %s", restore_error)
                raise
            else:
                await self._write_locked(SCHEDULE_DAY_ADDRESS, selected)

    async def async_read_week(self) -> dict[int, list[int]]:
        """Read the weekly program for every day, then put the day selector back.

        Registers 10-23 only show the day register 8 points at, so reading the week
        means stepping 8 through 0-6. The bus lock is held throughout: a poll or a
        write landing in between would see, or change, the wrong day.
        """
        week: dict[int, list[int]] = {}
        async with self._schedule_bus():
            for day in range(7):
                await self._write_locked(SCHEDULE_DAY_ADDRESS, day)
                week[day] = await self._read_locked(
                    SCHEDULE_FIRST_ADDRESS, SCHEDULE_REGISTER_COUNT
                )
        return week

    async def async_write_schedule(self, days: list[int], values: dict[int, int]) -> None:
        """Write program registers (10-23) for the given days, restoring the selector."""
        if self.week_unsupported:
            raise HomeAssistantError(
                "Wanas: weekly schedule is not supported by this controller"
            )
        try:
            async with self._schedule_bus():
                for day in days:
                    await self._write_locked(SCHEDULE_DAY_ADDRESS, day)
                    for address, value in values.items():
                        await self._write_locked(address, value)
        except UnsupportedRegister:
            self.week_unsupported = True
            self.week = None
            _LOGGER.warning(
                "Wanas: weekly schedule not supported by this controller; "
                "skipping further week reads"
            )
            self.async_update_listeners()
            raise
        except (HomeAssistantError, asyncio.CancelledError):
            self.week = None  # The device may have accepted only part of this edit.
            self.async_update_listeners()
            raise
        if self.week is not None:
            for day in days:
                program = list(self.week.get(day, [0] * SCHEDULE_REGISTER_COUNT))
                for address, value in values.items():
                    program[address - SCHEDULE_FIRST_ADDRESS] = value
                self.week[day] = program
        await self.async_request_refresh()

    async def async_sync_clock_if_drifted(self, threshold_seconds: int = 60) -> bool:
        """Read registers 50/51; write HA local time when |drift| exceeds threshold.

        Holds the bus lock for the whole check-and-correct so a week read cannot
        interleave. Returns True when a correction was written.
        """
        async with self._bus:
            date_value, time_value = await self._read_locked(CLOCK_DATE_ADDRESS, 2)
            now = dt_util.now()
            controller = decode_clock(date_value, time_value, now.tzinfo)
            if controller is None:
                return False
            drift = abs((now.replace(second=0, microsecond=0) - controller).total_seconds())
            if drift <= threshold_seconds:
                return False
            new_date, new_time = encode_clock(now)
            await self._write_locked(CLOCK_DATE_ADDRESS, new_date)
            await self._write_locked(CLOCK_TIME_ADDRESS, new_time)

        if self.data is not None:
            self.async_set_updated_data(
                {**self.data, CLOCK_DATE_ADDRESS: new_date, CLOCK_TIME_ADDRESS: new_time}
            )
        await self.async_request_refresh()
        return True

    async def async_close(self) -> None:
        """Close the Modbus client connection."""
        async with self._bus:
            self._drop_client()

    @staticmethod
    def get_sensor_value(
        data: dict[int, int], address: int, data_type: RegisterDataType, scale: float | None
    ) -> float | int | None:
        """Parse a register value with type and scale handling."""
        raw = data.get(address)
        if raw is None:
            return None

        if data_type == RegisterDataType.INT16:
            raw = ctypes.c_int16(raw).value

        if scale is not None:
            return round(raw * scale, 1)

        return raw
