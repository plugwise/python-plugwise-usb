"""Tests for coordinator discovery results."""

import asyncio
from datetime import UTC, datetime, timedelta
from math import nan
from pathlib import Path
from types import SimpleNamespace as _SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

from plugwise_usb import Stick
from plugwise_usb.api import NodeEvent, NodeFeature, NodeType, PlugwiseNode
from plugwise_usb.exceptions import CacheError, StickError
import plugwise_usb.helpers.cache as cache_module
from plugwise_usb.messages.requests import CirclePlusScanRequest, NodePingRequest
from plugwise_usb.messages.responses import NodeResponse
import plugwise_usb.network as network_module
from plugwise_usb.network import StickNetwork
import plugwise_usb.network.registry as registry_module
from plugwise_usb.nodes import circle, circle_plus
from plugwise_usb.nodes.circle_plus import PlugwiseCirclePlus
import pytest


def SimpleNamespace(*args: Any, **kwargs: Any) -> Any:
    """Create a deliberately duck-typed test double."""
    return _SimpleNamespace(*args, **kwargs)


def network_for(stick: Stick) -> StickNetwork:
    """Return the initialized network or fail clearly in a test."""
    assert stick._network is not None
    return stick._network


MAC = "0123456789ABCDEF"
LINKED_MAC = "FEDCBA9876543210"


def assert_state(expected: object, actual: object) -> None:
    """Assert state changed by an async test operation."""
    assert actual is expected


async def make_cached_stick(folder: Path) -> tuple[Stick, PlugwiseCirclePlus]:
    """Create an initialized network and node backed by a real cache folder."""
    controller = SimpleNamespace(
        mac_coordinator=MAC, send=AsyncMock(), subscribe_to_messages=AsyncMock()
    )
    network = StickNetwork(controller)
    network.cache_folder = str(folder)
    network.cache_enabled = True
    await network.initialize_cache()
    node = PlugwiseCirclePlus(MAC, NodeType.CIRCLE_PLUS, controller, AsyncMock())
    node.cache_folder = str(folder)
    node.cache_enabled = True
    await node._node_cache.initialize_cache()
    node._loaded = True
    node._initialized = True
    node._set_cache_lock(network._cache_lock)
    network._nodes[MAC] = cast(PlugwiseNode, node)
    stick = Stick(cache_enabled=True)
    stick.cache_folder = str(folder)
    stick._network = network
    return stick, node


@pytest.mark.asyncio
async def test_cache_reconfiguration_waits_for_saves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Drain old saves and direct saves queued during reconfiguration to the new folder."""
    old_folder = tmp_path / "old"
    new_folder = tmp_path / "new"
    old_folder.mkdir()
    new_folder.mkdir()
    stick, node = await make_cached_stick(old_folder)
    started = asyncio.Event()
    release = asyncio.Event()
    waiting = asyncio.Event()
    old_save = node._node_cache.save_cache
    wait_save = node._wait_cache_save

    async def delayed_save(rewrite: bool = False) -> None:
        started.set()
        await release.wait()
        await old_save(rewrite)

    async def record_wait() -> None:
        waiting.set()
        await wait_save()

    monkeypatch.setattr(node._node_cache, "save_cache", delayed_save)
    monkeypatch.setattr(node, "_wait_cache_save", record_wait)
    node._set_cache("key", "before")
    await node.save_cache()
    await asyncio.wait_for(started.wait(), 1)
    waiting.clear()
    change = asyncio.create_task(stick.reconfigure_cache(folder=str(new_folder)))
    await asyncio.wait_for(waiting.wait(), 1)
    assert not change.done()
    node._set_cache("key", "after")
    queued_save = asyncio.create_task(node.save_cache(trigger_only=False))
    release.set()
    await asyncio.wait_for(change, 2)
    await asyncio.wait_for(queued_save, 2)

    assert stick.cache_folder == str(new_folder)
    assert (old_folder / f"{MAC}.cache").is_file()
    assert "key;after" in (new_folder / f"{MAC}.cache").read_text()


@pytest.mark.asyncio
async def test_cache_reconfiguration_failure_preserves_configuration(
    tmp_path: Path,
) -> None:
    """A missing destination must leave the previous caches active."""
    stick, node = await make_cached_stick(tmp_path)

    with pytest.raises(CacheError):
        await stick.reconfigure_cache(folder=str(tmp_path / "missing"))

    assert stick.cache_folder == str(tmp_path)
    assert node.cache_folder == str(tmp_path)
    node._set_cache("key", "value")
    await node.save_cache(trigger_only=False)
    assert "key;value" in (tmp_path / f"{MAC}.cache").read_text()


@pytest.mark.asyncio
async def test_node_cache_initialization_failure_is_atomic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Failure after registry preparation must not switch any live caches."""
    destination = tmp_path / "new"
    destination.mkdir()
    stick, node = await make_cached_stick(tmp_path)
    cache_type = type(node._node_cache)
    original_initialize = cache_type.initialize_cache

    async def fail_new_cache(cache: Any, create_root_folder: bool = False) -> None:
        if cache.cache_root_directory == str(destination):
            raise CacheError("node initialization failed")
        await original_initialize(cache, create_root_folder)

    monkeypatch.setattr(cache_type, "initialize_cache", fail_new_cache)
    with pytest.raises(CacheError, match="node initialization failed"):
        await stick.reconfigure_cache(folder=str(destination))

    assert stick.cache_folder == str(tmp_path)
    assert node.cache_folder == str(tmp_path)
    assert network_for(stick)._register.cache_folder == str(tmp_path)
    node._set_cache("key", "value")
    await node.save_cache(trigger_only=False)
    assert "key;value" in (tmp_path / f"{MAC}.cache").read_text()


@pytest.mark.asyncio
async def test_cache_reconfiguration_propagates_pending_save_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Do not change settings when a pending save failed."""
    stick, node = await make_cached_stick(tmp_path)
    monkeypatch.setattr(
        node._node_cache, "save_cache", AsyncMock(side_effect=CacheError("save failed"))
    )
    await node.save_cache()

    with pytest.raises(CacheError, match="save failed"):
        await stick.reconfigure_cache(enabled=False)

    assert stick.cache_enabled
    assert node.cache_enabled
    await stick.reconfigure_cache(enabled=False)
    assert not stick.cache_enabled
    assert_state(False, getattr(node, "cache_enabled"))  # type: ignore[unreachable]


@pytest.mark.asyncio
async def test_cache_reconfiguration_propagates_write_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A filesystem write failure is reported rather than silently discarded."""
    stick, node = await make_cached_stick(tmp_path)
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("disk error")))
    node._set_cache("key", "value")
    await node.save_cache()

    with pytest.raises(CacheError, match="disk error"):
        await stick.reconfigure_cache(enabled=False)

    assert stick.cache_enabled


@pytest.mark.asyncio
async def test_cache_save_propagates_read_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A read failure during a save must not overwrite existing cache data."""
    _, node = await make_cached_stick(tmp_path)
    cache_file = tmp_path / f"{MAC}.cache"
    cache_file.write_text("original;value\n")
    node._set_cache("key", "value")
    monkeypatch.setattr(
        cache_module, "aiofiles_open", Mock(side_effect=OSError("read error"))
    )

    with pytest.raises(CacheError, match="read error"):
        await node.save_cache(trigger_only=False)

    assert cache_file.read_text() == "original;value\n"


@pytest.mark.asyncio
async def test_cache_reconfiguration_waits_for_registry_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A registry write in progress must finish before changing cache folders."""
    destination = tmp_path / "new"
    destination.mkdir()
    stick, _ = await make_cached_stick(tmp_path)
    register = network_for(stick)._register
    cache = register._network_cache
    assert cache is not None
    started = asyncio.Event()
    release = asyncio.Event()
    original_save = cache.save_cache

    async def delayed_save() -> None:
        started.set()
        await release.wait()
        await original_save()

    monkeypatch.setattr(cache, "save_cache", delayed_save)
    saving = asyncio.create_task(
        register.update_network_nodetype(LINKED_MAC, NodeType.CIRCLE)
    )
    await asyncio.wait_for(started.wait(), 1)
    change = asyncio.create_task(stick.reconfigure_cache(folder=str(destination)))
    await asyncio.sleep(0)
    assert not change.done()
    release.set()
    await asyncio.wait_for(saving, 2)
    await asyncio.wait_for(change, 2)

    assert f"{LINKED_MAC};CIRCLE" in (tmp_path / "nodetype.cache").read_text()
    assert register._network_cache is not None
    assert register._network_cache.nodetypes[LINKED_MAC] == NodeType.CIRCLE


@pytest.mark.asyncio
async def test_failed_registry_save_can_be_retried_after_reconfiguration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Retain unsaved registry changes when moving to another folder."""
    destination = tmp_path / "new"
    destination.mkdir()
    stick, _ = await make_cached_stick(tmp_path)
    register = network_for(stick)._register
    replace = Path.replace
    calls = 0

    def fail_once(path: Path, target: Path) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("disk error")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_once)
    with pytest.raises(CacheError, match="disk error"):
        await register.update_network_nodetype(LINKED_MAC, NodeType.CIRCLE)
    await stick.reconfigure_cache(folder=str(destination))
    await register.update_network_nodetype(LINKED_MAC, NodeType.CIRCLE)
    assert f"{LINKED_MAC};CIRCLE" in (destination / "nodetype.cache").read_text()


@pytest.mark.asyncio
async def test_cache_reconfiguration_before_initialization(tmp_path: Path) -> None:
    """Preserve the requested folder-creation setting during initialization."""
    controller = SimpleNamespace(
        is_connected=True,
        mac_coordinator=MAC,
        initialize_stick=AsyncMock(),
        send=AsyncMock(),
    )
    stick = Stick(cache_enabled=True)
    stick._controller = controller
    destination = tmp_path / "new"
    await stick.reconfigure_cache(folder=str(destination), create_root_folder=True)
    assert await stick.initialize()
    assert destination.is_dir()


@pytest.mark.asyncio
async def test_cancelled_cache_reconfiguration_keeps_pending_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancelling reconfiguration must not cancel an in-progress save."""
    stick, node = await make_cached_stick(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    waiting = asyncio.Event()
    old_save = node._node_cache.save_cache
    wait_save = node._wait_cache_save

    async def delayed_save(rewrite: bool = False) -> None:
        started.set()
        await release.wait()
        await old_save(rewrite)

    async def record_wait() -> None:
        waiting.set()
        await wait_save()

    monkeypatch.setattr(node._node_cache, "save_cache", delayed_save)
    monkeypatch.setattr(node, "_wait_cache_save", record_wait)
    node._set_cache("key", "value")
    await node.save_cache()
    await asyncio.wait_for(started.wait(), 1)
    waiting.clear()
    change = asyncio.create_task(stick.reconfigure_cache(enabled=False))
    await asyncio.wait_for(waiting.wait(), 1)
    change.cancel()
    with pytest.raises(asyncio.CancelledError):
        await change
    assert stick.cache_enabled
    assert node._cache_save_task is not None
    assert not node._cache_save_task.cancelled()
    release.set()
    await asyncio.wait_for(stick.reconfigure_cache(enabled=False), 2)
    assert "key;value" in (tmp_path / f"{MAC}.cache").read_text()


@pytest.mark.asyncio
async def test_cache_reconfiguration_reenables_loaded_nodes(tmp_path: Path) -> None:
    """Re-enabling caching initializes both registry and loaded node caches."""
    stick, node = await make_cached_stick(tmp_path)
    await stick.reconfigure_cache(enabled=False)
    destination = tmp_path / "new"
    await stick.reconfigure_cache(
        enabled=True, folder=str(destination), create_root_folder=True
    )
    node._set_cache("key", "value")
    await node.save_cache(trigger_only=False)
    await network_for(stick)._register.update_network_nodetype(
        LINKED_MAC, NodeType.CIRCLE
    )
    assert "key;value" in (destination / f"{MAC}.cache").read_text()
    assert f"{LINKED_MAC};CIRCLE" in (destination / "nodetype.cache").read_text()


@pytest.mark.asyncio
async def test_existing_registry_entry_is_saved_after_folder_change(
    tmp_path: Path,
) -> None:
    """Unchanged registry entries still need saving in the new folder."""
    stick, _ = await make_cached_stick(tmp_path)
    register = network_for(stick)._register
    await register.update_network_nodetype(LINKED_MAC, NodeType.CIRCLE)
    destination = tmp_path / "new"
    destination.mkdir()
    await stick.reconfigure_cache(folder=str(destination))
    await register.update_network_nodetype(LINKED_MAC, NodeType.CIRCLE)
    assert f"{LINKED_MAC};CIRCLE" in (destination / "nodetype.cache").read_text()


@pytest.mark.asyncio
async def test_cache_setters_reject_changes_after_initialization(
    tmp_path: Path,
) -> None:
    """Runtime changes must use the async operation."""
    stick, node = await make_cached_stick(tmp_path)
    with pytest.raises(CacheError, match="reconfigure_cache"):
        stick.cache_enabled = False
    with pytest.raises(CacheError, match="reconfigure_cache"):
        stick.cache_folder = str(tmp_path / "other")
    with pytest.raises(CacheError, match="reconfigure_cache"):
        node.cache_folder = str(tmp_path / "other")


@pytest.mark.asyncio
async def test_pair_starts_discovery_after_initially_offline_stick(  # noqa: PLR0915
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
            _set_cache_lock=Mock(),
        )
        for mac in (MAC, LINKED_MAC)
    }

    async def get_node_details(mac: str, ping_first: bool) -> tuple[Any, None]:
        assert not ping_first
        node_type = NodeType.CIRCLE_PLUS if mac == MAC else NodeType.CIRCLE
        return SimpleNamespace(node_type=node_type), None

    controller.get_node_details.side_effect = get_node_details
    ping = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(NodePingRequest, "send", ping)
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

    monkeypatch.setattr(CirclePlusScanRequest, "send", scan)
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
    register = network_for(stick)._register
    assert register._mac_nc == MAC.encode()
    registration_task = register._registration_task
    assert registration_task is not None
    await asyncio.wait_for(registration_task, timeout=2)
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
@pytest.mark.parametrize("ack_id", [b"00F1", b"00E2", None, StickError])
async def test_circle_plus_initialize_sets_time_broadcast_interval(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ack_id: bytes | type[StickError] | None,
) -> None:
    """Initializing sends the time broadcast interval, without depending on it."""
    reply: Mock | type[StickError] | None = StickError
    if ack_id is None:
        reply = None
    elif isinstance(ack_id, bytes):
        reply = Mock(spec=NodeResponse, ack_id=ack_id)
    controller = SimpleNamespace(
        send=AsyncMock(side_effect=[reply]),
        subscribe_to_messages=AsyncMock(),
    )
    node = PlugwiseCirclePlus(MAC, NodeType.CIRCLE_PLUS, controller, AsyncMock())
    monkeypatch.setattr(
        circle.PlugwiseCircle, "initialize", AsyncMock(return_value=True)
    )

    assert await node.initialize()

    request = controller.send.await_args.args[0]
    assert request.serialize()[4:-6] == f"004A{MAC}3C01".encode()
    assert ("Failed to set the time broadcast interval" in caplog.text) is (
        ack_id != b"00F1"
    )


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
    network._nodes[MAC] = cast(PlugwiseNode, node)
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
    monkeypatch.setattr(node, "_set_time_broadcast_interval", AsyncMock())

    def response(gain_a: float) -> Any:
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
    assert_state(True, getattr(node, "initialized"))  # type: ignore[unreachable]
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
async def test_concurrent_initialization_waits_for_cache_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent callers must not report success before the cache is saved."""
    controller = SimpleNamespace(send=AsyncMock(), subscribe_to_messages=AsyncMock())
    node = circle.PlugwiseCircle(MAC, NodeType.CIRCLE, controller, AsyncMock())
    node._loaded = True
    node._calibration = Mock()
    node._node_cache.update_state("test", "value")
    node._clock_synchronize_task = Mock(done=Mock(return_value=False))
    monkeypatch.setattr(node, "clock_synchronize", AsyncMock(return_value=True))
    monkeypatch.setattr(node, "skip_update", Mock(return_value=False))
    started = asyncio.Event()
    finish = asyncio.Event()

    async def save_cache(**kwargs: bool) -> None:
        if not started.is_set():
            started.set()
            await finish.wait()
            raise CacheError("disk full")

    monkeypatch.setattr(node, "save_cache", save_cache)
    first = asyncio.create_task(node.initialize())
    await asyncio.wait_for(started.wait(), timeout=2)
    second = asyncio.create_task(node.initialize())
    await asyncio.sleep(0)
    assert not second.done()
    finish.set()

    with pytest.raises(CacheError):
        await first
    assert await second
    assert node.initialized


@pytest.mark.asyncio
async def test_feature_subscriber_can_call_load_during_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feature updates raised while locked must not deadlock a subscriber."""
    controller = SimpleNamespace(send=AsyncMock(), subscribe_to_messages=AsyncMock())
    node = PlugwiseCirclePlus(MAC, NodeType.CIRCLE_PLUS, controller, AsyncMock())
    node.cache_enabled = True
    node._calibration = Mock()
    node._clock_synchronize_task = Mock(done=Mock(return_value=False))
    updates: list[tuple[str, bool]] = []

    async def publish(state: str) -> bool:
        await node.publish_feature_update_to_subscribers(NodeFeature.RELAY, state)
        return True

    async def subscriber(feature: NodeFeature, state: str) -> None:
        updates.append((state, await node.load()))

    node.subscribe_to_feature_update(subscriber, (NodeFeature.RELAY,))
    monkeypatch.setattr(node, "_load_from_cache", lambda: publish("cache"))
    monkeypatch.setattr(node, "clock_synchronize", lambda: publish("clock"))
    monkeypatch.setattr(node, "_relay_init_get", AsyncMock())
    monkeypatch.setattr(node, "_set_time_broadcast_interval", AsyncMock())

    assert await asyncio.wait_for(node.load(), timeout=2)
    assert updates == [("cache", True), ("clock", True)]


@pytest.mark.asyncio
async def test_circle_plus_loaded_subscriber_can_call_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A LOADED subscriber calling load() must not deadlock or repeat the event."""
    controller = SimpleNamespace(send=AsyncMock(), subscribe_to_messages=AsyncMock())
    events: list[bool] = []

    async def loaded_callback(event: NodeEvent, mac: str) -> None:
        events.append(await node.load())

    node = PlugwiseCirclePlus(MAC, NodeType.CIRCLE_PLUS, controller, loaded_callback)
    node._available = True
    monkeypatch.setattr(
        node, "node_info_update", AsyncMock(return_value=node.node_info)
    )
    monkeypatch.setattr(node, "initialize", AsyncMock(return_value=True))

    assert await asyncio.wait_for(node.load(), timeout=2)
    assert events == [True]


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
