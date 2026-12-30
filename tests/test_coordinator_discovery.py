"""Tests for coordinator discovery results."""

import asyncio
from datetime import UTC, datetime, timedelta
from math import nan
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from plugwise_usb import Stick
from plugwise_usb.api import NodeEvent, NodeType
from plugwise_usb.exceptions import StickError
from plugwise_usb.messages.responses import NodeResponse
import plugwise_usb.network as network_module
from plugwise_usb.network import StickNetwork
import plugwise_usb.network.registry as registry_module
from plugwise_usb.nodes import circle, circle_plus
from plugwise_usb.nodes.circle_plus import PlugwiseCirclePlus
import pytest

MAC = "0123456789ABCDEF"
LINKED_MAC = "FEDCBA9876543210"


@pytest.mark.asyncio
async def test_pair_starts_discovery_after_initially_offline_stick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Refresh the coordinator, initialize its cache, and start discovery."""
    controller = SimpleNamespace(
        is_connected=True,
        is_initialized=True,
        mac_coordinator=None,
        initialize_stick=AsyncMock(),
        send=AsyncMock(),
        get_node_details=AsyncMock(),
    )

    paired = False

    async def pair(mac: str) -> bool:
        nonlocal paired
        assert mac == MAC
        paired = True
        return True

    async def initialize() -> None:
        if paired:
            controller.mac_coordinator = MAC

    controller.initialize_stick.side_effect = initialize
    controller.pair_plus_device = AsyncMock(side_effect=pair)
    controller.set_plus_device_clock = AsyncMock(return_value=False)
    stick = Stick(cache_enabled=True)
    stick._controller = controller
    stick.cache_folder = str(tmp_path / "cache")
    assert not await stick.initialize(create_root_cache_folder=True)
    assert stick._network is None

    nodes = {
        mac: SimpleNamespace(
            load=AsyncMock(return_value=True),
            is_loaded=True,
            message_for_node=AsyncMock(),
        )
        for mac in (MAC, LINKED_MAC)
    }

    async def get_node_details(mac: str, ping_first: bool) -> tuple[Any, None]:
        assert not ping_first
        node_type = NodeType.CIRCLE_PLUS if mac == MAC else NodeType.CIRCLE
        return SimpleNamespace(node_type=node_type), None

    controller.get_node_details.side_effect = get_node_details
    ping = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(network_module.NodePingRequest, "send", ping)
    monkeypatch.setattr(
        network_module, "get_plugwise_node", lambda mac, *_args: nodes[mac]
    )
    addresses = []

    async def scan(request: Any) -> Any:
        assert request.mac == MAC.encode()
        addresses.append(request.network_address)
        return SimpleNamespace(
            network_address=request.network_address,
            registered_mac=LINKED_MAC
            if request.network_address == 5
            else "FFFFFFFFFFFFFFFF",
        )

    monkeypatch.setattr(registry_module.CirclePlusScanRequest, "send", scan)
    monkeypatch.setattr(registry_module, "CIRCLEPLUS_SCANREQUEST_QUICK", 0)
    monkeypatch.setattr(StickNetwork, "_subscribe_to_protocol_events", Mock())
    monkeypatch.setattr(StickNetwork, "_subscribe_to_node_events", AsyncMock())

    assert await stick.plus_pair_request(MAC)
    controller.set_plus_device_clock.assert_awaited_once_with(MAC)
    assert stick.mac_coordinator == MAC
    assert controller.initialize_stick.await_count == 2
    assert stick.network_discovered
    assert stick.nodes[MAC] is nodes[MAC]
    assert (tmp_path / "cache").is_dir()
    assert stick._network._register._mac_nc == MAC.encode()
    await asyncio.wait_for(stick._network._register._registration_task, timeout=2)
    assert addresses == list(range(64))
    assert stick.nodes[LINKED_MAC] is nodes[LINKED_MAC]
    ping.assert_awaited_once()
    assert controller.get_node_details.await_count == 2
    for node in nodes.values():
        node.load.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["pair", "offline", "wrong_coordinator", "discovery"]
)
async def test_pair_reports_failure_before_or_after_pairing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """Do not report successful discovery when pairing or initialization fails."""
    controller = SimpleNamespace(
        is_connected=True,
        is_initialized=True,
        mac_coordinator=None,
        initialize_stick=AsyncMock(),
        pair_plus_device=AsyncMock(return_value=failure != "pair"),
        set_plus_device_clock=AsyncMock(return_value=True),
        send=AsyncMock(),
    )

    async def initialize() -> None:
        if failure == "wrong_coordinator":
            controller.mac_coordinator = "FEDCBA9876543210"
        elif failure != "offline":
            controller.mac_coordinator = MAC

    controller.initialize_stick.side_effect = initialize
    stick = Stick(cache_enabled=False)
    stick._controller = controller
    discover_nodes = AsyncMock(return_value=False)
    monkeypatch.setattr(stick, "discover_nodes", discover_nodes)

    assert not await stick.plus_pair_request(MAC)
    if failure == "discovery":
        discover_nodes.assert_awaited_once_with(load=True)
    else:
        discover_nodes.assert_not_awaited()
    if failure != "pair":
        assert "Pairing of Plus-device" in caplog.text
        assert "succeeded" in caplog.text


@pytest.mark.asyncio
async def test_pair_logs_and_propagates_discovery_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep the successful pairing distinct from a later discovery exception."""
    controller = SimpleNamespace(
        is_connected=True,
        is_initialized=True,
        mac_coordinator=MAC,
        initialize_stick=AsyncMock(),
        pair_plus_device=AsyncMock(return_value=True),
        set_plus_device_clock=AsyncMock(return_value=True),
        send=AsyncMock(),
    )
    stick = Stick(cache_enabled=False)
    stick._controller = controller
    monkeypatch.setattr(
        stick, "discover_nodes", AsyncMock(side_effect=StickError("unreachable"))
    )

    with pytest.raises(StickError, match="unreachable"):
        await stick.plus_pair_request(MAC)
    assert "succeeded, but discovery failed" in caplog.text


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
@pytest.mark.parametrize(
    ("ack_id", "expected"), [(b"00DF", True), (b"00D7", False), (None, False)]
)
async def test_circle_plus_clock_sync_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, ack_id: bytes | None, expected: bool
) -> None:
    """Only the real-time clock acknowledgement confirms a correction."""
    controller = SimpleNamespace(
        send=AsyncMock(
            return_value=Mock(spec=NodeResponse, ack_id=ack_id)
            if ack_id is not None
            else None
        ),
        subscribe_to_messages=AsyncMock(),
    )
    node = PlugwiseCirclePlus(MAC, NodeType.CIRCLE_PLUS, controller, AsyncMock())
    old_date = (datetime.now(UTC) - timedelta(days=1)).date()
    get_clock = AsyncMock(
        return_value=SimpleNamespace(
            date=SimpleNamespace(value=old_date), timestamp=datetime.now(UTC)
        )
    )
    monkeypatch.setattr(
        circle_plus,
        "CirclePlusRealTimeClockGetRequest",
        Mock(return_value=SimpleNamespace(send=get_clock)),
    )
    monkeypatch.setattr(node, "_available_update_state", AsyncMock())

    assert await node.clock_synchronize() is expected
    get_clock.assert_awaited_once()
    request = controller.send.await_args.args[0]
    assert request.identifier == b"0028"
    assert request.mac == MAC.encode()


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
