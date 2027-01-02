"""Plugwise Circle+ node."""

from __future__ import annotations

from asyncio import Lock
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
import logging

from ..api import NodeEvent, NodeFeature, NodeType
from ..connection import StickController
from ..constants import MAX_TIME_DRIFT
from ..exceptions import MessageError, StickError
from ..messages.requests import (
    CirclePlusAllowJoiningRequest,
    CirclePlusRealTimeClockGetRequest,
    CirclePlusRealTimeClockSetRequest,
    CirclePlusTimeBroadcastIntervalRequest,
)
from ..messages.responses import NodeResponseType
from .circle import PlugwiseCircle
from .helpers import raise_not_loaded
from .helpers.firmware import CIRCLE_PLUS_FIRMWARE_SUPPORT

_LOGGER = logging.getLogger(__name__)

TIME_BROADCAST_INTERVAL = 60

FEATURES_CIRCLE_PLUS = (
    NodeFeature.RELAY,
    NodeFeature.RELAY_INIT,
    NodeFeature.RELAY_LOCK,
    NodeFeature.SCHEDULE_CONTROL,
    NodeFeature.ENERGY,
    NodeFeature.POWER,
    NodeFeature.CIRCLE,
    NodeFeature.CIRCLEPLUS,
)


class PlugwiseCirclePlus(PlugwiseCircle):
    """Plugwise Circle+ node."""

    def __init__(
        self,
        mac: str,
        node_type: NodeType,
        controller: StickController,
        loaded_callback: Callable[[NodeEvent, str], Awaitable[None]],
    ) -> None:
        """Initialize the Circle+ node."""
        super().__init__(mac, node_type, controller, loaded_callback)
        self._load_lock = Lock()

    async def load(self) -> bool:
        """Load and activate Circle+ node features."""
        async with self.defer_feature_updates(), self._load_lock:
            if self._loaded:
                return True
            if not await self._load():
                return False
        # Notify outside the lock, so subscribers can call load() without deadlocking
        await self._loaded_callback(NodeEvent.LOADED, self.mac)
        return True

    async def _load(self) -> bool:
        """Load the node while holding the load lock."""
        cache_loaded = False
        if self._cache_enabled:
            _LOGGER.debug("Loading Circle+ node %s from cache", self._mac_in_str)
            cache_loaded = await self._load_from_cache()
        if not cache_loaded:
            _LOGGER.debug("Retrieving info for Circle+ node %s", self._mac_in_str)

            # Check if node is online
            if (
                not self._available
                and not await self.is_online()
                or await self.node_info_update() is None
            ):
                _LOGGER.warning(
                    "Failed to load Circle+ node %s because it is not online or not responding",
                    self._mac_in_str,
                )
                return False

        self._loaded = True
        initialized = False
        try:
            self._setup_protocol(CIRCLE_PLUS_FIRMWARE_SUPPORT, FEATURES_CIRCLE_PLUS)
            initialized = await self._try_initialize()
            if not initialized:
                return False
        finally:
            if not initialized:
                self._loaded = False

        return True

    async def initialize(self) -> bool:
        """Initialize node."""
        if not await super().initialize():
            return False
        await self._set_time_broadcast_interval()
        return True

    async def _set_time_broadcast_interval(self) -> None:
        """Enable the time broadcast of the Circle+, as Plugwise Source does."""
        request = CirclePlusTimeBroadcastIntervalRequest(
            self._send, self._mac_in_bytes, TIME_BROADCAST_INTERVAL, True
        )
        try:
            response = await request.send()
        except (MessageError, StickError) as err:
            _LOGGER.debug("Time broadcast interval request failed: %s", err)
            response = None
        if (
            response is None
            or response.ack_id != NodeResponseType.TIME_BROADCAST_INTERVAL_ACCEPTED
        ):
            _LOGGER.warning(
                "Failed to set the time broadcast interval of %s", self._mac_in_str
            )

    async def clock_synchronize(self) -> bool:
        """Synchronize realtime clock. Returns true if successful."""
        request = CirclePlusRealTimeClockGetRequest(self._send, self._mac_in_bytes)
        if (response := await request.send()) is None:
            _LOGGER.warning(
                "No response for clock_synchronize() for %s", self._mac_in_str
            )
            await self._available_update_state(False)
            return False
        await self._available_update_state(True, response.timestamp)

        dt_now = datetime.now(tz=UTC)
        dt_now_date = dt_now.replace(hour=0, minute=0, second=0, microsecond=0)
        response_date = datetime(
            response.date.value.year,
            response.date.value.month,
            response.date.value.day,
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
            tzinfo=UTC,
        )
        if dt_now_date != response_date:
            _LOGGER.info(
                "Sync clock of node %s because time has drifted %s days",
                self._mac_in_str,
                int(abs((dt_now_date - response_date).days)),
            )
            return await self._send_clock_set_req()

        circle_plus_timestamp: datetime = dt_now.replace(
            hour=response.time.value.hour,
            minute=response.time.value.minute,
            second=response.time.value.second,
            microsecond=0,
            tzinfo=UTC,
        )
        clock_offset = response.timestamp.replace(microsecond=0) - circle_plus_timestamp
        if abs(clock_offset.total_seconds()) < MAX_TIME_DRIFT:
            return True

        _LOGGER.info(
            "Sync clock of node %s because time drifted %s seconds",
            self._mac_in_str,
            int(abs(clock_offset.total_seconds())),
        )
        return await self._send_clock_set_req()

    async def _send_clock_set_req(self) -> bool:
        """Send CirclePlusRealTimeClockSetRequest."""
        set_request = CirclePlusRealTimeClockSetRequest(
            self._send, self._mac_in_bytes, datetime.now(tz=UTC)
        )
        if (node_response := await set_request.send()) is not None:
            return node_response.ack_id == NodeResponseType.REAL_TIME_CLOCK_ACCEPTED
        _LOGGER.warning("Failed to sync the clock of %s", self.name)
        return False

    @raise_not_loaded
    async def enable_auto_join(self) -> bool:
        """Enable auto-join on the Circle+.

        Returns:
           bool: True if the request was acknowledged, False otherwise.

        """
        _LOGGER.info("Enabling auto-join for CirclePlus")
        request = CirclePlusAllowJoiningRequest(self._send, True)
        if (response := await request.send()) is None:
            return False
        if response.ack_id is None:
            return False

        # JOIN_ACCEPTED is the ACK for enable=True
        return NodeResponseType(response.ack_id) == NodeResponseType.JOIN_ACCEPTED
