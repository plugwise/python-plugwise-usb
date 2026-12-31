"""Caching for plugwise network."""

from __future__ import annotations

import logging

from ..api import NodeType
from ..helpers.cache import PlugwiseCache

_LOGGER = logging.getLogger(__name__)
_NETWORK_CACHE_FILE_NAME = "nodetype.cache"


class NetworkRegistrationCache(PlugwiseCache):
    """Class to cache node network information."""

    def __init__(self, cache_root_dir: str = "") -> None:
        """Initialize NetworkCache class."""
        super().__init__(_NETWORK_CACHE_FILE_NAME, cache_root_dir)
        self._nodetypes: dict[str, NodeType] = {}
        self._dirty = False

    @property
    def nodetypes(self) -> dict[str, NodeType]:
        """Cached network information."""
        return self._nodetypes

    def copy_from(self, other: NetworkRegistrationCache) -> None:
        """Preserve network state and pending changes during reconfiguration."""
        self._nodetypes.update(other._nodetypes)
        self._dirty = bool(self._nodetypes) or other._dirty

    async def save_cache(self) -> None:
        """Save the node information to file."""
        cache_data_to_save: dict[str, str] = {
            mac: node_type.name
            for mac, node_type in self._nodetypes.items()
            if node_type.value > 1
        }
        _LOGGER.debug("Save NodeTypes for %s Nodes", len(cache_data_to_save))
        self._dirty = True
        await self.write_cache(
            cache_data_to_save, rewrite=True
        )  # Make sure the cache-contents is actual
        self._dirty = False

    async def clear_cache(self) -> None:
        """Clear current cache."""
        self._nodetypes = {}
        await self.delete_cache()
        self._dirty = False

    async def restore_cache(self) -> None:
        """Load the previously stored information."""
        data: dict[str, str] = await self.read_cache()
        self._nodetypes = {}
        for mac, node_value in data.items():
            node_type: NodeType | None = None
            # Backward-compatible parsing: support full enums, enum names, or numeric values
            val = node_value.strip()
            key = (val.split(".", 1)[1] if val.startswith("NodeType.") else val).upper()
            node_type = NodeType.__members__.get(key)  # e.g., "CIRCLE"
            if node_type is None:
                try:
                    node_type = NodeType(int(val))
                except ValueError:
                    node_type = None

            if node_type in (None, NodeType.CIRCLE_PLUS):
                _LOGGER.info(
                    "Invalid NodeType %s found in cache for mac %s, ignoring...",
                    node_value,
                    mac,
                )
                continue
            self._nodetypes[mac] = node_type
            _LOGGER.debug(
                "Restore NodeType for mac %s with node type %s",
                mac,
                str(node_type),
            )
        self._dirty = False

    async def update_nodetype(self, mac: str, node_type: NodeType | None) -> None:
        """Save node information in cache."""
        if node_type in (None, NodeType.CIRCLE_PLUS):
            return
        if (current_node_type := self._nodetypes.get(mac)) is not None:
            if current_node_type == node_type:
                if self._dirty:
                    await self.save_cache()
                return
            _LOGGER.warning(
                "Cache contained mismatched NodeType %s replacing with %s",
                str(current_node_type),
                str(node_type),
            )
        self._nodetypes[mac] = node_type
        await self.save_cache()

    def get_nodetype(self, mac: str) -> NodeType | None:
        """Return NodeType from cache."""
        return self._nodetypes.get(mac)

    async def prune_cache(self, registry: list[str]) -> None:
        """Remove items from cache which are not found in registry scan."""
        new_nodetypes: dict[str, NodeType] = {}
        for mac in registry:
            if mac == "":
                continue
            if (node_type := self.get_nodetype(mac)) is not None:
                new_nodetypes[mac] = node_type

        if new_nodetypes == self._nodetypes:
            if self._dirty:
                await self.save_cache()
            else:
                _LOGGER.debug("prune_cache: no changes; skipping save")
            return
        self._nodetypes = new_nodetypes
        await self.save_cache()
