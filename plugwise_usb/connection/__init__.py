"""Manage the connection and communication flow through the USB-Stick."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
import logging
from typing import Any

from ..api import StickEvent
from ..constants import MAX_RETRIES, NODE_TIME_OUT, UTF8
from ..exceptions import MessageError, NodeError, StickError
from ..helpers.util import validate_mac, version_to_model
from ..messages.requests import (
    CirclePlusConnectRequest,
    NodeInfoRequest,
    NodePingRequest,
    PlugwiseRequest,
    StickInitRequest,
    StickNetworkInfoRequest,
)
from ..messages.responses import (
    NodeInfoResponse,
    NodePingResponse,
    NodeSpecificResponse,
    PlugwiseResponse,
    StickInitResponse,
    StickInitShortResponse,
)
from .manager import StickConnectionManager
from .queue import StickQueue

_LOGGER = logging.getLogger(__name__)
PAIR_PLUS_NETWORK_INFO_DELAY = 35
PAIR_PLUS_INIT_DELAY = 5
PAIR_PLUS_REJOIN_DELAY = 15
PAIR_PLUS_FINAL_DELAY = 5


class StickController:
    """Manage the connection and communication towards USB-Stick."""

    def __init__(self) -> None:
        """Initialize Stick controller."""
        self._manager = StickConnectionManager()
        self._queue = StickQueue()
        self._unsubscribe_stick_event: Callable[[], None] | None = None
        self._init_sequence_id: bytes | None = None
        self._is_initialized = False
        self._fw_stick: str | None = None
        self._hw_stick: str | None = None
        self._mac_stick: str | None = None
        self._mac_nc: str | None = None
        self._network_id: int | None = None
        self._network_online = False
        self.stick_name: str | None = None

    @property
    def is_initialized(self) -> bool:
        """Returns True if UBS-Stick connection is active and initialized."""
        if not self._manager.is_connected:
            return False
        return self._is_initialized

    @property
    def is_connected(self) -> bool:
        """Return connection state from connection manager."""
        return self._manager.is_connected

    @property
    def firmware_stick(self) -> str | None:
        """Firmware version of the Stick."""
        return self._fw_stick

    @property
    def hardware_stick(self) -> str | None:
        """Hardware version of the Stick."""
        return self._hw_stick

    @property
    def mac_stick(self) -> str | None:
        """MAC address of USB-Stick."""
        return self._mac_stick

    @property
    def mac_coordinator(self) -> str | None:
        """Return MAC address of the Zigbee network coordinator (Circle+)."""
        return self._mac_nc

    @property
    def network_id(self) -> int | None:
        """Returns the Zigbee network ID."""
        return self._network_id

    @property
    def network_online(self) -> bool:
        """Return the network state.

        The ZigBee network is online when the Stick is connected and a
        StickInitResponse indicates that the ZigBee network is online.
        """
        if not self._manager.is_connected:
            raise StickError(
                "Network status not available. Connect and initialize USB-Stick first."
            )
        return self._network_online

    async def connect_to_stick(self, serial_path: str) -> None:
        """Connect to USB stick."""
        if self._manager.is_connected:
            raise StickError("Already connected")
        await self._manager.setup_connection_to_stick(serial_path)
        if self._unsubscribe_stick_event is None:
            self._unsubscribe_stick_event = self._manager.subscribe_to_stick_events(
                self._handle_stick_event,
                (StickEvent.CONNECTED, StickEvent.DISCONNECTED),
            )
        self._queue.start(self._manager)

    def subscribe_to_stick_events(
        self,
        stick_event_callback: Callable[[StickEvent], Awaitable[None]],
        events: tuple[StickEvent, ...],
    ) -> Callable[[], None]:
        """Subscribe callback when specified StickEvent occurs.

        Returns the function to be called to unsubscribe later.
        """
        if self._manager is None:
            raise StickError("Connect to stick before subscribing to events")
        return self._manager.subscribe_to_stick_events(
            stick_event_callback,
            events,
        )

    async def subscribe_to_messages(
        self,
        node_response_callback: Callable[[PlugwiseResponse], Coroutine[Any, Any, bool]],
        mac: bytes | None = None,
        message_ids: tuple[bytes] | None = None,
        seq_id: bytes | None = None,
    ) -> Callable[[], None]:
        """Subscribe a awaitable callback to be called when a specific message is received.

        Returns function to unsubscribe.
        """
        return await self._manager.subscribe_to_messages(
            node_response_callback, mac, message_ids, seq_id
        )

    async def _handle_stick_event(self, event: StickEvent) -> None:
        """Handle stick event."""
        if event == StickEvent.CONNECTED:
            if not self._queue.is_running:
                self._queue.start(self._manager)
                await self.initialize_stick()
        elif event == StickEvent.DISCONNECTED and self._queue.is_running:
            await self._queue.stop()

    async def initialize_stick(self, node_info=True) -> None:
        """Initialize connection to the USB-stick."""
        if not self._manager.is_connected:
            raise StickError(
                "Cannot initialize USB-stick, connected to USB-stick first"
            )
        if not self._queue.is_running:
            raise StickError("Cannot initialize, queue manager not running")

        try:
            request = StickInitRequest(self.send)
            init_response: (
                StickInitResponse | StickInitShortResponse | None
            ) = await request.send()
        except StickError as err:
            raise StickError(
                "No response from USB-Stick to initialization request."
                + " Validate USB-stick is connected to port "
                + f"' {self._manager.serial_path}'"
            ) from err
        if init_response is None:
            raise StickError(
                "No response from USB-Stick to initialization request."
                + " Validate USB-stick is connected to port "
                + f"' {self._manager.serial_path}'"
            )
        self._mac_stick = init_response.mac_decoded
        self.stick_name = f"Stick {self._mac_stick[-5:]}"
        self._network_online = init_response.network_online
        if self._network_online:
            # Replace first 2 characters by 00 for mac of circle+ node
            self._mac_nc = init_response.mac_network_controller
            self._network_id = init_response.network_id

        self._is_initialized = True

        if not node_info:
            return

        # Collect Stick NodeInfo
        node_info, _ = await self.get_node_details(self._mac_stick, ping_first=False)
        if node_info is not None:
            self._fw_stick = node_info.firmware  # type: ignore
            hardware, _ = version_to_model(node_info.hardware)
            self._hw_stick = hardware

    async def pair_plus_device(self, mac: str) -> bool:
        """Pair Plus-device to Plugwise Stick.

        The pairing process should look like:
        - Repeat sending StickNetworkInfoRequest (0001), wait for responses, initially only StickNetworkInfoResponse (0003). Then send a StickInitRequest (000A), response is initially a StickInitShortResponse.
          The time between sending the individual StickNetworkInfoRequests must be 35 seconds.
          Keep repeating unit a NodeSpecificResponse (0002) is receiced to a StickInitRequest.
          Always send a StickInitRequest following the reception of a StickNetworkInfoResponse.
        - Then, 5 seconds after the StickInitShortResponse, send the first CirclePlusConnectRequest with bitfield 0001. The responses will be a CirclePlusConnectResponse, the Stick will send a NodeRejoinResponse which can be ignored.
        - 15 seconds after receiving the CirclePlusConnectResponse, send a single StickNetworkInfoRequest. Wait for the NodeSpecificResponse and StickNetworkInfoResponse to arrive, then send a StickInitRequest, the answer should be a StickInitShortResponse.
        - Next, 5 seconds after this last StickInitShortResponse, send the second CirclePlusConnectRequest now with bitfield set to 0101. The responses will be again the Stick NodeRejoinResponse and CirclePlusConnectResponse.
        - 5 seconds after receiving the CirclePlusConnectResponse, send a single StickInitRequest. The response should now be the StickInitResponse indicating that the pairing has succeeded.

        After this process has finished, a Node discovery can be executed.
        """
        _LOGGER.debug("Pair Plus-device with mac: %s", mac)
        if not validate_mac(mac):
            raise NodeError(f"Pairing failed: MAC {mac} invalid")

        await self._initialize_plus_pairing()
        _LOGGER.debug(
            "Waiting %s seconds before the initial Plus-device connection",
            PAIR_PLUS_INIT_DELAY,
        )
        await asyncio.sleep(PAIR_PLUS_INIT_DELAY)
        await self._send_plus_connect_request(
            mac,
            b"0001",
            "Pairing failed, CirclePlusConnectResponse is None",
        )

        _LOGGER.debug(
            "Waiting %s seconds for the Plus-device to rejoin",
            PAIR_PLUS_REJOIN_DELAY,
        )
        await asyncio.sleep(PAIR_PLUS_REJOIN_DELAY)
        await self._refresh_plus_pairing()
        _LOGGER.debug(
            "Waiting %s seconds before the second Plus-device connection",
            PAIR_PLUS_INIT_DELAY,
        )
        await asyncio.sleep(PAIR_PLUS_INIT_DELAY)
        await self._send_plus_connect_request(
            mac,
            b"0101",
            "Pairing failed, second CirclePlusConnectResponse is None",
        )

        _LOGGER.debug(
            "Waiting %s seconds before final Stick initialization",
            PAIR_PLUS_FINAL_DELAY,
        )
        await asyncio.sleep(PAIR_PLUS_FINAL_DELAY)
        await self._confirm_plus_pairing()

        _LOGGER.debug("Pairing Plus-device with mac %s completed", mac)
        return True

    async def _subscribe_to_node_specific_response(
        self,
    ) -> tuple[asyncio.Future[NodeSpecificResponse], Callable[[], None]]:
        node_specific_future: asyncio.Future[NodeSpecificResponse] = (
            asyncio.get_running_loop().create_future()
        )

        async def receive_response(
            response: PlugwiseResponse,
        ) -> bool:
            if isinstance(response, NodeSpecificResponse):
                _LOGGER.debug("Pairing received NodeSpecificResponse")
                if not node_specific_future.done():
                    node_specific_future.set_result(response)
                return True
            return False

        unsubscribe_node_specific = await self.subscribe_to_messages(
            receive_response,
            message_ids=(b"0003",),
        )
        return node_specific_future, unsubscribe_node_specific

    async def _initialize_plus_pairing(self) -> None:
        node_specific_future, unsubscribe = (
            await self._subscribe_to_node_specific_response()
        )
        try:
            short_init_response = None
            loop = asyncio.get_running_loop()
            last_sent_at: float | None = None
            for attempt in range(MAX_RETRIES):
                if last_sent_at is not None:
                    remaining_delay = PAIR_PLUS_NETWORK_INFO_DELAY - (
                        loop.time() - last_sent_at
                    )
                    if remaining_delay > 0:
                        _LOGGER.debug(
                            "Waiting %.1f seconds before StickNetworkInfoRequest "
                            "retry %s",
                            remaining_delay,
                            attempt + 1,
                        )
                        await asyncio.sleep(remaining_delay)
                _LOGGER.debug(
                    "Pairing initialization attempt %s of %s",
                    attempt + 1,
                    MAX_RETRIES,
                )
                try:
                    info_request = StickNetworkInfoRequest(self.send)
                    info_response = await info_request.send()
                    last_sent_at = info_request.last_sent_at
                    if info_response is None:
                        _LOGGER.debug(
                            "Pairing received no StickNetworkInfoResponse "
                            "on attempt %s",
                            attempt + 1,
                        )
                        continue
                    _LOGGER.debug(
                        "Pairing received StickNetworkInfoResponse; "
                        "sending StickInitRequest"
                    )
                    init_request = StickInitRequest(self.send)
                    init_response = await init_request.send()
                except MessageError as exc:
                    raise NodeError(f"Pairing failed: {exc}") from exc

                _LOGGER.debug(
                    "Pairing received %s for StickInitRequest",
                    type(init_response).__name__
                    if init_response is not None
                    else "no response",
                )
                if type(init_response) is StickInitShortResponse:
                    short_init_response = init_response
                # Some Stick implementations return the full initialization
                # response immediately instead of a separate node event.
                if isinstance(init_response, StickInitResponse):
                    short_init_response = init_response
                    break
                if node_specific_future.done():
                    break
            else:
                raise NodeError(
                    "Pairing failed, NodeSpecificResponse was not received"
                ) from None
            if not isinstance(short_init_response, StickInitShortResponse):
                raise NodeError(
                    "Pairing failed, StickInitShortResponse was not received"
                ) from None
        finally:
            unsubscribe()

    async def _refresh_plus_pairing(self) -> None:
        node_specific_future, unsubscribe = (
            await self._subscribe_to_node_specific_response()
        )
        try:
            _LOGGER.debug(
                "Pairing refreshing network information after first "
                "CirclePlusConnectRequest"
            )
            try:
                info_request = StickNetworkInfoRequest(self.send)
                info_response = await info_request.send()
            except MessageError as exc:
                raise NodeError(f"Pairing failed: {exc}") from exc
            if info_response is None:
                raise NodeError(
                    "Pairing failed, StickNetworkInfoResponse is None"
                ) from None

            try:
                _LOGGER.debug("Pairing waiting for NodeSpecificResponse")
                await asyncio.wait_for(
                    node_specific_future,
                    timeout=NODE_TIME_OUT,
                )
            except TimeoutError as exc:
                raise NodeError(
                    "Pairing failed, NodeSpecificResponse was not received "
                    "after network refresh"
                ) from exc
            try:
                _LOGGER.debug(
                    "Pairing sending StickInitRequest after network refresh"
                )
                init_request = StickInitRequest(self.send)
                await init_request.send()
            except MessageError as exc:
                raise NodeError(f"Pairing failed: {exc}") from exc
        finally:
            unsubscribe()

    async def _send_plus_connect_request(
        self, mac: str, special_id: bytes, missing_response_error: str
    ) -> None:
        _LOGGER.debug(
            "Pairing sending CirclePlusConnectRequest with bitfield %s",
            special_id.decode(UTF8),
        )
        try:
            request = CirclePlusConnectRequest(
                self.send, bytes(mac, UTF8), special_id
            )
            response = await request.send()
        except MessageError as exc:
            raise NodeError(f"Pairing failed: {exc}") from exc
        if response is None:
            raise NodeError(missing_response_error) from None
        _LOGGER.debug(
            "Pairing CirclePlusConnectResponse: existing=%s allowed=%s",
            response.existing.value,
            response.allowed.value,
        )
        if response.allowed.value != 1:
            raise NodeError("Pairing failed, not allowed")

    async def _confirm_plus_pairing(self) -> None:
        _LOGGER.debug("Pairing sending final StickInitRequest")
        try:
            init_request = StickInitRequest(self.send)
            init_response = await init_request.send()
        except MessageError as exc:
            raise NodeError(f"Pairing failed: {exc}") from exc
        if not isinstance(init_response, StickInitResponse):
            raise NodeError(
                "Pairing failed, Stick did not return a full initialization response"
            ) from None
        _LOGGER.debug("Pairing confirmed by StickInitResponse")

    async def get_node_details(
        self, mac: str, ping_first: bool
    ) -> tuple[NodeInfoResponse | None, NodePingResponse | None]:
        """Collect NodeInfo data from the Stick."""
        ping_response: NodePingResponse | None = None
        if ping_first:
            # Define ping request with one retry
            ping_request = NodePingRequest(self.send, bytes(mac, UTF8), retries=1)
            try:
                ping_response = await ping_request.send()
            except StickError:
                return (None, None)
            if ping_response is None:
                return (None, None)

        info_request = NodeInfoRequest(self.send, bytes(mac, UTF8), retries=1)
        try:
            info_response = await info_request.send()
        except StickError:
            return (None, None)
        return (info_response, ping_response)

    async def send(
        self,
        request: PlugwiseRequest,
        suppress_node_errors=True,
    ) -> PlugwiseResponse | None:
        """Submit request to queue and return response."""
        if not suppress_node_errors:
            return await self._queue.submit(request)
        try:
            return await self._queue.submit(request)
        except NodeError, StickError:
            return None

    def _reset_states(self) -> None:
        """Reset internal connection information."""
        self._mac_stick = None
        self._mac_nc = None
        self._network_id = None
        self._network_online = False

    async def disconnect_from_stick(self) -> None:
        """Disconnect from USB-Stick."""
        if self._unsubscribe_stick_event is not None:
            self._unsubscribe_stick_event()
            self._unsubscribe_stick_event = None
        if self._queue.is_running:
            await self._queue.stop()
        await self._manager.disconnect_from_stick()
