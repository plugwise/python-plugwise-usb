"""Exercise schedule transactions through the real request and retry queue."""

from asyncio import CancelledError, Event, Queue, create_task, sleep, wait_for
from collections.abc import AsyncIterator
import logging
from unittest.mock import AsyncMock

from plugwise_usb.api import NodeFeature, NodeType, PlugwiseNode
from plugwise_usb.connection import StickController, manager
from plugwise_usb.connection.sender import StickSender
from plugwise_usb.exceptions import NodeError
from plugwise_usb.messages.requests import (
    CircleActivateScheduleRequest,
    NodeInfoRequest,
    NodePingRequest,
    PlugwiseRequest,
)
from plugwise_usb.messages.responses import NodeInfoResponse
from plugwise_usb.nodes import PlugwiseCircle, get_plugwise_node
import pytest

import pytest_asyncio
from stick_test_data import RESPONSE_MESSAGES
from test_schedule import CIRCLE, CIRCLE_PLUS, STICK_ACCEPT
from test_usb import DummyTransport, MockSerial


class ScheduleWire:
    """Let tests acknowledge or expire each scheduled write explicitly."""

    def __init__(self) -> None:
        """Create a shared serial connection and record the outgoing attempts."""
        self.responses: dict[bytes, tuple[str, bytes, bytes | None]] = {}
        self.serial = MockSerial(self.responses)
        self.controller = StickController()
        self.pending: Queue[CircleActivateScheduleRequest] = Queue()
        self.writes: list[tuple[bytes, bytes]] = []

    async def add_node(self, mac: bytes, kind: NodeType) -> PlugwiseNode:
        """Load a real Circle or Circle+ and seed fixture replies for polling."""
        node = get_plugwise_node(mac.decode(), self.controller, AsyncMock(), kind)
        assert node is not None
        info = NodeInfoRequest(self.controller.send, mac)
        for request in (info, NodePingRequest(self.controller.send, mac)):
            frame = request.serialize()
            self.responses[frame] = RESPONSE_MESSAGES[frame]
        for enabled in (True, False):
            frame = CircleActivateScheduleRequest(
                self.controller.send, mac, enabled
            ).serialize()
            self.responses[frame] = ("Schedule request", STICK_ACCEPT, None)

        observation = await info.send()
        assert observation is not None
        await node.message_for_node(observation)
        await node.load()
        assert NodeFeature.SCHEDULE_CONTROL in node.features
        return node

    async def next_attempt(self) -> CircleActivateScheduleRequest:
        """Wait for the stick acceptance and the matching reply subscription."""
        return await wait_for(self.pending.get(), timeout=2)

    def ack(self, request: CircleActivateScheduleRequest, code: bytes) -> None:
        """Inject a real node ACK using the assigned sequence ID."""
        assert request.seq_id is not None
        self.serial.inject_message(b"0000" + code + request.mac, request.seq_id)


@pytest_asyncio.fixture(loop_scope="function")
async def wire(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ScheduleWire]:
    """Observe schedule requests after the sender has established subscriptions."""
    wire = ScheduleWire()
    monkeypatch.setattr(
        manager, "create_serial_connection", wire.serial.mock_connection
    )
    monkeypatch.setattr(PlugwiseCircle, "initialize", AsyncMock(return_value=True))

    async def deliver_reply(
        transport: DummyTransport, data: bytes, seq_id: bytes
    ) -> None:
        transport.message_response(data, seq_id)

    monkeypatch.setattr(DummyTransport, "_delayed_response", deliver_reply)
    write = StickSender.write_request_to_port

    async def track_attempt(sender: StickSender, request: PlugwiseRequest) -> None:
        await write(sender, request)
        if isinstance(request, CircleActivateScheduleRequest):
            wire.writes.append((request.mac, request.serialize()[24:28]))
            wire.pending.put_nowait(request)

    monkeypatch.setattr(StickSender, "write_request_to_port", track_attempt)
    await wire.controller.connect_to_stick("test_port")
    try:
        yield wire
    finally:
        await wire.controller.disconnect_from_stick()


def expire_attempt(request: CircleActivateScheduleRequest) -> None:
    """Trigger the same timeout handler as the real timer, without a clock delay."""
    assert request._response_timeout is not None  # noqa: SLF001
    request._response_timeout.cancel()  # noqa: SLF001
    request._response_timeout_expired()  # noqa: SLF001
    assert request._unsubscribe_stick_response is None  # noqa: SLF001
    assert request._unsubscribe_node_response is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_retry_precedes_later_disable(wire: ScheduleWire) -> None:
    """Use the field sequence, accepting disable before timeout if it overtakes enable."""
    node = await wire.add_node(CIRCLE, NodeType.CIRCLE)
    initial_disable = create_task(node.set_schedule_enabled(False))
    wire.ack(await wire.next_attempt(), b"00E5")
    assert await initial_disable is False

    enable = create_task(node.set_schedule_enabled(True))
    first = await wire.next_attempt()
    disable = create_task(node.set_schedule_enabled(False))
    await sleep(0)
    # A real polling reply is a barrier through the same serial queue.
    poll = await node.get_state((NodeFeature.PING,))
    assert poll[NodeFeature.PING] is not None
    if not wire.pending.empty():
        # Reproduce the old HA trace if disable is sent while enable is pending.
        wire.ack(await wire.next_attempt(), b"00E5")
        assert await disable is False

    expire_attempt(first)
    retry = await wire.next_attempt()
    assert retry is first
    wire.ack(retry, b"00E4")
    assert await enable is True
    if not disable.done():
        wire.ack(await wire.next_attempt(), b"00E5")
        assert await disable is False

    assert wire.writes == [
        (CIRCLE, b"0001"),
        (CIRCLE, b"0101"),
        (CIRCLE, b"0101"),
        (CIRCLE, b"0001"),
    ]


@pytest.mark.asyncio
async def test_schedule_waits_for_relay_refresh(
    wire: ScheduleWire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hold the node's schedule slot through the post-ACK relay update."""
    node = await wire.add_node(CIRCLE, NodeType.CIRCLE)
    received_refresh = Event()
    finish_refresh = Event()
    update = PlugwiseCircle.node_info_update

    async def hold_refresh(circle: PlugwiseCircle, info: NodeInfoResponse) -> None:
        received_refresh.set()
        await finish_refresh.wait()
        await update(circle, info)

    monkeypatch.setattr(PlugwiseCircle, "node_info_update", hold_refresh)
    before = node.relay_state.timestamp
    enable = create_task(node.set_schedule_enabled(True))
    wire.ack(await wire.next_attempt(), b"00E4")
    await wait_for(received_refresh.wait(), timeout=2)

    disable = create_task(node.set_schedule_enabled(False))
    try:
        await sleep(0)
        poll = await node.get_state((NodeFeature.PING,))
        assert poll[NodeFeature.PING] is not None
        assert wire.pending.empty()
    finally:
        finish_refresh.set()
    assert await enable is True
    assert node.relay_state.timestamp != before

    wire.ack(await wire.next_attempt(), b"00E5")
    assert await disable is False


@pytest.mark.asyncio
async def test_schedule_final_timeout_releases_next_action(wire: ScheduleWire) -> None:
    """Exhaust retries, then allow the next same-node action to succeed."""
    node = await wire.add_node(CIRCLE, NodeType.CIRCLE)
    enable = create_task(node.set_schedule_enabled(True))
    attempt = await wire.next_attempt()
    disable = create_task(node.set_schedule_enabled(False))
    for _ in range(attempt.max_retries - 1):
        expire_attempt(attempt)
        assert await wire.next_attempt() is attempt
    expire_attempt(attempt)

    with pytest.raises(NodeError, match="No schedule acknowledgement"):
        await enable
    wire.ack(await wire.next_attempt(), b"00E5")
    assert await disable is False


@pytest.mark.asyncio
async def test_schedule_cancellation_drains_retries(wire: ScheduleWire) -> None:
    """Keep the original slot across repeated caller cancellation and retry."""
    node = await wire.add_node(CIRCLE, NodeType.CIRCLE)
    enable = create_task(node.set_schedule_enabled(True))
    attempt = await wire.next_attempt()
    enable.cancel()
    await sleep(0)
    enable.cancel()
    disable = create_task(node.set_schedule_enabled(False))
    await sleep(0)
    assert not enable.done()
    assert wire.pending.empty()

    expire_attempt(attempt)
    retry = await wire.next_attempt()
    assert retry is attempt
    wire.ack(retry, b"00E4")
    with pytest.raises(CancelledError):
        await enable
    assert retry._unsubscribe_stick_response is None  # noqa: SLF001
    assert retry._unsubscribe_node_response is None  # noqa: SLF001

    wire.ack(await wire.next_attempt(), b"00E5")
    assert await disable is False
    assert wire.writes == [(CIRCLE, b"0101"), (CIRCLE, b"0101"), (CIRCLE, b"0001")]


@pytest.mark.asyncio
async def test_cancelled_waiting_schedule_action_is_not_sent(
    wire: ScheduleWire,
) -> None:
    """Drop a cancelled action that has not acquired its node's lock."""
    node = await wire.add_node(CIRCLE, NodeType.CIRCLE)
    enable = create_task(node.set_schedule_enabled(True))
    attempt = await wire.next_attempt()
    disable = create_task(node.set_schedule_enabled(False))
    await sleep(0)
    disable.cancel()
    with pytest.raises(CancelledError):
        await disable
    wire.ack(attempt, b"00E4")
    assert await enable is True
    assert wire.writes == [(CIRCLE, b"0101")]


@pytest.mark.asyncio
async def test_other_node_can_send_while_first_is_pending(wire: ScheduleWire) -> None:
    """Keep separate nodes independent on the same stick."""
    circle = await wire.add_node(CIRCLE, NodeType.CIRCLE)
    coordinator = await wire.add_node(CIRCLE_PLUS, NodeType.CIRCLE_PLUS)
    enable = create_task(circle.set_schedule_enabled(True))
    attempt = await wire.next_attempt()
    disable = create_task(coordinator.set_schedule_enabled(False))
    other_attempt = await wire.next_attempt()
    assert other_attempt.mac == CIRCLE_PLUS
    wire.ack(other_attempt, b"00E5")
    assert await disable is False
    assert not enable.done()
    wire.ack(attempt, b"00E4")
    assert await enable is True


@pytest.mark.asyncio
async def test_schedule_only_state_does_not_poll_offline_node(
    wire: ScheduleWire, caplog: pytest.LogCaptureFixture
) -> None:
    """Report cached availability without pinging or logging a missing state."""
    node = await wire.add_node(CIRCLE, NodeType.CIRCLE)
    await node.disconnect()
    caplog.set_level(logging.DEBUG)
    states = await node.get_state((NodeFeature.SCHEDULE_CONTROL,))
    assert set(states) == {NodeFeature.AVAILABLE}
    assert not states[NodeFeature.AVAILABLE].state
    assert "Sending NodePingRequest" not in caplog.text
    assert "does not return any data" not in caplog.text
