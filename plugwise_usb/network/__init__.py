"""Plugwise network."""

# region - Imports

from __future__ import annotations

from asyncio import Lock, Task, create_task, gather, sleep
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
import logging
from typing import Any

from ..api import NodeEvent, NodeType, PlugwiseNode, StickEvent
from ..connection import StickController
from ..constants import (
    ENERGY_NODE_TYPES,
    NODE_RETRY_DISCOVER_INTERVAL,
    NODE_RETRY_LOAD_INTERVAL,
    UTF8,
)
from ..exceptions import CacheError, MessageError, NodeError, StickError, StickTimeout
from ..helpers.util import validate_mac
from ..messages.requests import CircleMeasureIntervalRequest, NodePingRequest
from ..messages.responses import (
    NODE_AWAKE_RESPONSE_ID,
    NODE_JOIN_ID,
    NODE_REJOIN_ID,
    NodeAwakeResponse,
    NodeJoinAvailableResponse,
    NodeRejoinResponse,
    NodeResponseType,
    PlugwiseResponse,
)
from ..nodes import get_plugwise_node
from .registry import StickNetworkRegister

_LOGGER = logging.getLogger(__name__)

type NodeEventSubscribers = dict[
    Callable[[], None],
    tuple[
        Callable[[NodeEvent, str], Coroutine[Any, Any, None]],
        tuple[NodeEvent, ...],
    ],
]
# endregion


class StickNetwork:
    """USB-Stick zigbee network class."""

    _event_subscriptions: dict[StickEvent, int] = {}

    def __init__(
        self,
        controller: StickController,
    ) -> None:
        """Initialize the USB-Stick zigbee network class."""
        self._controller = controller
        self._cache_lock = Lock()
        self.mac_coordinator = controller.mac_coordinator
        if self.mac_coordinator is None:
            raise StickError("Network coordinator MAC address is unavailable")
        self._register = StickNetworkRegister(
            bytes(self.mac_coordinator, encoding=UTF8),
            controller.send,
            self._cache_lock,
        )
        self._is_running: bool = False

        self._cache_folder: str = ""
        self._cache_enabled: bool = False
        self._cache_folder_create = False
        self._cache_configured = False

        self._discover: bool = False
        self._nodes: dict[str, PlugwiseNode] = {}
        self._awake_discovery: dict[str, datetime] = {}

        self.node_event_subscribers: NodeEventSubscribers = {}

        self._unsubscribe_stick_event: Callable[[], None] | None = None
        self._unsubscribe_node_awake: Callable[[], None] | None = None
        self._unsubscribe_node_join: Callable[[], None] | None = None
        self._unsubscribe_node_rejoin: Callable[[], None] | None = None

        self._discover_sed_tasks: dict[str, Task[bool]] = {}
        self._registry_stragglers: list[str] = []
        self._discover_stragglers_task: Task[None] | None = None
        self._load_stragglers_task: Task[None] | None = None

    # region - Properties

    @property
    def cache_enabled(self) -> bool:
        """Return usage of cache of network register."""
        return self._cache_enabled

    @cache_enabled.setter
    def cache_enabled(self, enable: bool = True) -> None:
        """Enable or disable usage of cache of network register."""
        if enable != self._cache_enabled and (
            self._cache_configured or self._is_running or self._cache_lock.locked()
        ):
            raise CacheError("Use Stick.reconfigure_cache() after initialization")
        self._register.cache_enabled = enable
        if self._cache_enabled != enable:
            for node in self._nodes.values():
                node.cache_enabled = enable
        self._cache_enabled = enable

    @property
    def cache_folder(self) -> str:
        """Path to cache data of network register."""
        return self._cache_folder

    @cache_folder.setter
    def cache_folder(self, cache_folder: str) -> None:
        """Set path to cache data of network register."""
        if cache_folder != self._cache_folder and (
            self._cache_configured or self._is_running or self._cache_lock.locked()
        ):
            raise CacheError("Use Stick.reconfigure_cache() after initialization")
        self._cache_folder = cache_folder
        self._register.cache_folder = cache_folder
        for node in self._nodes.values():
            node.cache_folder = cache_folder

    @property
    def cache_folder_create(self) -> bool:
        """Return if cache folder must be create when it does not exists."""
        return self._cache_folder_create

    @cache_folder_create.setter
    def cache_folder_create(self, enable: bool = True) -> None:
        """Enable or disable creation of cache folder."""
        self._cache_folder_create = enable

    async def initialize_cache(self) -> None:
        """Initialize the cache folder."""
        if not self._cache_enabled:
            raise CacheError("Unable to initialize cache, enable cache first.")
        await self._register.initialize_cache(self._cache_folder_create)
        self._cache_configured = True

    async def reconfigure_cache(
        self, folder: str, enabled: bool, create_folder: bool
    ) -> None:
        """Drain pending saves and switch all caches to a new configuration."""
        async with self._cache_lock:
            if (
                folder == self._cache_folder
                and enabled == self._cache_enabled
                and create_folder == self._cache_folder_create
            ):
                return
            commit_registry = await self._register._prepare_cache_reconfiguration(
                folder, enabled, create_folder
            )
            commit_nodes = [
                await node._prepare_cache_reconfiguration(
                    folder, enabled, create_folder
                )
                for node in self._nodes.values()
            ]
            commit_registry()
            for commit in commit_nodes:
                commit()
            self._cache_folder = folder
            self._cache_enabled = enabled
            self._cache_folder_create = create_folder
            self._cache_configured = True

    @property
    def controller_active(self) -> bool:
        """Return True if network controller (Circle+) is discovered and active."""
        if self._controller.mac_coordinator in self._nodes:
            return self._nodes[self._controller.mac_coordinator].available
        return False

    @property
    def is_running(self) -> bool:
        """Return state of network discovery."""
        return self._is_running

    @property
    def nodes(
        self,
    ) -> dict[str, PlugwiseNode]:
        """Dictionary with all discovered network nodes with the mac address as the key."""
        return self._nodes

    @property
    def registry(self) -> list[str]:
        """Return dictionary with all registered (joined) nodes."""
        return self._register.registry

    # endregion

    async def register_node(self, mac: str) -> bool:
        """Register node to Plugwise network."""
        try:
            await self._register.register_node(mac)
        except NodeError as exc:
            raise NodeError(f"{exc}") from exc
        return True

    async def clear_cache(self) -> None:
        """Clear register cache."""
        await self._register.clear_register_cache()

    async def unregister_node(self, mac: str) -> None:
        """Unregister node from current Plugwise network."""
        if not validate_mac(mac):
            raise NodeError(f"MAC {mac} invalid")

        node_to_remove = self._nodes[mac]
        try:
            await self._register.unregister_node(node_to_remove)
        except NodeError as exc:
            # Preserve precise failure cause from registry/reset/remove.
            raise MessageError(str(exc)) from exc
        except KeyError as exc:
            raise MessageError(f"Mac {mac} not registered, already deleted?") from exc

        await self._nodes[mac].unload()
        self._nodes.pop(mac)

    # region - Handle stick connect/disconnect events
    def _subscribe_to_protocol_events(self) -> None:
        """Subscribe to events from protocol."""
        self._unsubscribe_stick_event = self._controller.subscribe_to_stick_events(
            self._handle_stick_event,
            (StickEvent.CONNECTED, StickEvent.DISCONNECTED),
        )

    async def _subscribe_to_node_events(self) -> None:
        """Subscribe to events from protocol."""
        self._unsubscribe_node_awake = await self._controller.subscribe_to_messages(
            self.node_awake_message,
            None,
            (NODE_AWAKE_RESPONSE_ID,),
            None,
        )
        self._unsubscribe_node_join = await self._controller.subscribe_to_messages(
            self.node_join_available_message, None, (NODE_JOIN_ID,), None
        )
        self._unsubscribe_node_rejoin = await self._controller.subscribe_to_messages(
            self.node_rejoin_message, None, (NODE_REJOIN_ID,), None
        )

    async def _handle_stick_event(self, event: StickEvent) -> None:
        """Handle stick events."""
        if event == StickEvent.CONNECTED:
            await gather(
                *[
                    node.reconnect()
                    for node in self._nodes.values()
                    if not node.available
                ]
            )
            self._is_running = True
            await self.discover_nodes()
        elif event == StickEvent.DISCONNECTED:
            await gather(*[node.disconnect() for node in self._nodes.values()])
            self._is_running = False

    async def node_awake_message(self, response: PlugwiseResponse) -> bool:
        """Handle NodeAwakeResponse message."""
        if not isinstance(response, NodeAwakeResponse):
            raise MessageError(
                f"Invalid response message type ({response.__class__.__name__}) received, expected NodeAwakeResponse"
            )

        mac = response.mac_decoded
        if self._awake_discovery.get(mac) is None:
            self._awake_discovery[mac] = response.timestamp - timedelta(seconds=15)

        if mac in self._nodes:
            if self._awake_discovery[mac] < (
                response.timestamp - timedelta(seconds=10)
            ):
                await self._notify_node_event_subscribers(NodeEvent.AWAKE, mac)
            self._awake_discovery[mac] = response.timestamp
            return True

        if not self._register.node_is_registered(mac):
            _LOGGER.debug(
                "Skip node awake message for %s because network registry address is unknown",
                mac,
            )
            return False

        if self._nodes.get(mac) is None:
            if (
                self._discover_sed_tasks.get(mac) is None
                or self._discover_sed_tasks[mac].done()
            ):
                self._discover_sed_tasks[mac] = create_task(
                    self._discover_battery_powered_node(mac)
                )
            else:
                _LOGGER.debug("duplicate maintenance awake discovery for %s", mac)
        return True

    async def node_join_available_message(self, response: PlugwiseResponse) -> bool:
        """Handle NodeJoinAvailableResponse messages."""
        if not isinstance(response, NodeJoinAvailableResponse):
            raise MessageError(
                f"Invalid response message type ({response.__class__.__name__}) received, expected NodeJoinAvailableResponse"
            )

        mac = response.mac_decoded
        _LOGGER.debug(
            "node_join_available_message | sending NodeAddRequest for %s", mac
        )
        try:
            result = await self.register_node(mac)
        except NodeError as exc:
            raise NodeError(f"Unable to add Node ({mac}): {exc}") from exc
        if result:
            return True

        return False

    async def node_rejoin_message(self, response: PlugwiseResponse) -> bool:
        """Handle NodeRejoinResponse messages."""
        if not isinstance(response, NodeRejoinResponse):
            raise MessageError(
                f"Invalid response message type ({response.__class__.__name__}) received, expected NodeRejoinResponse"
            )
        mac = response.mac_decoded
        if (
            self._register.update_node_registration(mac)
            and self._nodes.get(mac) is None
        ):
            task = self._discover_sed_tasks.get(mac)
            if task is None or task.done():
                self._discover_sed_tasks[mac] = create_task(
                    self._discover_battery_powered_node(mac)
                )
            else:
                _LOGGER.debug("duplicate awake discovery for %s", mac)
            return True

        return False

    def _unsubscribe_to_protocol_events(self) -> None:
        """Unsubscribe to events from protocol."""
        if self._unsubscribe_node_awake is not None:
            self._unsubscribe_node_awake()
            self._unsubscribe_node_awake = None
        if self._unsubscribe_node_join is not None:
            self._unsubscribe_node_join()
            self._unsubscribe_node_join = None
        if self._unsubscribe_node_rejoin is not None:
            self._unsubscribe_node_rejoin()
            self._unsubscribe_node_rejoin = None
        if self._unsubscribe_stick_event is not None:
            self._unsubscribe_stick_event()
            self._unsubscribe_stick_event = None

    # endregion

    # region - Coordinator
    async def discover_network_coordinator(self, load: bool = False) -> bool:
        """Discover the Zigbee network coordinator (Circle+/Stealth+)."""
        if self._controller.mac_coordinator is None:
            raise NodeError("Unknown mac address for network coordinator.")
        if load and self._controller.mac_coordinator in self._nodes:
            return await self._load_node(self._controller.mac_coordinator)

        # Validate the network controller is online
        # try to ping first and raise error at stick timeout
        ping_request = NodePingRequest(
            self._controller.send,
            bytes(self._controller.mac_coordinator, UTF8),
            retries=1,
        )
        try:
            ping_response = await ping_request.send()
        except StickTimeout as err:
            raise StickError(
                f"The zigbee network coordinator (Circle+/Stealth+) with mac "
                f"'{self._controller.mac_coordinator}' did not respond to the ping request. "
                "Make sure the Circle+/Stealth+ is within reach of the USB-stick!"
            ) from err
        if ping_response is None:
            return False

        if await self._discover_node(
            self._controller.mac_coordinator, None, ping_first=False
        ):
            if load:
                return await self._load_node(self._controller.mac_coordinator)
            return True

        return False

    # endregion

    # region - Nodes
    async def _create_node_object(
        self,
        mac: str,
        node_type: NodeType,
    ) -> None:
        """Create node object and update network registry."""
        async with self._cache_lock:
            if self._nodes.get(mac) is not None:
                _LOGGER.debug(
                    "Skip creating node object because node object for mac %s already exists",
                    mac,
                )
                return
            node = get_plugwise_node(
                mac,
                self._controller,
                self._notify_node_event_subscribers,
                node_type,
            )
            if node is None:
                _LOGGER.warning(
                    "Node %s of type %s is unsupported", mac, str(node_type)
                )
                return
            if self._cache_enabled:
                _LOGGER.debug(
                    "Enable caching for node %s to folder '%s'",
                    mac,
                    self._cache_folder,
                )
                node.cache_folder = self._cache_folder
                node.cache_folder_create = self._cache_folder_create
                node.cache_enabled = True
            node._set_cache_lock(self._cache_lock)
            self._nodes[mac] = node
            _LOGGER.debug("%s node %s added", node.__class__.__name__, mac)
        await self._register.update_network_nodetype(mac, node_type)

    async def _discover_battery_powered_node(
        self,
        mac: str,
    ) -> bool:
        """Discover a battery powered node and add it to list of nodes.

        Return True if discovery succeeded.
        """
        if not await self._discover_node(mac, node_type=None, ping_first=False):
            return False
        if await self._load_node(mac):
            await self._notify_node_event_subscribers(NodeEvent.AWAKE, mac)
            return True
        return False

    async def _discover_node(
        self,
        mac: str,
        node_type: NodeType | None,
        ping_first: bool = True,
    ) -> bool:
        """Discover node and add it to list of nodes.

        Return True if discovery succeeded.
        """
        _LOGGER.debug(
            "Start discovery of node %s with NodeType %s", mac, str(node_type)
        )
        if self._nodes.get(mac) is not None:
            _LOGGER.debug("Skip discovery of already known node %s ", mac)
            return True

        if node_type is not None:
            await self._create_node_object(mac, node_type)
            await self._notify_node_event_subscribers(NodeEvent.DISCOVERED, mac)
            return True

        # Node type is unknown, so we need to discover it first
        _LOGGER.debug("Starting the discovery of node %s with unknown NodeType", mac)
        node_info, node_ping = await self._controller.get_node_details(mac, ping_first)
        if node_info is None:
            _LOGGER.warning(
                "Node %s with unknown NodeType not responding, is it offline?", mac
            )
            self._registry_stragglers.append(mac)
            return False
        await self._create_node_object(mac, node_info.node_type)

        # Forward received NodeInfoResponse message to node
        await self._nodes[mac].message_for_node(node_info)
        if node_ping is not None:
            await self._nodes[mac].message_for_node(node_ping)
        await self._notify_node_event_subscribers(NodeEvent.DISCOVERED, mac)
        return True

    async def _discover_stragglers(self) -> None:
        """Repeat Discovery of Nodes with unknown NodeType."""
        while len(self._registry_stragglers) > 0:
            await sleep(NODE_RETRY_DISCOVER_INTERVAL)
            for mac in self._registry_stragglers.copy():
                if await self._discover_node(mac, None):
                    self._registry_stragglers.remove(mac)
            _LOGGER.debug(
                "Total %s nodes unreachable having unknown NodeType",
                str(len(self._registry_stragglers)),
            )

    async def _load_node(self, mac: str) -> bool:
        """Load node."""
        if self._nodes.get(mac) is None:
            return False
        result = await self._nodes[mac].load()
        if result is False or not self._nodes[mac].is_loaded:
            return False
        return True

    async def _load_stragglers(self) -> None:
        """Retry failed load operation."""
        await sleep(NODE_RETRY_LOAD_INTERVAL)
        while not await self._load_discovered_nodes():
            await sleep(NODE_RETRY_LOAD_INTERVAL)

    async def _load_discovered_nodes(self) -> bool:
        """Load all nodes currently discovered."""
        _LOGGER.debug("_load_discovered_nodes | START | %s", len(self._nodes))
        for mac, node in self._nodes.items():
            _LOGGER.debug(
                "_load_discovered_nodes | mac=%s | loaded=%s", mac, node.is_loaded
            )

        nodes_to_load = tuple(self._nodes)
        _LOGGER.debug("_load_discovered_nodes | nodes_to_load=%s", nodes_to_load)
        load_result = await gather(*[self._load_node(mac) for mac in nodes_to_load])
        _LOGGER.debug("_load_discovered_nodes | load_result=%s", load_result)
        result_index = 0
        for mac in nodes_to_load:
            if not load_result[result_index]:
                _LOGGER.debug(
                    "_load_discovered_nodes | Load request for %s failed", mac
                )
            result_index += 1
        _LOGGER.debug("_load_discovered_nodes | END")
        if not all(load_result) and (
            self._load_stragglers_task is None or self._load_stragglers_task.done()
        ):
            self._load_stragglers_task = create_task(self._load_stragglers())
        return all(load_result)

    async def _unload_discovered_nodes(self) -> None:
        """Unload all nodes."""
        results = await gather(
            *[node.unload() for node in self._nodes.values()], return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    # endregion

    # region - Network instance
    async def start(self, load: bool = True) -> None:
        """Start and activate network."""
        self._register.start_node_discover(self._discover_node)
        if load:
            self._register.scan_completed_callback(self._load_discovered_nodes)
        await self._register.start()
        self._subscribe_to_protocol_events()
        await self._subscribe_to_node_events()
        self._is_running = True
        if len(self._registry_stragglers) > 0 and (
            self._discover_stragglers_task is None
            or self._discover_stragglers_task.done()
        ):
            self._discover_stragglers_task = create_task(self._discover_stragglers())

    async def discover_nodes(self, load: bool = True) -> bool:
        """Start discovery and report whether currently discovered nodes loaded.

        Failed loads are retried in the background. Registry scanning also
        continues in the background.
        """
        if not await self.discover_network_coordinator(load=False):
            _LOGGER.warning(
                "Cannot discover network nodes because coordinator discovery failed"
            )
            return False
        if not self._is_running:
            await self.start(load=load)
        if load:
            return await self._load_discovered_nodes()
        return True

    async def stop(self) -> None:
        """Stop network discovery."""
        _LOGGER.debug("Stopping")
        for task in self._discover_sed_tasks.values():
            if not task.done():
                task.cancel()
        if (
            hasattr(self, "_load_stragglers_task")
            and self._load_stragglers_task
            and not self._load_stragglers_task.done()
        ):
            self._load_stragglers_task.cancel()
        if (
            hasattr(self, "_discover_stragglers_task")
            and self._discover_stragglers_task
            and not self._discover_stragglers_task.done()
        ):
            self._discover_stragglers_task.cancel()
        self._is_running = False
        self._unsubscribe_to_protocol_events()
        try:
            await self._unload_discovered_nodes()
        finally:
            self._register.stop()
        _LOGGER.debug("Stopping finished")

    # endregion

    async def set_energy_intervals(
        self, mac: str, consumption: int, production: int
    ) -> None:
        """Set the logging intervals for both energy consumption and production.

        Default: consumption = 60, production = 0.
        For logging energy in both directions set both to 60.
        """
        self._validate_energy_node(mac)
        if consumption <= 0:
            raise ValueError("Consumption interval must be positive")
        if production < 0:
            raise ValueError("Production interval must be non-negative")
        if production > 0 and production % consumption != 0:
            raise ValueError(
                "Production interval must be a multiple of consumption interval"
            )

        _LOGGER.debug(
            "set_energy_intervals | cons=%s, prod=%s", consumption, production
        )
        request = CircleMeasureIntervalRequest(
            self._controller.send, bytes(mac, UTF8), consumption, production
        )
        if (response := await request.send()) is None:
            raise NodeError("No response for CircleMeasureIntervalRequest.")

        if response.response_type != NodeResponseType.POWER_LOG_INTERVAL_ACCEPTED:
            raise MessageError(
                f"Unknown NodeResponseType '{response.response_type.name}' received"
            )

    def _validate_energy_node(self, mac: str) -> None:
        """Validate node for energy operations."""
        if not validate_mac(mac):
            raise NodeError(f"MAC '{mac}' invalid")

        if mac not in self._nodes:
            raise NodeError(f"Node {mac} not present in network")

        node_type = self._nodes[mac].node_info.node_type
        if node_type is None:
            raise NodeError(
                f"Energy operations not supported for unknown node type of {mac}"
            )
        if node_type.value not in ENERGY_NODE_TYPES:
            raise NodeError(f"Energy operations not supported for {node_type.name}")

    def subscribe_to_node_events(
        self,
        node_event_callback: Callable[[NodeEvent, str], Coroutine[Any, Any, None]],
        events: tuple[NodeEvent, ...],
    ) -> Callable[[], None]:
        """Subscribe callback when specified NodeEvent occurs.

        Returns the function to be called to unsubscribe later.
        """

        def remove_subscription() -> None:
            """Remove stick event subscription."""
            self.node_event_subscribers.pop(remove_subscription)

        self.node_event_subscribers[remove_subscription] = (
            node_event_callback,
            events,
        )
        return remove_subscription

    async def _notify_node_event_subscribers(self, event: NodeEvent, mac: str) -> None:
        """Call callback for node event subscribers."""
        callback_list: list[Coroutine[Any, Any, None]] = []
        for callback, events in self.node_event_subscribers.values():
            if event in events:
                _LOGGER.debug("Publish %s for %s", event, mac)
                callback_list.append(callback(event, mac))
        if len(callback_list) > 0:
            await gather(*callback_list)
