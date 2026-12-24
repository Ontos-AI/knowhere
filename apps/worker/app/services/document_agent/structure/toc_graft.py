"""Hang one TOC's titles under an entry of another TOC."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal

from app.services.document_agent.structure.hierarchy_locator import TitleNode

ForestKey = Literal["root"] | int
"""A forest that holds titles: the primary TOC's, or a document-level pending TOC's by its index."""
TitlePath = tuple[str, ...]


@dataclass
class TocPlacement:
    """The forests TOCs are mounted into, and where each mounted TOC hangs."""

    forests: dict[ForestKey, list[TitleNode]]
    mounted_at: dict[int, tuple[ForestKey, TitlePath]] = field(default_factory=dict)
    """Per mounted TOC: the forest that holds it and the path there of the entry it hangs under."""

    def mount(
        self,
        index: int,
        *,
        host: ForestKey | None,
        host_path: TitlePath,
        nodes: list[TitleNode],
    ) -> tuple[ForestKey, TitlePath] | None:
        """Hang TOC ``index`` under the entry ``host_path`` of TOC ``host``.

        ``host_path`` is a path in the host's own title tree. A host must be
        placed before its sub-TOCs. None when the TOC cannot be placed: its
        host is in no forest, or the entry is not there or has entries of its
        own.
        """
        # A host that is itself mounted sits inside another forest, under its own entry.
        forest, prefix = self.mounted_at[host] if host in self.mounted_at else (host, ())
        path = (*prefix, *host_path)
        if forest not in self.forests:
            return None
        mounted = _mount_under(self.forests[forest], path, nodes)
        if mounted is None:
            return None
        self.forests[forest] = mounted
        self.mounted_at[index] = (forest, path)
        return forest, path


def _mount_under(
    host_nodes: list[TitleNode], host_path: TitlePath, nodes: list[TitleNode]
) -> list[TitleNode] | None:
    host = node_at_path(host_nodes, host_path)
    if host is None or host.children:
        return None
    children = [rebase_levels(node, host.level + 1 - node.level) for node in nodes]
    return replace_node_at_path(host_nodes, host_path, replace(host, children=children))


def rebase_levels(node: TitleNode, delta: int) -> TitleNode:
    """Shift ``node.level`` (and descendants) by ``delta``."""
    return replace(
        node,
        level=node.level + delta,
        children=[rebase_levels(child, delta) for child in node.children],
    )


def node_at_path(nodes: list[TitleNode], path: tuple[str, ...]) -> TitleNode | None:
    """Return the node at ``path`` under ``nodes``, or None if missing."""
    current: list[TitleNode] = nodes
    node: TitleNode | None = None
    for title in path:
        node = next((item for item in current if item.path_segment == title), None)
        if node is None:
            return None
        current = list(node.children)
    return node


def replace_node_at_path(
    nodes: list[TitleNode],
    path: tuple[str, ...],
    new_node: TitleNode,
) -> list[TitleNode]:
    """Replace the node at ``path`` with ``new_node`` (immutable list update)."""
    title, *rest = path
    updated: list[TitleNode] = []
    for node in nodes:
        if node.path_segment != title:
            updated.append(node)
            continue
        if not rest:
            updated.append(new_node)
            continue
        updated.append(
            replace(
                node,
                children=replace_node_at_path(node.children, tuple(rest), new_node),
            )
        )
    return updated
