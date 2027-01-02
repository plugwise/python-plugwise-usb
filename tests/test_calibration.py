"""Tests for Circle energy calibration."""

from collections.abc import Callable
from math import inf, nan
from typing import Any, cast

from plugwise_usb.api import NodeEvent, NodeType
from plugwise_usb.connection import StickController
from plugwise_usb.messages.requests import PlugwiseRequest
from plugwise_usb.messages.responses import EnergyCalibrationResponse, PlugwiseResponse
from plugwise_usb.nodes import circle
from plugwise_usb.nodes.circle import CIRCLE_FEATURES, PlugwiseCircle
import pytest

MAC = "0123456789ABCDEF"


class ResponseController:
    """Controller that returns queued responses to node requests."""

    async def send(
        self, request: PlugwiseRequest, suppress_node_errors: bool = True
    ) -> PlugwiseResponse | None:
        """Return no response; calibration requests are replaced in focused tests."""
        return None

    async def subscribe_to_messages(
        self, *args: Any, **kwargs: Any
    ) -> Callable[[], None]:
        """Return a no-op unsubscribe callback."""
        return lambda: None


def _make_node() -> PlugwiseCircle:
    async def loaded_callback(event: NodeEvent, mac: str) -> None:
        return None

    node = PlugwiseCircle(
        MAC,
        NodeType.CIRCLE,
        cast(StickController, ResponseController()),
        loaded_callback,
    )
    node._features = CIRCLE_FEATURES
    node._loaded = True
    return node


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_value", [nan, inf, -inf])
@pytest.mark.parametrize("invalid_field", range(4))
async def test_calibration_update_state_rejects_non_finite_values(
    invalid_field: int, invalid_value: float
) -> None:
    """Do not accept or forward any calibration containing a non-finite value."""
    values = [1.0, 2.0, 3.0, 4.0]
    values[invalid_field] = invalid_value
    node = _make_node()

    gain_a, gain_b, off_noise, off_tot = values
    assert not await node._calibration_update_state(gain_a, gain_b, off_noise, off_tot)
    assert node._calibration is None
    assert node._energy_counters.calibration is None


@pytest.mark.asyncio
async def test_calibration_update_state_accepts_finite_values() -> None:
    """Accept and forward finite calibration values."""
    node = _make_node()

    assert await node._calibration_update_state(1.0, 2.0, 3.0, 4.0)
    assert node._calibration is node._energy_counters.calibration
    assert node._calibration is not None
    assert node._calibration.gain_a == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_value", ["nan", "inf", "-inf", "not-a-number"])
async def test_calibration_cache_rejects_invalid_value(
    monkeypatch: pytest.MonkeyPatch, invalid_value: str
) -> None:
    """Treat non-finite or malformed cached calibration as missing."""
    cached_values = {
        circle.CACHE_CALIBRATION_GAIN_A: invalid_value,
        circle.CACHE_CALIBRATION_GAIN_B: "2.0",
        circle.CACHE_CALIBRATION_NOISE: "3.0",
        circle.CACHE_CALIBRATION_TOT: "4.0",
    }
    node = _make_node()
    monkeypatch.setattr(node, "_get_cache", cached_values.get)

    assert not await node._calibration_load_from_cache()
    assert node._calibration is None


@pytest.mark.asyncio
async def test_calibration_update_reports_non_finite_response_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not report a device response with infinite calibration as successful."""

    class CalibrationRequest:
        def __init__(self, *_args: Any) -> None:
            pass

        async def send(self) -> Any:
            return type(
                "CalibrationResponse",
                (),
                {
                    "gain_a": 1.0,
                    "gain_b": 2.0,
                    "off_noise": 3.0,
                    "off_tot": inf,
                    "timestamp": None,
                    "all_ff": False,
                },
            )()

    node = _make_node()
    monkeypatch.setattr(circle, "EnergyCalibrationRequest", CalibrationRequest)

    assert not await node.calibration_update()
    assert node._calibration is None
    assert node._energy_counters.calibration is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "expected_success"),
    [
        (b"FFFFFFFF" * 4, True),
        (b"ffffffff" * 4, True),
        (b"FFFFFFFF" * 3 + b"3F800000", False),
        (b"7FC00000" * 4, False),
    ],
)
async def test_all_ff_calibration_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fields: bytes,
    expected_success: bool,
) -> None:
    """Only an all-FF response uses temporary neutral calibration."""
    data = b"00270008" + MAC.encode() + fields
    response = EnergyCalibrationResponse()
    response.deserialize(
        b"\x05\x05\x03\x03" + data + response.calculate_checksum(data) + b"\r\n"
    )

    class CalibrationRequest:
        def __init__(self, *_args: Any) -> None:
            pass

        async def send(self) -> EnergyCalibrationResponse:
            return response

    node = _make_node()
    node._cache_enabled = True
    monkeypatch.setattr(circle, "EnergyCalibrationRequest", CalibrationRequest)

    assert await node.calibration_update() is expected_success
    if expected_success:
        assert node._calibration is node._energy_counters.calibration
        assert node._calc_watts(56, 8, 13) == pytest.approx(14.9273301)
        assert "approximate uncalibrated power and energy" in caplog.text
        assert node._get_cache(circle.CACHE_CALIBRATION_GAIN_A) is None
    else:
        assert node._calibration is None
        assert node._energy_counters.calibration is None
