"""Tests for coordinator discovery results."""

import asyncio
from datetime import UTC, datetime
from math import nan
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from plugwise_usb import Stick
from plugwise_usb.api import NodeEvent, NodeType
import plugwise_usb.network as network_module
from plugwise_usb.network import StickNetwork
from plugwise_usb.nodes import circle
from plugwise_usb.nodes.circle_plus import PlugwiseCirclePlus
import pytest

MAC = "0123456789ABCDEF"


@pytest.mark.asyncio
async def test_stick_discover_coordinator_returns_and_logs_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Expose coordinator discovery failure through the public Stick API."""
    stick = Stick()
    stick._controller = SimpleNamespace(
        is_connected=True, is_initialized=True, mac_coordinator=MAC
    )
    stick._network = SimpleNamespace(
        discover_network_coordinator=AsyncMock(return_value=False)
    )

    assert not await stick.discover_coordinator()
    assert "Failed to discover network coordinator" in caplog.text
    assert MAC in caplog.text


@pytest.mark.asyncio
async def test_stick_discover_nodes_returns_network_status() -> None:
    """Propagate the network node-discovery result through the public API."""
    stick = Stick()
    stick._controller = SimpleNamespace(is_connected=True, is_initialized=True)
    discover_nodes = AsyncMock(return_value=False)
    stick._network = SimpleNamespace(discover_nodes=discover_nodes)

    assert not await stick.discover_nodes()
    discover_nodes.assert_awaited_once_with(load=False)


@pytest.mark.asyncio
async def test_network_discover_nodes_stops_on_coordinator_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not report successful node discovery when the coordinator is unavailable."""

    async def send(*_args: Any, **_kwargs: Any) -> None:
        return None

    network = StickNetwork(SimpleNamespace(mac_coordinator=MAC, send=send))
    discover_coordinator = AsyncMock(return_value=False)
    start = AsyncMock()
    monkeypatch.setattr(network, "discover_network_coordinator", discover_coordinator)
    monkeypatch.setattr(network, "start", start)

    assert not await network.discover_nodes()
    discover_coordinator.assert_awaited_once_with(load=False)
    start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("already_running", [False, True])
async def test_failed_calibration_is_retried_until_circle_plus_loads(
    monkeypatch: pytest.MonkeyPatch,
    already_running: bool,
) -> None:
    """Retry a Circle+ after a non-finite calibration response."""
    controller = SimpleNamespace(
        mac_coordinator=MAC, send=AsyncMock(), subscribe_to_messages=AsyncMock()
    )
    network = StickNetwork(controller)
    node = PlugwiseCirclePlus(
        MAC, NodeType.CIRCLE_PLUS, controller, network._notify_node_event_subscribers
    )
    network._nodes[MAC] = node
    network._is_running = already_running
    node._available = True

    async def start(load: bool) -> None:
        network._is_running = True

    start_network = AsyncMock(side_effect=start)
    monkeypatch.setattr(network, "start", start_network)
    monkeypatch.setattr(
        network, "discover_network_coordinator", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(network_module, "NODE_RETRY_LOAD_INTERVAL", 0)
    monkeypatch.setattr(
        node, "node_info_update", AsyncMock(return_value=node.node_info)
    )
    monkeypatch.setattr(node, "clock_synchronize", AsyncMock(return_value=True))
    monkeypatch.setattr(node, "_clock_synchronize_scheduler", AsyncMock())

    def response(gain_a: float) -> SimpleNamespace:
        return SimpleNamespace(
            gain_a=gain_a,
            gain_b=1.0,
            off_noise=0.0,
            off_tot=0.0,
            timestamp=datetime.now(UTC),
            all_ff=False,
        )

    send_calibration = AsyncMock(side_effect=[response(nan), response(1.0)])
    monkeypatch.setattr(
        circle,
        "EnergyCalibrationRequest",
        Mock(return_value=SimpleNamespace(send=send_calibration)),
    )
    loaded_callback = AsyncMock()
    network.subscribe_to_node_events(loaded_callback, (NodeEvent.LOADED,))

    assert not await network.discover_nodes(load=True)
    assert start_network.await_count == (0 if already_running else 1)
    assert not node.is_loaded
    assert not node.initialized
    loaded_callback.assert_not_awaited()
    retry_task = network._load_stragglers_task
    assert retry_task is not None
    try:
        await asyncio.wait_for(retry_task, timeout=2)
    finally:
        if not retry_task.done():
            retry_task.cancel()

    assert node.is_loaded
    assert node.initialized
    assert node.calibrated
    assert send_calibration.await_count == 2
    loaded_callback.assert_awaited_once_with(NodeEvent.LOADED, MAC)


@pytest.mark.asyncio
async def test_cancelled_circle_plus_initialization_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled initialization must not leave the Circle+ marked as loaded."""
    controller = SimpleNamespace(send=AsyncMock(), subscribe_to_messages=AsyncMock())
    loaded_callback = AsyncMock()
    node = PlugwiseCirclePlus(MAC, NodeType.CIRCLE_PLUS, controller, loaded_callback)
    node._available = True
    monkeypatch.setattr(
        node, "node_info_update", AsyncMock(return_value=node.node_info)
    )
    monkeypatch.setattr(
        node, "clock_synchronize", AsyncMock(side_effect=asyncio.CancelledError)
    )

    with pytest.raises(asyncio.CancelledError):
        await node.load()

    assert not node.is_loaded
    assert not node.initialized
    loaded_callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_circle_plus_loads_wait_for_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent load requests must not report success before initialization."""
    controller = SimpleNamespace(send=AsyncMock(), subscribe_to_messages=AsyncMock())
    loaded_callback = AsyncMock()
    node = PlugwiseCirclePlus(MAC, NodeType.CIRCLE_PLUS, controller, loaded_callback)
    node._available = True
    monkeypatch.setattr(
        node, "node_info_update", AsyncMock(return_value=node.node_info)
    )
    started = asyncio.Event()
    finish = asyncio.Event()

    async def initialize() -> bool:
        started.set()
        await finish.wait()
        return False

    monkeypatch.setattr(node, "initialize", initialize)
    first = asyncio.create_task(node.load())
    second = None
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(node.load())
        await asyncio.sleep(0)
        assert not second.done()
        finish.set()
        assert not await first
        assert not await second
        assert not node.is_loaded
        loaded_callback.assert_not_awaited()
    finally:
        first.cancel()
        if second is not None:
            second.cancel()
