"""Plugwise node devices."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import cast

from ..api import NodeEvent, NodeType, PlugwiseNode
from ..connection import StickController
from .circle import PlugwiseCircle
from .circle_plus import PlugwiseCirclePlus
from .scan import PlugwiseScan
from .sense import PlugwiseSense
from .stealth import PlugwiseStealth
from .switch import PlugwiseSwitch

__all__ = [
    "PlugwiseCircle",
    "PlugwiseCirclePlus",
    "PlugwiseScan",
    "PlugwiseSense",
    "PlugwiseStealth",
    "PlugwiseSwitch",
    "get_plugwise_node",
]


def get_plugwise_node(  # noqa: PLR0911
    mac: str,
    controller: StickController,
    loaded_callback: Callable[[NodeEvent, str], Awaitable[None]],
    node_type: NodeType,
) -> PlugwiseNode | None:
    """Return an initialized plugwise node class based on given the node type."""
    if node_type == NodeType.CIRCLE_PLUS:
        return cast(
            PlugwiseNode,
            PlugwiseCirclePlus(
                mac,
                node_type,
                controller,
                loaded_callback,
            ),
        )
    if node_type == NodeType.CIRCLE:
        return cast(
            PlugwiseNode,
            PlugwiseCircle(
                mac,
                node_type,
                controller,
                loaded_callback,
            ),
        )
    if node_type == NodeType.SWITCH:
        return cast(
            PlugwiseNode,
            PlugwiseSwitch(
                mac,
                node_type,
                controller,
                loaded_callback,
            ),
        )
    if node_type == NodeType.SENSE:
        return cast(
            PlugwiseNode,
            PlugwiseSense(
                mac,
                node_type,
                controller,
                loaded_callback,
            ),
        )
    if node_type == NodeType.SCAN:
        return cast(
            PlugwiseNode,
            PlugwiseScan(
                mac,
                node_type,
                controller,
                loaded_callback,
            ),
        )
    if node_type == NodeType.STEALTH:
        return cast(
            PlugwiseNode,
            PlugwiseStealth(
                mac,
                node_type,
                controller,
                loaded_callback,
            ),
        )
    return None
