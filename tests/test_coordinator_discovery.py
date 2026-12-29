"""Tests for coordinator discovery results."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from plugwise_usb import Stick
from plugwise_usb.network import StickNetwork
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
    discover_coordinator.assert_awaited_once_with(load=True)
    start.assert_not_awaited()
