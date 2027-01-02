"""Test pairing plus-device to plugwise USB Stick."""

import asyncio
from collections.abc import Callable, Coroutine, Mapping
import datetime as dt
import importlib
import logging
import random
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import plugwise_usb.connection.receiver as pw_receiver
import plugwise_usb.connection.sender as pw_sender
import plugwise_usb.messages.requests as pw_requests
import plugwise_usb.messages.responses as pw_responses
import pytest

import aiofiles
from aiofiles.threadpool.binary import AsyncBufferedIOBase
import crcmod

crc_fun = crcmod.mkCrcFun(0x11021, rev=False, initCrc=0x0000, xorOut=0x0000)

pw_stick = importlib.import_module("plugwise_usb")
pw_api = importlib.import_module("plugwise_usb.api")
pw_exceptions = importlib.import_module("plugwise_usb.exceptions")
pw_connection = importlib.import_module("plugwise_usb.connection")
pw_connection_manager = importlib.import_module("plugwise_usb.connection.manager")
pw_constants = importlib.import_module("plugwise_usb.constants")
pw_helpers_cache = importlib.import_module("plugwise_usb.helpers.cache")
pw_network_cache = importlib.import_module("plugwise_usb.network.cache")
pw_node_cache = importlib.import_module("plugwise_usb.nodes.helpers.cache")
pw_util = importlib.import_module("plugwise_usb.helpers.util")
pw_msg_properties = importlib.import_module("plugwise_usb.messages.properties")
pw_node = importlib.import_module("plugwise_usb.nodes.node")
pw_circle = importlib.import_module("plugwise_usb.nodes.circle")
pw_sed = importlib.import_module("plugwise_usb.nodes.sed")
pw_scan = importlib.import_module("plugwise_usb.nodes.scan")
pw_sense = importlib.import_module("plugwise_usb.nodes.sense")
pw_switch = importlib.import_module("plugwise_usb.nodes.switch")
pw_energy_counter = importlib.import_module("plugwise_usb.nodes.helpers.counter")
pw_energy_calibration = importlib.import_module("plugwise_usb.nodes.helpers")
pw_energy_pulses = importlib.import_module("plugwise_usb.nodes.helpers.pulses")

_LOGGER = logging.getLogger(__name__)
_LOGGER.setLevel(logging.DEBUG)

RESPONSE_MESSAGES = {
    b"\x05\x05\x03\x030001CAAB\r\n": (
        "Stick network info request",
        b"000000C1",  # Success ack
        b"0002"  # response msg_id
        + b"0F"  # channel
        + b"FFFFFFFFFFFFFFFF"
        + b"FF98765432101234"  # 06 + plus-device mac
        + b"FFFFFFFFFFFFFFFF"
        + b"FF98765432101234"  # 06 + plus-device mac
        + b"04FF"  # pan_id
        + b"01",  # index
    ),
    b"\x05\x05\x03\x03000AB43C\r\n": (
        "STICK INIT",
        b"000000C1",  # Success ack
        b"0011"  # msg_id
        + b"0123456789012345"  # stick mac
        + b"00"  # unknown1
        + b"01"  # network_is_online
        + b"FF98765432101234"
        + b"04FF"
        + b"FF",
    ),
    b"\x05\x05\x03\x030004000100000000000000000098765432101234C0AF\r\n": (
        "Pair request of plus-device 0098765432101234",
        b"000000C1",  # Success ack
        b"0005"  # response msg_id
        + b"00"  # existing
        + b"01",  # allowed
    ),
    b"\x05\x05\x03\x030004010100000000000000000098765432101234A79A\r\n": (
        "Second pair request of plus-device 0098765432101234",
        b"000000C1",  # Success ack
        b"0005"  # response msg_id
        + b"00"  # existing
        + b"01",  # allowed
    ),
    b"\x05\x05\x03\x0300230123456789012345A0EC\r\n": (
        "Node Info of stick 0123456789012345",
        b"000000C1",  # Success ack
        b"0024"  # msg_id
        + b"0123456789012345"  # mac
        + b"00000000"  # datetime
        + b"00000000"  # log address 0
        + b"00"  # relay
        + b"80"  # hz
        + b"653907008512"  # hw_ver
        + b"4E0843A9"  # fw_ver
        + b"00",  # node_type (Stick)
    ),
}

PARTLY_RESPONSE_MESSAGES = {
    b"\x05\x05\x03\x0300160098765432101234": (
        "Clock set of paired plus-device",
        b"000000C1",  # Success ack
        b"0000" + b"00D7" + b"0098765432101234",  # msg_id, ClockAccepted, mac
    ),
    b"\x05\x05\x03\x0300161111111111111111": (
        "Clock set 1111111111111111",
        b"000000C1",  # Success ack
        b"0000" + b"00D7" + b"1111111111111111",  # msg_id, ClockAccepted, mac
    ),
    b"\x05\x05\x03\x0300162222222222222222": (
        "Clock set 2222222222222222",
        b"000000C1",  # Success ack
        b"0000" + b"00D7" + b"2222222222222222",  # msg_id, ClockAccepted, mac
    ),
    b"\x05\x05\x03\x0300163333333333333333": (
        "Clock set 3333333333333333",
        b"000000C1",  # Success ack
        b"0000" + b"00D7" + b"3333333333333333",  # msg_id, ClockAccepted, mac
    ),
    b"\x05\x05\x03\x0300164444444444444444": (
        "Clock set 4444444444444444",
        b"000000C1",  # Success ack
        b"0000" + b"00D7" + b"4444444444444444",  # msg_id, ClockAccepted, mac
    ),
}

SECOND_RESPONSE_MESSAGES = {
    b"\x05\x05\x03\x03000D55555555555555555E46\r\n": (
        "ping reply for 5555555555555555",
        b"000000C1",  # Success ack
        b"000E"
        + b"5555555555555555"  # mac
        + b"44"  # rssi in
        + b"33"  # rssi out
        + b"0055",  # roundtrip
    )
}


def inc_seq_id(seq_id: bytes | None) -> bytes:
    """Increment sequence id."""
    if seq_id is None:
        return b"0000"
    temp_int = int(seq_id, 16) + 1
    if temp_int >= 65532:
        temp_int = 0
    return f"{temp_int:04X}".encode()


def construct_message(data: bytes, seq_id: bytes = b"0000") -> bytes:
    """Construct plugwise message."""
    body = data[:4] + seq_id + data[4:]
    return bytes(
        pw_constants.MESSAGE_HEADER
        + body
        + bytes(f"{crc_fun(body):04X}", pw_constants.UTF8)
        + pw_constants.MESSAGE_FOOTER
    )


class DummyTransport:
    """Dummy transport class."""

    protocol_data_received: Callable[[bytes], None]

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        test_data: Mapping[bytes, tuple[str, bytes, bytes | None]] | None = None,
    ) -> None:
        """Initialize dummy transport class."""
        self._loop = loop
        self._msg = 0
        self._seq_id = b"1233"
        self._processed: list[bytes] = []
        self._first_response = test_data
        self._second_response = test_data
        if test_data is None:
            self._first_response = RESPONSE_MESSAGES
            self._second_response = SECOND_RESPONSE_MESSAGES
        self.random_extra_byte = 0
        self._closing = False

    def is_closing(self) -> bool:
        """Close connection."""
        return self._closing

    def write(self, data: bytes) -> None:
        """Write data back to system."""
        log = None
        ack = None
        response = None
        if data in self._processed and self._second_response is not None:
            log, ack, response = self._second_response.get(data, (None, None, None))
        if log is None and self._first_response is not None:
            log, ack, response = self._first_response.get(data, (None, None, None))
        if log is None:
            resp = PARTLY_RESPONSE_MESSAGES.get(data[:24])
            if resp is None:
                _LOGGER.debug("No msg response for %s", str(data))
                return
            log, ack, response = resp
        if ack is None:
            _LOGGER.debug("No ack response for %s", str(data))
            return

        self._seq_id = inc_seq_id(self._seq_id)
        if response and self._msg == 0:
            self.message_response_at_once(ack, response, self._seq_id)
            self._processed.append(data)
        else:
            self.message_response(ack, self._seq_id)
            self._processed.append(data)
            if response is None or self._closing:
                return
            self._loop.create_task(self._delayed_response(response, self._seq_id))
        self._msg += 1

    async def _delayed_response(self, data: bytes, seq_id: bytes) -> None:
        delay = random.uniform(0.005, 0.025)
        await asyncio.sleep(delay)
        self.message_response(data, seq_id)

    def message_response(self, data: bytes, seq_id: bytes) -> None:
        """Handle message response."""
        self.random_extra_byte += 1
        if self.random_extra_byte > 25:
            self.protocol_data_received(b"\x83")
            self.random_extra_byte = 0
            self.protocol_data_received(construct_message(data, seq_id) + b"\x83")
        else:
            self.protocol_data_received(construct_message(data, seq_id))

    def message_response_at_once(self, ack: bytes, data: bytes, seq_id: bytes) -> None:
        """Full message."""
        self.random_extra_byte += 1
        if self.random_extra_byte > 25:
            self.protocol_data_received(b"\x83")
            self.random_extra_byte = 0
            self.protocol_data_received(
                construct_message(ack, seq_id)
                + construct_message(data, seq_id)
                + b"\x83"
            )
        else:
            self.protocol_data_received(
                construct_message(ack, seq_id) + construct_message(data, seq_id)
            )

    def close(self) -> None:
        """Close connection."""
        self._closing = True


class MockSerial:
    """Mock serial connection."""

    def __init__(
        self, custom_response: Mapping[bytes, tuple[str, bytes, bytes | None]] | None
    ) -> None:
        """Init mocked serial connection."""
        self.custom_response = custom_response
        self._protocol: pw_receiver.StickReceiver | None = None
        self._transport: DummyTransport | None = None

    def inject_message(self, data: bytes, seq_id: bytes) -> None:
        """Inject message to be received from stick."""
        if self._transport is None:
            return
        self._transport.message_response(data, seq_id)

    def trigger_connection_lost(self) -> None:
        """Trigger connection lost."""
        if self._protocol is None:
            return
        self._protocol.connection_lost()

    async def mock_connection(
        self,
        loop: asyncio.AbstractEventLoop,
        protocol_factory: Callable[[], pw_receiver.StickReceiver],
        **kwargs: dict[str, Any],
    ) -> tuple[DummyTransport, pw_receiver.StickReceiver]:
        """Mock connection with dummy connection."""
        self._protocol = protocol_factory()
        protocol = self._protocol
        assert protocol is not None
        self._transport = DummyTransport(loop, self.custom_response)
        self._transport.protocol_data_received = protocol.data_received
        transport = self._transport
        assert transport is not None
        loop.call_soon_threadsafe(
            lambda: protocol.connection_made(cast(asyncio.BaseTransport, transport))
        )
        return transport, protocol


class MockOsPath:
    """Mock aiofiles.path class."""

    async def exists(self, file_or_path: str) -> bool:  # noqa:  PLR0911
        """Exists folder."""
        test_exists = [
            "mock_folder_that_exists",
            "mock_folder_that_exists/nodetype.cache",
            "mock_folder_that_exists\\nodetype.cache",
            "mock_folder_that_exists/0123456789ABCDEF.cache",
            "mock_folder_that_exists\\0123456789ABCDEF.cache",
            "mock_folder_that_exists\\file_that_exists.ext",
        ]
        if file_or_path in test_exists:
            return True
        return file_or_path == "mock_folder_that_exists/file_that_exists.ext"

    async def mkdir(self, path: str) -> None:
        """Make dir."""
        return


class MockStickController:
    """Mock stick controller."""

    def __init__(self) -> None:
        """Initialize MockStickController."""
        self.send_response: list[pw_responses.PlugwiseResponse] = []

    async def subscribe_to_messages(
        self,
        node_response_callback: Callable[
            [pw_responses.PlugwiseResponse], Coroutine[Any, Any, bool]
        ],
        mac: bytes | None = None,
        message_ids: tuple[bytes] | None = None,
    ) -> Callable[[], None]:
        """Subscribe a awaitable callback to be called when a specific message is received.

        Returns function to unsubscribe.
        """

        def dummy_method() -> None:
            """Fake method."""

        return dummy_method

    def append_response(self, response: pw_responses.PlugwiseResponse) -> None:
        """Add response to queue."""
        self.send_response.append(response)

    def clear_responses(self) -> None:
        """Clear response queue."""
        self.send_response.clear()

    async def send(
        self,
        request: pw_requests.PlugwiseRequest,
        suppress_node_errors: bool = True,
    ) -> pw_responses.PlugwiseResponse | None:
        """Submit request to queue and return response."""
        if self.send_response:
            return self.send_response.pop(0)
        return None


aiofiles.threadpool.wrap.register(MagicMock)(
    lambda *args, **kwargs: AsyncBufferedIOBase(*args, **kwargs)  # noqa: PLW0108 pylint: disable=unnecessary-lambda
)


class TestStick:
    """Test USB Stick."""

    test_node_awake: asyncio.Future[str]
    test_node_loaded: asyncio.Future[str]
    test_node_join: asyncio.Future[str]
    test_connected: asyncio.Future[bool]
    test_disconnected: asyncio.Future[bool]
    test_relay_state_on: asyncio.Future[bool]
    test_relay_state_off: asyncio.Future[bool]
    test_motion_on: asyncio.Future[bool]
    test_motion_off: asyncio.Future[bool]
    test_init_relay_state_off: asyncio.Future[bool]
    test_init_relay_state_on: asyncio.Future[bool]

    async def connected(self, event: pw_api.StickEvent) -> None:  # type: ignore[name-defined]
        """Set connected state helper."""
        if event is pw_api.StickEvent.CONNECTED:
            self.test_connected.set_result(True)
        else:
            self.test_connected.set_exception(BaseException("Incorrect event"))

    async def dummy_fn(self, request: pw_requests.PlugwiseRequest, test: bool) -> None:
        """Callable dummy routine."""
        return

    def test_inc_seq_id_preserves_leading_zero(self) -> None:
        """Test incrementing a sequence ID whose hex value starts with zero."""
        assert inc_seq_id(b"000F") == b"0010"

    @pytest.mark.asyncio
    async def test_pair_plus_invalid_mac(self) -> None:
        """Test pairing rejects an invalid MAC address."""
        controller = pw_connection.StickController()

        with pytest.raises(pw_exceptions.NodeError, match="MAC invalid"):
            await controller.pair_plus_device("invalid")

    @pytest.mark.asyncio
    async def test_pair_plus_request_special_ids(self) -> None:
        """Test both pairing request special identifiers."""

        async def send(
            request: pw_requests.PlugwiseRequest, suppress_node_errors: bool = True
        ) -> pw_responses.PlugwiseResponse | None:
            return None

        first_request = pw_requests.CirclePlusConnectRequest(
            send, b"0098765432101234", b"0001"
        )
        second_request = pw_requests.CirclePlusConnectRequest(
            send, b"0098765432101234", b"0101"
        )

        assert b"00040001" in first_request.serialize()
        assert b"00040101" in second_request.serialize()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("rounds", "succeeds"),
        [
            (["0203"], True),
            (["03", "03", "0203"], True),
            (["0302", "0203"], True),
            (["stale", "0203"], True),
            (["02", "0203"], True),
            (["none", "0203"], True),
            (["full", "0203"], True),
            (["03"] * 4 + ["0203"], True),
            (["03"] * 5, False),
        ],
    )
    async def test_pair_plus_initialization_attempts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rounds: list[str],
        succeeds: bool,
    ) -> None:
        """Require 0002 before the matching 0003 in the same attempt."""
        controller = pw_connection.StickController()
        loop = asyncio.get_running_loop()
        sleep_durations: list[float] = []
        events: list[str] = []
        listeners: list[Callable[[Any], Coroutine[Any, Any, bool]]] = []
        unsubscribed: list[bool] = []

        async def subscribe(
            callback: Callable[[Any], Coroutine[Any, Any, bool]],
            **_kwargs: Any,
        ) -> Callable[[], None]:
            listeners.append(callback)
            unsubscribed.append(False)
            index = len(unsubscribed) - 1

            def unsubscribe() -> None:
                unsubscribed[index] = True

            return unsubscribe

        async def record_sleep(delay: float) -> None:
            sleep_durations.append(delay)

        class StubNetworkInfoRequest:
            def __init__(self, _: Any) -> None:
                self.last_sent_at: float | None = None
                self.seq_id = f"{len(listeners) + 1:04X}".encode()

            async def send_pairing(self) -> Any:
                events.append("0001")
                self.last_sent_at = loop.time()
                scenario = rounds[events.count("0001") - 1]
                if scenario in ("03", "0203", "0302", "stale", "full"):
                    response = pw_responses.NodeSpecificResponse()
                    response.seq_id = b"FFFF" if scenario == "stale" else self.seq_id
                    events.append("0003")
                    await listeners[-1](response)
                if scenario in ("0203", "02", "stale", "full"):
                    return pw_responses.StickNetworkInfoResponse()
                if scenario != "none":
                    return pw_responses.NodeSpecificResponse()
                return None

        class StubStickInitRequest:
            def __init__(self, _: Any) -> None:
                pass

            async def send(self) -> Any:
                events.append("000A")
                if rounds[events.count("000A") - 1] == "full":
                    return pw_responses.StickInitResponse()
                return pw_responses.StickInitShortResponse()

        monkeypatch.setattr(controller, "subscribe_to_messages", subscribe)
        monkeypatch.setattr(
            pw_connection,
            "StickNetworkInfoPairingRequest",
            StubNetworkInfoRequest,
        )
        monkeypatch.setattr(
            pw_connection,
            "StickInitRequest",
            StubStickInitRequest,
        )
        monkeypatch.setattr(pw_connection, "NODE_TIME_OUT", 0.001)
        monkeypatch.setattr(pw_connection.asyncio, "sleep", record_sleep)

        if not succeeds:
            with pytest.raises(
                pw_exceptions.NodeError,
                match="StickNetworkInfoResponse before NodeSpecificResponse",
            ):
                await controller._initialize_plus_pairing()
        else:
            await controller._initialize_plus_pairing()

        assert events.count("0001") == len(rounds)
        assert events.count("000A") == len(rounds)
        assert sleep_durations == pytest.approx([35.0] * (len(rounds) - 1), abs=0.1)
        assert all(unsubscribed)
        for index, event in enumerate(events):
            if event == "000A":
                assert events[index - 1] in ("0001", "0003")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("online_rounds", "succeeds"),
        [([False], True), ([True, None, False], True), ([True] * 5, False)],
    )
    async def test_unpair_stick(
        self,
        monkeypatch: pytest.MonkeyPatch,
        online_rounds: list[bool | None],
        succeeds: bool,
    ) -> None:
        """Repeat until the Stick confirms the network is offline."""
        controller = pw_connection.StickController()
        controller._is_initialized = True  # noqa: SLF001
        controller._network_online = True  # noqa: SLF001
        controller._mac_nc = "000D6F0000138B3F"  # noqa: SLF001
        controller._network_id = 1  # noqa: SLF001
        rounds = iter(online_rounds)

        async def init_round() -> tuple[None, bool, Any, None]:
            online = next(rounds)
            response = None
            if online is not None:
                response = MagicMock(network_online=online)
            return None, False, response, None

        monkeypatch.setattr(controller, "_network_info_init_round", init_round)

        if succeeds:
            await controller.unpair_stick()
        else:
            with pytest.raises(pw_exceptions.NodeError, match="Unpairing failed"):
                await controller.unpair_stick()

        assert controller._network_online is not succeeds  # noqa: SLF001
        assert next(rounds, "done") == "done"
        assert (controller._mac_nc is None) is succeeds  # noqa: SLF001
        assert (controller._network_id is None) is succeeds  # noqa: SLF001

    @pytest.mark.asyncio
    async def test_offline_stick_forgets_coordinator(self) -> None:
        """Do not keep a coordinator when initialization reports offline."""
        controller = pw_connection.StickController()
        controller._manager = MagicMock(is_connected=True)  # noqa: SLF001
        response = MagicMock(
            spec=pw_responses.StickInitShortResponse,
            mac_decoded="000D6F0004B10E75",
            network_online=False,
        )
        controller._queue = MagicMock(  # noqa: SLF001
            is_running=True, submit=AsyncMock(return_value=response)
        )
        controller._mac_nc = "000D6F0000138B3F"  # noqa: SLF001
        controller._network_id = 1  # noqa: SLF001

        await controller.initialize_stick(node_info=False)

        assert controller._mac_nc is None  # noqa: SLF001
        assert controller._network_id is None  # noqa: SLF001

    @pytest.mark.parametrize(
        ("mac", "valid"),
        [
            ("000D6F0000138B3F", True),
            ("000D6F0000138B3", False),
            ("000D6F0000138B3F0", False),
            ("000d6f0000138b3f", False),
            ("000D6F0000138B3F\n", False),
            (None, False),
        ],
    )
    def test_validate_mac(self, mac: str | None, valid: bool) -> None:
        """Accept 16 hexadecimal characters only."""
        assert pw_util.validate_mac(mac) is valid

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("initialized", "online", "discovers"),
        [(True, True, True), (True, False, False), (False, False, False)],
    )
    async def test_setup_skips_offline_network(
        self,
        monkeypatch: pytest.MonkeyPatch,
        initialized: bool,
        online: bool,
        discovers: bool,
    ) -> None:
        """Only discover nodes on an online network."""
        stick = pw_stick.Stick(port="test_port", cache_enabled=False)
        stick._controller = MagicMock(  # noqa: SLF001
            is_initialized=initialized, network_online=online
        )
        monkeypatch.setattr(type(stick), "is_connected", True)
        monkeypatch.setattr(stick, "initialize", AsyncMock())
        monkeypatch.setattr(stick, "start_network", AsyncMock())
        monkeypatch.setattr(stick, "discover_coordinator", AsyncMock())
        discover = AsyncMock()
        load = AsyncMock()
        monkeypatch.setattr(stick, "discover_nodes", discover)
        monkeypatch.setattr(stick, "load_nodes", load)

        await stick.setup()

        assert discover.await_count == load.await_count == int(discovers)

    @pytest.mark.asyncio
    async def test_unpair_replaces_network(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Discard the old network and keep the node event subscriptions."""
        stick = pw_stick.Stick(port="test_port", cache_enabled=False)
        stick._controller = MagicMock(  # noqa: SLF001
            mac_coordinator="000D6F0000138B3F", unpair_stick=AsyncMock()
        )
        old_network = await stick._create_network()  # noqa: SLF001
        unsubscribe = old_network.subscribe_to_node_events(AsyncMock(), ())
        stop = AsyncMock()
        monkeypatch.setattr(old_network, "stop", stop)
        monkeypatch.setattr(old_network, "clear_cache", AsyncMock())

        await stick._discard_network()  # noqa: SLF001
        new_network = await stick._create_network()  # noqa: SLF001

        stop.assert_awaited_once()
        assert new_network is not old_network
        assert unsubscribe in new_network.node_event_subscribers
        unsubscribe()
        assert unsubscribe not in new_network.node_event_subscribers

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("coordinator", "replaced"),
        [
            ("000D6F0000138B3F", False),
            ("0098765432101234", True),
            (None, True),
        ],
    )
    async def test_initialize_replaces_stale_network(
        self,
        monkeypatch: pytest.MonkeyPatch,
        coordinator: str | None,
        replaced: bool,
    ) -> None:
        """Discard the network when the coordinator changes or disappears."""
        stick = pw_stick.Stick(port="test_port", cache_enabled=False)
        stick._controller = MagicMock(  # noqa: SLF001
            mac_coordinator="000D6F0000138B3F", initialize_stick=AsyncMock()
        )
        monkeypatch.setattr(type(stick), "is_connected", True)
        old_network = await stick._create_network()  # noqa: SLF001
        monkeypatch.setattr(old_network, "stop", AsyncMock())
        monkeypatch.setattr(old_network, "clear_cache", AsyncMock())
        stick._controller.mac_coordinator = coordinator  # noqa: SLF001

        assert await stick.initialize() is (coordinator is not None)

        assert (stick._network is not old_network) is replaced  # noqa: SLF001
        assert (stick._network is None) is (coordinator is None)  # noqa: SLF001
        assert old_network.stop.await_count == int(replaced)

    @pytest.mark.asyncio
    async def test_disconnect_after_failed_network_stop(self) -> None:
        """Close the connection even when stopping the network fails."""
        stick = pw_stick.Stick(port="test_port", cache_enabled=False)
        stick._controller = MagicMock(disconnect_from_stick=AsyncMock())  # noqa: SLF001
        stick._network = MagicMock(  # noqa: SLF001
            stop=AsyncMock(side_effect=pw_exceptions.CacheError("disk full"))
        )

        with pytest.raises(pw_exceptions.CacheError):
            await stick.disconnect()

        stick._controller.disconnect_from_stick.assert_awaited_once()  # noqa: SLF001

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ack_id", "expected"),
        [(b"00D7", True), (b"00E7", False), (None, False)],
    )
    async def test_set_plus_device_clock(
        self,
        monkeypatch: pytest.MonkeyPatch,
        ack_id: bytes | None,
        expected: bool,
    ) -> None:
        """Send the clock as Source does and check the acknowledgement."""
        controller = pw_connection.StickController()
        response = None
        if ack_id is not None:
            response = pw_responses.NodeResponse()
            response._ack_id = ack_id  # noqa: SLF001
        requests: list[bytes] = []

        async def send(request: Any, _suppress: bool = False) -> Any:
            requests.append(request.serialize())
            return response

        class FixedDatetime(dt.datetime):
            @classmethod
            def now(cls, tz: dt.tzinfo | None = None) -> FixedDatetime:
                return cls(2026, 12, 30, 9, 9, 21, tzinfo=tz)

        monkeypatch.setattr(pw_connection, "datetime", FixedDatetime)
        monkeypatch.setattr(controller, "send", send)

        assert await controller.set_plus_device_clock("000D6F0000138B3F") is expected
        # Frame as captured from Plugwise Source
        assert b"0016000D6F0000138B3F1A0CA545FFFFFFFF090915034157" in requests[0]

    @pytest.mark.asyncio
    async def test_set_plus_device_clock_unanswered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Report an unanswered clock request as failed."""
        controller = pw_connection.StickController()
        monkeypatch.setattr(
            controller,
            "send",
            AsyncMock(side_effect=pw_exceptions.StickError("no reply")),
        )

        assert await controller.set_plus_device_clock("000D6F0000138B3F") is False

    @pytest.mark.asyncio
    async def test_pair_plus_refresh_requires_node_specific_response(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stop pairing when network refresh receives no NodeSpecificResponse."""
        controller = pw_connection.StickController()
        node_specific_future: asyncio.Future[Any] = (
            asyncio.get_running_loop().create_future()
        )
        unsubscribed = False
        init_requests = 0

        def unsubscribe() -> None:
            nonlocal unsubscribed
            unsubscribed = True

        async def subscribe_to_node_specific_response(
            _: Any,
        ) -> tuple[asyncio.Future[Any], Callable[[], None]]:
            return node_specific_future, unsubscribe

        class StubNetworkInfoRequest:
            def __init__(self, _: Any) -> None:
                pass

            async def send(self) -> Any:
                return pw_responses.StickNetworkInfoResponse()

        class StubStickInitRequest:
            def __init__(self, _: Any) -> None:
                pass

            async def send(self) -> Any:
                nonlocal init_requests
                init_requests += 1
                return pw_responses.StickInitShortResponse()

        monkeypatch.setattr(
            controller,
            "_subscribe_to_node_specific_response",
            subscribe_to_node_specific_response,
        )
        monkeypatch.setattr(pw_connection, "NODE_TIME_OUT", 0.001)
        monkeypatch.setattr(
            pw_connection,
            "StickNetworkInfoRequest",
            StubNetworkInfoRequest,
        )
        monkeypatch.setattr(
            pw_connection,
            "StickInitRequest",
            StubStickInitRequest,
        )

        with pytest.raises(
            pw_exceptions.NodeError,
            match="NodeSpecificResponse was not received after network refresh",
        ):
            await controller._refresh_plus_pairing()

        assert init_requests == 0
        assert unsubscribed

    @pytest.mark.asyncio
    @pytest.mark.parametrize("out_of_order_info", [False, True])
    async def test_pair_plus(  # noqa: PLR0915
        self, monkeypatch: pytest.MonkeyPatch, out_of_order_info: bool
    ) -> None:
        """Test pairing a plus-device."""
        mock_serial = MockSerial(None)
        monkeypatch.setattr(pw_connection, "PAIR_PLUS_REJOIN_DELAY", 0)
        monkeypatch.setattr(pw_connection, "PAIR_PLUS_NETWORK_INFO_DELAY", 0)
        monkeypatch.setattr(
            pw_connection_manager,
            "create_serial_connection",
            mock_serial.mock_connection,
        )
        monkeypatch.setattr(pw_sender, "STICK_TIME_OUT", 0.1)
        monkeypatch.setattr(pw_requests, "NODE_TIME_OUT", 0.5)
        stick = pw_stick.Stick(port="test_port", cache_enabled=False)
        await stick.connect("test_port")
        assert await stick.initialize()
        assert stick._network is not None

        assert mock_serial._transport is not None
        transport = mock_serial._transport
        original_write = transport.write
        network_info_requests = 0
        init_requests = 0
        pairing_requests: list[bytes] = []
        loop = asyncio.get_running_loop()

        def pairing_write(data: bytes) -> None:
            nonlocal network_info_requests, init_requests
            identifier = data[4:8]
            if identifier in (b"0001", b"000A", b"0004"):
                pairing_requests.append(identifier)
            if identifier == b"0001":
                network_info_requests += 1
                transport._seq_id = inc_seq_id(transport._seq_id)
                seq_id = transport._seq_id
                transport.message_response(b"000000C1", seq_id)
                if network_info_requests > 1:
                    info = RESPONSE_MESSAGES[b"\x05\x05\x03\x030001CAAB\r\n"][2]
                    assert info is not None
                    loop.call_later(0.01, transport.message_response, info, seq_id)
                loop.call_later(0.02, transport.message_response, b"000300CE", seq_id)
                if network_info_requests == 1 and out_of_order_info:
                    info = RESPONSE_MESSAGES[b"\x05\x05\x03\x030001CAAB\r\n"][2]
                    assert info is not None
                    loop.call_later(0.03, transport.message_response, info, seq_id)
                return
            if identifier == b"000A":
                init_requests += 1
                if init_requests <= 3:
                    transport._seq_id = inc_seq_id(transport._seq_id)
                    seq_id = transport._seq_id
                    transport.message_response(b"000000C1", seq_id)
                    loop.call_later(
                        0.01,
                        transport.message_response,
                        b"001101234567890123450100",
                        seq_id,
                    )
                    return
            original_write(data)

        monkeypatch.setattr(transport, "write", pairing_write)
        discover_nodes = AsyncMock(return_value=True)
        monkeypatch.setattr(stick, "discover_nodes", discover_nodes)

        await asyncio.sleep(0.2)
        assert await stick.plus_pair_request("0098765432101234")
        discover_nodes.assert_awaited_once_with(load=True)
        assert pairing_requests[:8] == [
            b"0001",
            b"000A",
            b"0001",
            b"000A",
            b"0004",
            b"0001",
            b"000A",
            b"0004",
        ]
        await asyncio.sleep(0.2)

        await stick.disconnect()
