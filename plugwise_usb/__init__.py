"""Main stick object to control associated plugwise plugs.

Use of this source code is governed by the MIT license found
in the LICENSE file.
"""

from __future__ import annotations

from asyncio import Lock, get_running_loop
from collections.abc import Callable, Coroutine
from datetime import datetime
from functools import wraps
import logging
from typing import Any, Final, TypeVar, cast

from .api import NodeEvent, PlugwiseNode, StickEvent
from .connection import StickController
from .exceptions import (
    CacheError,
    MessageError,
    NodeError,
    PlugwiseException,
    StickError,
    SubscriptionError,
)
from .network import NodeEventSubscribers, StickNetwork

FuncT = TypeVar("FuncT", bound=Callable[..., Any])

NOT_INITIALIZED_STICK_ERROR: Final[StickError] = StickError(
    "Cannot load nodes when network is not initialized"
)
_LOGGER = logging.getLogger(__name__)


def raise_not_connected(func: FuncT) -> FuncT:
    """Validate existence of an active connection to Stick. Raise StickError when there is no active connection."""

    @wraps(func)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        if not args[0].is_connected:
            raise StickError("Not connected to USB-Stick, connect to USB-stick first.")
        return func(*args, **kwargs)

    return cast(FuncT, decorated)


def raise_not_initialized(func: FuncT) -> FuncT:
    """Validate if active connection is initialized. Raise StickError when not initialized."""

    @wraps(func)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        if not args[0].is_initialized:
            raise StickError(
                "Connection to USB-Stick is not initialized, "
                + "initialize USB-stick first."
            )
        return func(*args, **kwargs)

    return cast(FuncT, decorated)


class Stick:
    """Plugwise connection stick."""

    def __init__(self, port: str | None = None, cache_enabled: bool = True) -> None:
        """Initialize Stick."""
        self._loop = get_running_loop()
        self._controller = StickController()
        self._network: StickNetwork | None = None
        self._node_event_subscribers: NodeEventSubscribers = {}
        self._cache_enabled = cache_enabled
        self._cache_config_lock = Lock()
        self._port = port
        self._cache_folder: str = ""
        self._create_root_cache_folder = False

    @property
    def cache_folder(self) -> str:
        """Path to store cached data."""
        return self._cache_folder

    @cache_folder.setter
    def cache_folder(self, cache_folder: str) -> None:
        """Set path to store cached data."""
        if cache_folder == self._cache_folder:
            return
        if self._network is not None:
            raise CacheError("Use reconfigure_cache() after initialization")
        self._cache_folder = cache_folder

    @property
    def cache_enabled(self) -> bool:
        """Indicates if caching is active."""
        return self._cache_enabled

    @cache_enabled.setter
    def cache_enabled(self, enable: bool = True) -> None:
        """Enable or disable usage of cache."""
        if enable != self._cache_enabled and self._network is not None:
            raise CacheError("Use reconfigure_cache() after initialization")
        self._cache_enabled = enable

    async def reconfigure_cache(
        self,
        *,
        folder: str | None = None,
        enabled: bool | None = None,
        create_root_folder: bool | None = None,
    ) -> None:
        """Change cache settings safely while the network is active."""
        async with self._cache_config_lock:
            new_folder = self._cache_folder if folder is None else folder
            new_enabled = self._cache_enabled if enabled is None else enabled
            create_folder = (
                self._create_root_cache_folder
                if create_root_folder is None
                else create_root_folder
            )
            if self._network is not None:
                await self._network.reconfigure_cache(
                    new_folder, new_enabled, create_folder
                )
            self._cache_folder = new_folder
            self._cache_enabled = new_enabled
            self._create_root_cache_folder = create_folder

    @property
    def nodes(self) -> dict[str, PlugwiseNode]:
        """Dictionary with all discovered and supported plugwise devices with the MAC address as their key."""
        if self._network is None:
            return {}
        return self._network.nodes

    @property
    def is_connected(self) -> bool:
        """Current connection state to USB-Stick."""
        return self._controller.is_connected

    @property
    def is_initialized(self) -> bool:
        """Current initialization state of USB-Stick connection."""
        return self._controller.is_initialized

    @property
    def joined_nodes(self) -> int | None:
        """Total number of nodes registered to Circle+ including Circle+ itself."""
        if (
            not self._controller.is_connected
            or self._network is None
            or self._network.registry is None
        ):
            return None
        return len(self._network.registry) + 1

    @property
    def firmware(self) -> datetime | None:
        """Firmware of USB-Stick."""
        return self._controller.firmware_stick

    @property
    def hardware(self) -> str | None:
        """Hardware of USB-Stick."""
        return self._controller.hardware_stick

    @property
    def mac_stick(self) -> str | None:
        """MAC address of USB-Stick.

        Returns None when the connection to the Stick fails.
        """
        return self._controller.mac_stick

    @property
    def mac_coordinator(self) -> str | None:
        """MAC address of the network coordinator (Circle+).

        Returns none when there is no connection, not paired, not present in the network.
        """
        return self._controller.mac_coordinator

    @property
    def name(self) -> str | None:
        """Return name of Stick.

        Returns None when the connection to the Stick fails.
        """
        return self._controller.stick_name

    @property
    def network_discovered(self) -> bool:
        """Indicate if discovery of network is active. Raises StickError is connection is missing."""
        if self._network is None:
            return False
        return self._network.is_running

    @property
    def network_state(self) -> bool:
        """Indicate state of the Plugwise network."""
        if not self._controller.is_connected:
            return False
        return self._controller.network_online

    @property
    def network_id(self) -> int | None:
        """Network id of the Plugwise network. Raises StickError is connection is missing."""
        return self._controller.network_id

    @property
    def port(self) -> str | None:
        """Return currently configured port to USB-Stick."""
        return self._port

    @port.setter
    def port(self, port: str) -> None:
        """Path to serial port of USB-Stick."""
        if self._controller.is_connected and port != self._port:
            raise StickError("Unable to change port while connected. Disconnect first")

        self._port = port

    async def set_energy_intervals(
        self, mac: str, cons_interval: int, prod_interval: int
    ) -> bool:
        """Configure the energy logging interval settings."""
        if self._network is None:
            raise StickError("Network is not initialized")
        try:
            await self._network.set_energy_intervals(mac, cons_interval, prod_interval)
        except (MessageError, NodeError, ValueError) as exc:
            raise NodeError(f"{exc}") from exc
        return True

    async def clear_cache(self) -> None:
        """Clear current cache."""
        if self._network is not None:
            await self._network.clear_cache()

    def subscribe_to_stick_events(
        self,
        stick_event_callback: Callable[[StickEvent], Coroutine[Any, Any, None]],
        events: tuple[StickEvent],
    ) -> Callable[[], None]:
        """Subscribe callback when specified StickEvent occurs.

        Returns the function to be called to unsubscribe later.
        """
        return self._controller.subscribe_to_stick_events(
            stick_event_callback,
            events,
        )

    @raise_not_initialized
    def subscribe_to_node_events(
        self,
        node_event_callback: Callable[[NodeEvent, str], Coroutine[Any, Any, None]],
        events: tuple[NodeEvent, ...],
    ) -> Callable[[], None]:
        """Subscribe callback to be called when specific NodeEvent occurs.

        Returns the function to be called to unsubscribe later.
        """
        if self._network is None:
            raise SubscriptionError(
                "Unable to subscribe to node events without network connection initialized"
            )
        return self._network.subscribe_to_node_events(
            node_event_callback,
            events,
        )

    def _validate_node_discovery(self) -> None:
        """Validate if network discovery is running.

        Raises StickError if network is not active.
        """
        if self._network is None or not self._network.is_running:
            raise StickError("Plugwise network node discovery is not active.")

    async def setup(self, discover: bool = True, load: bool = True) -> None:
        """Fully connect, initialize USB-Stick and discover all connected nodes."""
        if not self.is_connected:
            await self.connect()
        if not self.is_initialized:
            await self.initialize()
        if not self.network_state:
            return
        if discover:
            await self.start_network()
            await self.discover_coordinator()
            await self.discover_nodes()
        if load:
            await self.load_nodes()

    async def connect(self, port: str | None = None) -> None:
        """Connect to USB-Stick. Raises StickError if connection fails."""
        if self._controller.is_connected:
            raise StickError(
                f"Already connected to {self._port}, "
                + "Close existing connection before (re)connect."
            )

        if port is not None:
            self._port = port

        if self._port is None:
            raise StickError(
                "Unable to connect. "
                + "Path to USB-Stick is not defined, set port property first"
            )

        await self._controller.connect_to_stick(
            self._port,
        )

    @raise_not_connected
    @raise_not_initialized
    async def plus_unpair_request(self) -> None:
        """Unpair the Stick from its network.

        The Plus-device is not reset. Raises NodeError when unpairing fails.
        """
        await self._controller.unpair_stick()
        _LOGGER.info("The Stick has been unpaired")
        await self._discard_network()

    async def _discard_network(self) -> None:
        """Stop and forget the network of a previous coordinator."""
        if (network := self._network) is None:
            return
        self._network = None
        # Subscriptions carry over to the next network
        self._node_event_subscribers = network.node_event_subscribers
        try:
            try:
                await network.stop()
            finally:
                await network.clear_cache()
        except (CacheError, OSError) as exc:
            _LOGGER.warning("Failed to clean up the cache of the old network: %s", exc)

    async def _create_network(self) -> StickNetwork:
        network = StickNetwork(self._controller)
        network.node_event_subscribers = self._node_event_subscribers
        network.cache_folder = self._cache_folder
        network.cache_folder_create = self._create_root_cache_folder
        network.cache_enabled = self._cache_enabled
        self._network = network
        if self._cache_enabled:
            await network.initialize_cache()
        return network

    async def plus_pair_request(self, mac: str) -> bool:
        """Pair a Plus device and start network discovery.

        Return False if pairing or initial discovery fails. Registry scanning
        and any retries for failed node loads continue in the background.
        """
        if not await self._controller.pair_plus_device(mac):
            return False

        _LOGGER.info("Pairing of Plus-device %s succeeded; starting discovery", mac)
        try:
            if not await self.initialize(
                create_root_cache_folder=self._create_root_cache_folder
            ):
                _LOGGER.warning(
                    "Pairing of Plus-device %s succeeded, but the network is offline",
                    mac,
                )
                return False
            if self.mac_coordinator != mac:
                _LOGGER.warning(
                    "Pairing of Plus-device %s succeeded, but the Stick reports "
                    "coordinator %s",
                    mac,
                    self.mac_coordinator,
                )
                return False
            if not await self._controller.set_plus_device_clock(mac):
                _LOGGER.warning("Failed to set the internal clock of %s", mac)
            if not await self.discover_nodes(load=True):
                _LOGGER.warning(
                    "Pairing of Plus-device %s succeeded, but discovery or initial "
                    "node loading failed",
                    mac,
                )
                return False
        except PlugwiseException:
            _LOGGER.exception(
                "Pairing of Plus-device %s succeeded, but discovery failed", mac
            )
            raise
        return True

    @raise_not_connected
    async def initialize(self, create_root_cache_folder: bool | None = None) -> bool:
        """Initialize connection to USB-Stick."""
        if create_root_cache_folder is not None:
            self._create_root_cache_folder = create_root_cache_folder
        await self._controller.initialize_stick()
        coordinator = self._controller.mac_coordinator
        if self._network is not None and self._network.mac_coordinator != coordinator:
            await self._discard_network()
        # Check if network is offline = StickInitShortResponse
        if coordinator is None:
            return False

        if self._network is None:
            await self._create_network()

        return True

    @raise_not_connected
    @raise_not_initialized
    async def start_network(self) -> None:
        """Start zigbee network."""
        if self.mac_coordinator is None:
            raise StickError("Cannot start network without a paired coordinator")
        network = self._network or await self._create_network()
        await network.start()

    @raise_not_connected
    @raise_not_initialized
    async def load_nodes(self) -> bool:
        """Load all discovered nodes."""
        if self._network is None:
            raise NOT_INITIALIZED_STICK_ERROR
        if not self._network.is_running:
            raise StickError("Cannot load nodes when network is not started")
        return await self._network.discover_nodes(load=True)

    @raise_not_connected
    @raise_not_initialized
    async def discover_coordinator(self, load: bool = False) -> bool:
        """Discover the network coordinator."""
        if self._network is None:
            raise NOT_INITIALIZED_STICK_ERROR
        discovered = await self._network.discover_network_coordinator(load=load)
        if not discovered:
            _LOGGER.warning(
                "Failed to discover network coordinator %s", self.mac_coordinator
            )
        return discovered

    @raise_not_connected
    @raise_not_initialized
    async def discover_nodes(self, load: bool = False) -> bool:
        """Start discovery and report the current discovery and load result."""
        if self._network is None:
            raise NOT_INITIALIZED_STICK_ERROR
        return await self._network.discover_nodes(load=load)

    @raise_not_connected
    @raise_not_initialized
    async def register_node(self, mac: str) -> bool:
        """Add node to plugwise network."""
        if self._network is None:
            return False

        try:
            return await self._network.register_node(mac)
        except NodeError as exc:
            raise NodeError(f"Unable to add Node ({mac}): {exc}") from exc

    @raise_not_connected
    @raise_not_initialized
    async def unregister_node(self, mac: str) -> None:
        """Remove node to plugwise network."""
        if self._network is None:
            return
        try:
            await self._network.unregister_node(mac)
        except MessageError as exc:
            raise NodeError(f"Unable to remove Node ({mac}): {exc}") from exc

    async def disconnect(self) -> None:
        """Disconnect from USB-Stick."""
        try:
            if self._network is not None:
                await self._network.stop()
        finally:
            await self._controller.disconnect_from_stick()
