"""Test internal schedules using the existing simulated serial connection."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from plugwise_usb.api import NodeFeature, NodeType, PlugwiseNode
from plugwise_usb.connection import StickController, manager
from plugwise_usb.exceptions import FeatureError, NodeError, StickError
from plugwise_usb.messages import requests
from plugwise_usb.nodes import PlugwiseCircle, get_plugwise_node
from plugwise_usb.nodes.circle_plus import PlugwiseCirclePlus
import pytest

from stick_test_data import RESPONSE_MESSAGES
from test_usb import DummyTransport, MockSerial

CIRCLE = b"1111111111111111"
CIRCLE_PLUS = b"0098765432101234"
CIRCLE_INFO = b"\x05\x05\x03\x0300231111111111111111D3F0\r\n"
STEALTH_INFO = b"\x05\x05\x03\x0300232222222222222222EC09\r\n"
CIRCLE_PLUS_INFO = b"\x05\x05\x03\x03002300987654321012341AE2\r\n"
STICK_ACCEPT = b"000000C1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "frame"),
    [
        (True, b"\x05\x05\x03\x030040111111111111111101013FDC\r\n"),
        (False, b"\x05\x05\x03\x0300401111111111111111000108EC\r\n"),
    ],
)
async def test_schedule_request_serialization(enabled: bool, frame: bytes) -> None:
    """Encode the command, MAC, both parameters and CRC."""
    request = requests.CircleActivateScheduleRequest(AsyncMock(), CIRCLE, enabled)
    assert request.serialize() == frame


@asynccontextmanager
async def schedule_node(
    monkeypatch: pytest.MonkeyPatch,
    node_type: NodeType,
    info_frame: bytes,
    hardware_override: bytes | None = None,
    *,
    firmware_override: datetime | None = None,
) -> AsyncIterator[tuple[PlugwiseNode, dict[bytes, tuple[str, bytes, bytes | None]]]]:
    """Load a single node through the real request queue and response parser."""
    description, ack, info = RESPONSE_MESSAGES[info_frame]
    assert info is not None
    if hardware_override is not None:
        info = info[:40] + hardware_override + info[52:]
    if firmware_override is not None:
        firmware = f"{int(firmware_override.timestamp()):08X}".encode()
        info = info[:52] + firmware + info[60:]
    mac = info[4:20]
    responses: dict[bytes, tuple[str, bytes, bytes | None]] = {
        info_frame: (description, ack, info)
    }
    serial = MockSerial(responses)
    monkeypatch.setattr(manager, "create_serial_connection", serial.mock_connection)
    monkeypatch.setattr(PlugwiseCircle, "initialize", AsyncMock(return_value=True))
    monkeypatch.setattr(PlugwiseCirclePlus, "_set_time_broadcast_interval", AsyncMock())

    controller = StickController()
    await controller.connect_to_stick("test_port")
    try:
        node = get_plugwise_node(mac.decode(), controller, AsyncMock(), node_type)
        assert node is not None
        response = await requests.NodeInfoRequest(controller.send, mac).send()
        assert response is not None
        await node.message_for_node(response)
        await node.load()
        assert node.is_loaded
        yield node, responses
    finally:
        await controller.disconnect_from_stick()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "node_fixture",
    [
        (NodeType.CIRCLE, CIRCLE_INFO, None),
        (NodeType.STEALTH, STEALTH_INFO, None),
        (NodeType.CIRCLE_PLUS, CIRCLE_PLUS_INFO, None),
        (NodeType.CIRCLE_PLUS, CIRCLE_PLUS_INFO, b"000009018800"),
        (NodeType.CIRCLE_PLUS, CIRCLE_PLUS_INFO, b"000012004900"),
    ],
    ids=["circle", "stealth", "circle-plus", "stealth-plus", "stealth-m-plus"],
)
@pytest.mark.parametrize(("enabled", "ack"), [(True, b"00E4"), (False, b"00E5")])
async def test_confirmed_schedule_changes(
    monkeypatch: pytest.MonkeyPatch,
    node_fixture: tuple[NodeType, bytes, bytes | None],
    enabled: bool,
    ack: bytes,
) -> None:
    """Use the reply matching the requested action and refresh the relay by reading it."""
    node_type, info_frame, hardware = node_fixture
    async with schedule_node(monkeypatch, node_type, info_frame, hardware) as (
        node,
        responses,
    ):
        assert NodeFeature.SCHEDULE_CONTROL in node.features
        assert node.relay_state.state is True
        mac = node.mac.encode()
        command = requests.CircleActivateScheduleRequest(AsyncMock(), mac, enabled)
        responses[command.serialize()] = (
            "Set schedule",
            STICK_ACCEPT,
            b"0000" + ack + mac,
        )
        description, stick_ack, info = responses[info_frame]
        assert info is not None
        responses[info_frame] = (description, stick_ack, info[:36] + b"00" + info[38:])

        async def relay_updated(feature: NodeFeature, state: Any) -> None:
            assert feature is NodeFeature.RELAY
            assert state == node.relay_state

        circle_node = cast(PlugwiseCircle, node)
        unsubscribe = circle_node.subscribe_to_feature_update(
            relay_updated, (NodeFeature.RELAY,)
        )
        with patch.object(
            DummyTransport, "write", autospec=True, side_effect=DummyTransport.write
        ) as write:
            assert await node.set_schedule_enabled(enabled) is enabled
        unsubscribe()

        assert [call.args[1] for call in write.call_args_list] == [
            command.serialize(),
            info_frame,
        ]
        with patch.object(DummyTransport, "write", autospec=True) as write:
            state = await node.get_state((NodeFeature.SCHEDULE_CONTROL,))
        assert NodeFeature.SCHEDULE_CONTROL not in state
        write.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [b"00E5", b"DEAD"])
async def test_unexpected_schedule_ack(
    monkeypatch: pytest.MonkeyPatch, ack: bytes
) -> None:
    """Reject opposite and unknown acknowledgements."""
    async with schedule_node(monkeypatch, NodeType.CIRCLE, CIRCLE_INFO) as (
        node,
        responses,
    ):
        command = requests.CircleActivateScheduleRequest(AsyncMock(), CIRCLE, True)
        responses[command.serialize()] = (
            "Unexpected ACK",
            STICK_ACCEPT,
            b"0000" + ack + CIRCLE,
        )
        with pytest.raises(NodeError, match="Unexpected schedule acknowledgement"):
            await node.set_schedule_enabled(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "node_reply",
    [
        None,
        b"000000E4" + CIRCLE_PLUS,
        RESPONSE_MESSAGES[CIRCLE_INFO][2],
    ],
    ids=["node-timeout", "wrong-mac", "wrong-response-id"],
)
async def test_missing_schedule_ack(
    monkeypatch: pytest.MonkeyPatch, node_reply: bytes | None
) -> None:
    """Require a node ACK for the requested MAC and transaction."""
    async with schedule_node(monkeypatch, NodeType.CIRCLE, CIRCLE_INFO) as (
        node,
        responses,
    ):
        monkeypatch.setattr(requests, "NODE_TIME_OUT", 0.1)
        command = requests.CircleActivateScheduleRequest(AsyncMock(), CIRCLE, True)
        responses[command.serialize()] = (
            "No matching node ACK",
            STICK_ACCEPT,
            node_reply,
        )
        with pytest.raises(NodeError, match="No schedule acknowledgement"):
            await node.set_schedule_enabled(True)


@pytest.mark.asyncio
async def test_schedule_ack_with_wrong_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ignore a correct ACK for the same MAC from a different transaction."""
    async with schedule_node(monkeypatch, NodeType.CIRCLE, CIRCLE_INFO) as (
        node,
        responses,
    ):
        monkeypatch.setattr(requests, "NODE_TIME_OUT", 0.1)
        command = requests.CircleActivateScheduleRequest(AsyncMock(), CIRCLE, True)
        responses[command.serialize()] = (
            "ACK with wrong sequence",
            STICK_ACCEPT,
            b"000000E4" + CIRCLE,
        )
        message_response = DummyTransport.message_response

        def wrong_sequence(
            transport: DummyTransport, data: bytes, seq_id: bytes
        ) -> None:
            """Send the node ACK with a sequence ID that differs from the stick ACK."""
            if data == b"000000E4" + CIRCLE:
                seq_id = b"AAAA"
            message_response(transport, data, seq_id)

        monkeypatch.setattr(DummyTransport, "message_response", wrong_sequence)
        with pytest.raises(NodeError, match="No schedule acknowledgement"):
            await node.set_schedule_enabled(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "firmware",
    [
        datetime(2008, 8, 26, 15, 46, tzinfo=UTC),
        datetime(2008, 8, 26, 15, 47, tzinfo=UTC),
    ],
    ids=["protocol-1-only", "unknown-firmware"],
)
async def test_schedule_capability_requires_supported_firmware(
    monkeypatch: pytest.MonkeyPatch, firmware: datetime
) -> None:
    """Apply the standard firmware capability gate."""
    async with schedule_node(
        monkeypatch, NodeType.CIRCLE, CIRCLE_INFO, firmware_override=firmware
    ) as (node, _):
        assert NodeFeature.SCHEDULE_CONTROL not in node.features
        with (
            patch.object(DummyTransport, "write", autospec=True) as write,
            pytest.raises(FeatureError, match="Internal schedule control"),
        ):
            await node.set_schedule_enabled(True)
        write.assert_not_called()


@pytest.mark.asyncio
async def test_confirmed_schedule_with_relay_refresh_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the confirmed command result and leave relay state unchanged on timeout."""
    async with schedule_node(monkeypatch, NodeType.CIRCLE, CIRCLE_INFO) as (
        node,
        responses,
    ):
        command = requests.CircleActivateScheduleRequest(AsyncMock(), CIRCLE, True)
        responses[command.serialize()] = (
            "Set schedule",
            STICK_ACCEPT,
            b"000000E4" + CIRCLE,
        )
        responses[CIRCLE_INFO] = ("Relay refresh timeout", STICK_ACCEPT, None)
        monkeypatch.setattr(requests, "NODE_TIME_OUT", 0.1)
        relay_before = node.relay_state
        assert await node.set_schedule_enabled(True)
        assert node.relay_state == relay_before


@pytest.mark.asyncio
async def test_schedule_unreachable_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """Surface the stick reporting that the command could not reach the node."""
    async with schedule_node(monkeypatch, NodeType.CIRCLE, CIRCLE_INFO) as (
        node,
        responses,
    ):
        command = requests.CircleActivateScheduleRequest(AsyncMock(), CIRCLE, True)
        responses[command.serialize()] = ("Node unreachable", b"000000E1", None)
        with pytest.raises(StickError, match="No response received"):
            await node.set_schedule_enabled(True)
