"""Base class for plugwise node publisher."""

from __future__ import annotations

from asyncio import gather
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from ...api import NodeFeature


@dataclass
class NodeFeatureSubscription:
    """Subscription registration details for node feature."""

    callback_fn: Callable[[NodeFeature, Any], Coroutine[Any, Any, None]]
    features: tuple[NodeFeature, ...]


@dataclass
class DeferredFeatureUpdates:
    """Feature updates held back until a publisher releases its locks."""

    publisher: FeaturePublisher
    updates: list[tuple[NodeFeature, Any]] = field(default_factory=list)
    closed: bool = False


# Task context, so only updates raised by the deferring call are held back
_DEFERRED_UPDATES: ContextVar[DeferredFeatureUpdates | None] = ContextVar(
    "deferred_feature_updates", default=None
)


class FeaturePublisher:
    """Base Class to call awaitable of subscription when event happens."""

    def __init__(self) -> None:
        """Initialize FeaturePublisher Class."""
        self._feature_update_subscribers: dict[
            Callable[[], None],
            NodeFeatureSubscription,
        ] = {}

    def subscribe_to_feature_update(
        self,
        node_feature_callback: Callable[[NodeFeature, Any], Coroutine[Any, Any, None]],
        features: tuple[NodeFeature, ...],
    ) -> Callable[[], None]:
        """Subscribe callback when specified NodeFeature state updates.

        Returns the function to be called to unsubscribe later.
        """

        def remove_subscription() -> None:
            """Remove stick feature subscription."""
            self._feature_update_subscribers.pop(remove_subscription)

        self._feature_update_subscribers[remove_subscription] = NodeFeatureSubscription(
            node_feature_callback,
            features,
        )
        return remove_subscription

    @asynccontextmanager
    async def defer_feature_updates(self) -> AsyncIterator[None]:
        """Publish feature updates of the enclosed code after it has finished.

        Wrap this around a lock, so subscribers can call back into the locked code.
        """
        current = _DEFERRED_UPDATES.get()
        if current is not None and current.publisher is self and not current.closed:
            yield
            return

        deferred = DeferredFeatureUpdates(self)
        token = _DEFERRED_UPDATES.set(deferred)
        try:
            yield
        finally:
            deferred.closed = True
            _DEFERRED_UPDATES.reset(token)
            for feature, state in deferred.updates:
                await self.publish_feature_update_to_subscribers(feature, state)

    async def publish_feature_update_to_subscribers(
        self,
        feature: NodeFeature,
        state: Any,
    ) -> None:
        """Publish feature to applicable subscribers."""
        deferred = _DEFERRED_UPDATES.get()
        if deferred is not None and deferred.publisher is self and not deferred.closed:
            deferred.updates.append((feature, state))
            return

        callback_list: list[Coroutine[Any, Any, None]] = []
        for node_feature_subscription in list(
            self._feature_update_subscribers.values()
        ):
            if feature in node_feature_subscription.features:
                callback_list.append(
                    node_feature_subscription.callback_fn(feature, state)
                )
        if len(callback_list) > 0:
            await gather(*callback_list)
