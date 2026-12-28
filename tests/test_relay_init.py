"""Tests for Circle relay initialization configuration."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from plugwise_usb.api import NodeEvent, NodeType, RelayConfig
from plugwise_usb.exceptions import NodeError
from plugwise_usb.messages.requests import PlugwiseRequest
from plugwise_usb.messages.responses import (
    CircleRelayInitStateResponse,
    NodeAckResponse,
    NodeAckResponseType,
    PlugwiseResponse,
)
from plugwise_usb.nodes.circle import CIRCLE_FEATURES, PlugwiseCircle
from plugwise_usb.nodes.helpers import EnergyCalibration
from plugwise_usb.nodes.node import PlugwiseBaseNode
import pytest

MAC = "0123456789ABCDEF"


class ResponseController:
    """Controller that returns queued responses to node requests."""

    def __init__(self, responses: list[PlugwiseResponse | None]) -> None:
        """Initialize the response queue."""
        self.responses = responses

    async def send(
        self, request: PlugwiseRequest, suppress_node_errors: bool = True
    ) -> PlugwiseResponse | None:
        """Return the next queued response."""
        if self.responses:
            return self.responses.pop(0)
        return None

    async def subscribe_to_messages(
        self, *args: Any, **kwargs: Any
    ) -> Callable[[], None]:
        """Return a no-op unsubscribe callback."""
        return lambda: None


def _make_node(controller: Any) -> PlugwiseCircle:
    async def loaded_callback(event: NodeEvent, mac: str) -> None:
        return None

    node = PlugwiseCircle(MAC, NodeType.CIRCLE, controller, loaded_callback)
    node._features = CIRCLE_FEATURES
    node._loaded = True
    return node


def _state_response(is_set: bool, state: int) -> CircleRelayInitStateResponse:
    response = CircleRelayInitStateResponse()
    response.is_get.deserialize(b"01" if is_set else b"00")
    response.relay.deserialize(f"{state:02X}".encode())
    return response


def _ack_response(ack_type: NodeAckResponseType) -> NodeAckResponse:
    response = NodeAckResponse()
    response._node_ack_type.deserialize(ack_type.value)
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_set", "state", "expected"),
    [
        (False, 1, True),
        (True, 1, None),
        (False, 2, None),
    ],
)
async def test_relay_init_get_validates_response(
    is_set: bool, state: int, expected: bool | None
) -> None:
    """Accept only valid GET responses and preserve prior state otherwise."""
    node = _make_node(ResponseController([_state_response(is_set, state)]))
    node._relay_config = RelayConfig(init_state=True)

    assert await node._relay_init_get() is expected
    if expected is None:
        assert node._relay_config.init_state is True
    else:
        assert node._relay_config.init_state is expected


@pytest.mark.asyncio
async def test_relay_init_get_ack_leaves_state_unknown() -> None:
    """A generic ACK does not imply a relay-init state."""
    node = _make_node(
        ResponseController([_ack_response(NodeAckResponseType.DEFAULT_ACK)])
    )
    node._relay_config = RelayConfig(init_state=True)

    assert await node._relay_init_get() is None
    assert node.relay_config.init_state is True


@pytest.mark.asyncio
async def test_initialize_continues_and_flushes_cache_when_relay_state_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unknown relay-init state does not block node initialization or cache writes."""
    node = _make_node(
        ResponseController([_ack_response(NodeAckResponseType.DEFAULT_ACK)])
    )
    node.cache_folder = str(tmp_path)
    node.cache_enabled = True
    node._set_cache("firmware", "2024-1-1-0-0-0")
    await node._node_cache.initialize_cache()
    node._calibration = EnergyCalibration(1.0, 1.0, 0.0, 0.0)
    monkeypatch.setattr(node, "clock_synchronize", _successful_clock_sync)
    monkeypatch.setattr(node, "skip_update", lambda *_args: False)

    async def wait_forever() -> None:
        await asyncio.Event().wait()

    clock_task = asyncio.create_task(wait_forever())
    node._clock_synchronize_task = clock_task
    try:
        assert await node.initialize()
        assert node._initialized
        assert node.relay_config.init_state is None
        assert (tmp_path / f"{MAC}.cache").read_text(
            encoding="utf-8"
        ) == "firmware;2024-1-1-0-0-0\n"
    finally:
        clock_task.cancel()
        with suppress(asyncio.CancelledError):
            await clock_task


async def _successful_clock_sync() -> bool:
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("use_state_response", [False, True])
@pytest.mark.parametrize("state", [False, True])
async def test_set_relay_init_accepts_supported_success_responses(
    use_state_response: bool, state: bool
) -> None:
    """Handle either the state response or the generic ACK for a successful set."""
    response: PlugwiseResponse
    if use_state_response:
        response = _state_response(is_set=True, state=int(state))
    else:
        response = _ack_response(NodeAckResponseType.DEFAULT_ACK)
    node = _make_node(ResponseController([response]))

    assert await node.set_relay_init(state) is state
    assert node.relay_config.init_state is state


@pytest.mark.asyncio
@pytest.mark.parametrize("response_kind", ["no_response", "negative_ack"])
async def test_set_relay_init_raises_on_failure_without_returning_stale_state(
    response_kind: str,
) -> None:
    """Report failed writes rather than returning the previously cached value."""
    response = (
        None
        if response_kind == "no_response"
        else _ack_response(NodeAckResponseType.DEFAULT_FAIL)
    )
    node = _make_node(ResponseController([response]))
    node._relay_config = RelayConfig(init_state=True)

    with pytest.raises(NodeError):
        await node.set_relay_init(False)
    assert node.relay_config.init_state is True


@pytest.mark.asyncio
async def test_set_relay_init_rejects_response_for_get_operation() -> None:
    """Reject a GET response when the request was configuring the setting."""
    node = _make_node(ResponseController([_state_response(is_set=False, state=1)]))

    with pytest.raises(NodeError, match="expected set"):
        await node.set_relay_init(True)


@pytest.mark.asyncio
async def test_set_relay_init_requires_loaded_node() -> None:
    """Require a loaded node before issuing a relay-init request."""
    node = _make_node(ResponseController([]))
    node._loaded = False

    with pytest.raises(NodeError):
        await node.set_relay_init(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("relay_init_loaded", "expected"),
    [(True, True), (False, False)],
)
async def test_circle_cache_load_result_reflects_relay_init_cache(
    monkeypatch: pytest.MonkeyPatch, relay_init_loaded: bool, expected: bool
) -> None:
    """Report cache loading as complete only when relay-init state loaded."""
    node = _make_node(ResponseController([]))

    async def cache_loaded(*_args: Any) -> bool:
        return True

    async def relay_init_cache_loaded() -> bool:
        return relay_init_loaded

    monkeypatch.setattr(PlugwiseBaseNode, "_load_from_cache", cache_loaded)
    monkeypatch.setattr(node, "_calibration_load_from_cache", cache_loaded)
    monkeypatch.setattr(node, "_energy_log_records_load_from_cache", cache_loaded)
    monkeypatch.setattr(node, "_relay_load_from_cache", cache_loaded)
    monkeypatch.setattr(node, "_relay_init_load_from_cache", relay_init_cache_loaded)

    assert await node._load_from_cache() is expected


@pytest.mark.asyncio
async def test_relay_init_cache_rejects_invalid_boolean_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not turn malformed cache values into an OFF state."""
    node = _make_node(ResponseController([]))

    async def should_not_update(state: bool) -> None:
        raise AssertionError(f"Unexpected cached state: {state}")

    monkeypatch.setattr(node, "_get_cache", lambda _key: "invalid")
    monkeypatch.setattr(node, "_relay_init_update_state", should_not_update)

    assert not await node._relay_init_load_from_cache()
