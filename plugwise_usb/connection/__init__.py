"""Manage the connection and communication flow through the USB-Stick."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
import logging
from typing import Any

from ..api import StickEvent
from ..constants import NODE_TIME_OUT, UTF8
from ..exceptions import MessageError, NodeError, StickError
from ..helpers.util import validate_mac, version_to_model
from ..messages.requests import (
    CircleClockSetRequest,
    CirclePlusConnectRequest,
    NodeInfoRequest,
    NodePingRequest,
    PlugwiseRequest,
    StickInitRequest,
    StickNetworkInfoPairingRequest,
    StickNetworkInfoRequest,
)
from ..messages.responses import (
    NodeInfoResponse,
    NodePingResponse,
    NodeResponseType,
    NodeSpecificResponse,
    PlugwiseResponse,
    StickInitResponse,
    StickInitShortResponse,
    StickNetworkInfoResponse,
)
from .manager import StickConnectionManager
from .queue import StickQueue

_LOGGER = logging.getLogger(__name__)
PAIR_PLUS_MAX_ATTEMPTS = 5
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
        self._fw_stick: datetime | None = None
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
    def firmware_stick(self) -> datetime | None:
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

    async def initialize_stick(self, node_info: bool = True) -> None:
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
        else:
            self._forget_network()

        self._is_initialized = True

        if not node_info:
            return

        # Collect Stick NodeInfo
        node_info_response, _ = await self.get_node_details(
            self._mac_stick, ping_first=False
        )
        if node_info_response is not None:
            self._fw_stick = node_info_response.firmware
            stick_hardware, _model_info = version_to_model(node_info_response.hardware)
            self._hw_stick = stick_hardware

    async def pair_plus_device(self, mac: str) -> bool:
        """Pair Plus-device to Plugwise Stick.

        The pairing process should look like:
        - Send a StickNetworkInfoRequest (0001), wait for the corresponding NodeSpecificResponse (0003). Then send a StickInitRequest (000A), the response is a StickInitShortResponse.
          Repeat sending these two requests in order, at most 5 times, with 35 seconds between the StickNetworkInfoRequests, until also a StickNetworkInfoResponse (0002) is received before the NodeSpecificResponse.
          The StickNetworkInfoResponse indicates that the pairing sequence can continue, once the StickInitShortResponse is received after sending the last StickInitRequest, with the first CirclePlusConnectRequest.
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
        request: PlugwiseRequest | None = None,
    ) -> tuple[asyncio.Future[NodeSpecificResponse], Callable[[], None]]:
        node_specific_future: asyncio.Future[NodeSpecificResponse] = (
            asyncio.get_running_loop().create_future()
        )

        async def receive_response(  # NOSONAR - subscribers must be awaitable
            response: PlugwiseResponse,
        ) -> bool:
            if isinstance(response, NodeSpecificResponse) and (
                request is None
                or (request.seq_id is not None and response.seq_id == request.seq_id)
            ):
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
        """Repeat 0001 and 000A until 0002 precedes the corresponding 0003."""
        loop = asyncio.get_running_loop()
        last_sent_at: float | None = None
        missing_response = "StickNetworkInfoResponse"
        for attempt in range(PAIR_PLUS_MAX_ATTEMPTS):
            if last_sent_at is not None:
                remaining_delay = PAIR_PLUS_NETWORK_INFO_DELAY - (
                    loop.time() - last_sent_at
                )
                if remaining_delay > 0:
                    _LOGGER.debug(
                        "Waiting %.1f seconds before StickNetworkInfoRequest attempt %s",
                        remaining_delay,
                        attempt + 1,
                    )
                    await asyncio.sleep(remaining_delay)
            _LOGGER.debug(
                "Pairing initialization attempt %s of %s",
                attempt + 1,
                PAIR_PLUS_MAX_ATTEMPTS,
            )
            (
                first_response,
                received_node_specific,
                init_response,
                last_sent_at,
            ) = await self._network_info_init_round()

            if not received_node_specific:
                missing_response = "NodeSpecificResponse"
            elif not isinstance(first_response, StickNetworkInfoResponse):
                missing_response = (
                    "StickNetworkInfoResponse before NodeSpecificResponse"
                )
            elif type(init_response) is not StickInitShortResponse:
                missing_response = "StickInitShortResponse"
            else:
                return

        raise NodeError(f"Pairing failed, {missing_response} was not received")

    async def _network_info_init_round(
        self,
    ) -> tuple[
        StickNetworkInfoResponse | NodeSpecificResponse | None,
        bool,
        StickInitResponse | StickInitShortResponse | None,
        float | None,
    ]:
        """Send 0001, wait for the matching 0003 and send 000A.

        Returns the first reply to 0001, whether the 0003 was received,
        the reply to 000A and the time the 0001 was sent.
        """
        info_request = StickNetworkInfoPairingRequest(self.send)
        (
            node_specific_future,
            unsubscribe,
        ) = await self._subscribe_to_node_specific_response(info_request)
        try:
            first_response = await info_request.send_pairing()
            received_node_specific = False
            if first_response is not None:
                try:
                    await asyncio.wait_for(node_specific_future, NODE_TIME_OUT)
                    received_node_specific = True
                except TimeoutError:
                    pass
            init_response = await StickInitRequest(self.send).send()
        except MessageError as exc:
            raise NodeError(f"Pairing failed: {exc}") from exc
        finally:
            unsubscribe()
        return (
            first_response,
            received_node_specific,
            init_response,
            info_request.last_sent_at,
        )

    async def unpair_stick(self) -> None:
        """Repeat 0001 and 000A until the Stick reports the network offline.

        This only resets the Stick, the Plus-device must be reset manually.
        """
        loop = asyncio.get_running_loop()
        last_sent_at: float | None = None
        for attempt in range(PAIR_PLUS_MAX_ATTEMPTS):
            if last_sent_at is not None:
                remaining_delay = PAIR_PLUS_NETWORK_INFO_DELAY - (
                    loop.time() - last_sent_at
                )
                if remaining_delay > 0:
                    await asyncio.sleep(remaining_delay)
            _LOGGER.debug(
                "Unpairing attempt %s of %s", attempt + 1, PAIR_PLUS_MAX_ATTEMPTS
            )
            _, _, init_response, last_sent_at = await self._network_info_init_round()
            if init_response is not None and not init_response.network_online:
                self._forget_network()
                return

        raise NodeError("Unpairing failed, the Stick still reports a network")

    def _forget_network(self) -> None:
        self._network_online = False
        self._mac_nc = None
        self._network_id = None

    async def set_plus_device_clock(self, mac: str) -> bool:
        """Set the internal clock of a newly paired Plus-device."""
        request = CircleClockSetRequest(
            self.send,
            bytes(mac, UTF8),
            datetime.now(tz=UTC),
            2.0,
            iso_weekday=True,
        )
        try:
            response = await request.send()
        except (MessageError, StickError) as exc:
            _LOGGER.debug("CircleClockSetRequest failed: %s", exc)
            return False
        return (
            response is not None and response.ack_id == NodeResponseType.CLOCK_ACCEPTED
        )

    async def _refresh_plus_pairing(self) -> None:
        info_request = StickNetworkInfoRequest(self.send)
        (
            node_specific_future,
            unsubscribe,
        ) = await self._subscribe_to_node_specific_response(info_request)
        try:
            _LOGGER.debug(
                "Pairing refreshing network information after first "
                "CirclePlusConnectRequest"
            )
            try:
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
                _LOGGER.debug("Pairing sending StickInitRequest after network refresh")
                init_request = StickInitRequest(self.send)
                init_response = await init_request.send()
            except MessageError as exc:
                raise NodeError(f"Pairing failed: {exc}") from exc
            if type(init_response) is not StickInitShortResponse:
                raise NodeError(
                    "Pairing failed, StickInitShortResponse was not received "
                    "after network refresh"
                )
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
            request = CirclePlusConnectRequest(self.send, bytes(mac, UTF8), special_id)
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
        if (
            not isinstance(init_response, StickInitResponse)
            or not init_response.network_online
        ):
            raise NodeError(
                "Pairing failed, Stick did not confirm an online network"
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
        suppress_node_errors: bool = True,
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
