"""Pure, connector-keyed per-monitor tiling, independent of profile models."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_VIRTUAL_RESOLUTION = (1920, 1080)


@dataclass(frozen=True)
class TilingTemplate:
    """Named layout containing proportional rectangles for one monitor."""

    id: str
    title: str
    rectangles: tuple[tuple[float, float, float, float], ...]

    @property
    def capacity(self) -> int:
        """Return the number of available player rectangles."""
        return len(self.rectangles)


TEMPLATES: dict[str, TilingTemplate] = {
    template.id: template
    for template in (
        TilingTemplate("fullscreen", "Fullscreen", ((0, 0, 1, 1),)),
        TilingTemplate("columns", "Columns", ((0, 0, 0.5, 1), (0.5, 0, 0.5, 1))),
        TilingTemplate("rows", "Rows", ((0, 0, 1, 0.5), (0, 0.5, 1, 0.5))),
        TilingTemplate("main-left", "Main left", ((0, 0, 0.5, 1), (0.5, 0, 0.5, 0.5), (0.5, 0.5, 0.5, 0.5))),
        TilingTemplate("main-top", "Main top", ((0, 0, 1, 0.5), (0, 0.5, 0.5, 0.5), (0.5, 0.5, 0.5, 0.5))),
        TilingTemplate(
            "grid", "Grid", ((0, 0, 0.5, 0.5), (0.5, 0, 0.5, 0.5), (0, 0.5, 0.5, 0.5), (0.5, 0.5, 0.5, 0.5))
        ),
    )
}


@dataclass
class MonitorPlan:
    """Resolved template and player slots for a connected monitor."""

    key: str
    index: int
    display: dict
    template: TilingTemplate
    players: list[int | None]


@dataclass
class TilingPlan:
    """Physical placements, unassigned players and Remote Play virtual players."""

    monitors: list[MonitorPlan]
    unassigned: list[int]
    virtual_players: list[int] = field(default_factory=list)

    def get_placement(self, player: int) -> tuple[MonitorPlan, tuple[float, float, float, float]] | None:
        """Return the connected monitor and proportional tile for a physically placed player."""
        for monitor in self.monitors:
            if player in monitor.players:
                return monitor, monitor.template.rectangles[monitor.players.index(player)]
        return None


def monitor_key(display: Mapping[str, Any], index: int) -> str:
    """Use the connector identity, falling back to the physical display ID."""
    return display.get("name") or f"monitor-{display.get('id', index)}"


def build_tiling_plan(
    instances: Sequence[int], displays: Sequence[Mapping[str, Any]], monitor_layouts: Mapping[str, Any]
) -> TilingPlan:
    """Reserve connected explicit assignments first, then fill holes in display order.

    Stale/excluded and repeated assignments are ignored. Overflow is never placed
    on another player's rectangle. All returned mutable containers are new.
    """
    return _build_tiling_plan(instances, displays, monitor_layouts, remote_players=set(), fullscreen=False)


def build_session_tiling_plan(
    instances: Sequence[int],
    displays: Sequence[Mapping[str, Any]],
    monitor_layouts: Mapping[str, Any],
    *,
    remote_players: Iterable[int] = (),
    fullscreen: bool = False,
) -> TilingPlan | None:
    """Plan explicit layouts or fullscreen Remote Play; return None for legacy layouts.

    A connected fullscreen template permits virtual overflow. With no displays,
    the fullscreen flag or a saved fullscreen template suffices. Virtual players
    have no host connector or physical placement.
    """
    remotes = set(instances).intersection(remote_players)
    if not monitor_layouts and not (remotes and (fullscreen or not displays)):
        return None
    return _build_tiling_plan(instances, displays, monitor_layouts, remote_players=remotes, fullscreen=fullscreen)


def _template_id(config: Any) -> str:
    return config.get("template", "fullscreen") if isinstance(config, Mapping) else config.template


def _build_tiling_plan(
    instances: Sequence[int],
    displays: Sequence[Mapping[str, Any]],
    monitor_layouts: Mapping[str, Any],
    *,
    remote_players: set[int],
    fullscreen: bool,
) -> TilingPlan:
    selected = list(dict.fromkeys(instances))
    selected_set = set(selected)
    claimed = set()
    monitors = []
    ordered = sorted(enumerate(displays), key=lambda item: item[1].get("id", item[0]))
    for index, (_, display) in enumerate(ordered):
        key = monitor_key(display, index)
        config = monitor_layouts.get(key, {})
        template = TEMPLATES[_template_id(config)]
        saved = config.get("players", []) if isinstance(config, Mapping) else config.players
        players: list[int | None] = [None] * template.capacity
        for slot, player in enumerate(saved[: template.capacity]):
            if type(player) is int and player in selected_set and player not in claimed:
                players[slot] = player
                claimed.add(player)
        monitors.append(MonitorPlan(key, index, dict(display), template, players))
    allow_virtual = False
    if remote_players and len(selected) > sum(monitor.template.capacity for monitor in monitors):
        if monitors:
            allow_virtual = any(monitor.template.id == "fullscreen" for monitor in monitors)
        else:
            allow_virtual = fullscreen or any(
                _template_id(config) == "fullscreen" for config in monitor_layouts.values()
            )

    pending = [player for player in selected if player not in claimed]
    if allow_virtual:
        pending.sort(key=lambda player: player in remote_players)
    remaining = iter(pending)
    for monitor in monitors:
        for slot, player in enumerate(monitor.players):
            if player is None:
                monitor.players[slot] = next(remaining, None)

    plan = TilingPlan(monitors, [])
    for player in remaining:
        if allow_virtual and player in remote_players:
            plan.virtual_players.append(player)
        else:
            plan.unassigned.append(player)
    return plan
