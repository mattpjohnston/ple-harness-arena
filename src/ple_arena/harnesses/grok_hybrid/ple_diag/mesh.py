"""Mesh quality for 2D triangles and quads.

Aspect ratio is the longest edge divided by the shortest edge.
Skewness is the largest absolute gap from the ideal angle, divided by that
ideal. The ideal is 60 degrees for a triangle and 90 degrees for a quad.
Element size is the mean edge length. It is checked only when target_size is set,
and it fails when abs(size - target_size) / target_size is above size_tol.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .report import Finding, Report


@dataclass(frozen=True)
class MeshLimits:
    max_aspect: float = 5.0
    max_skew: float = 0.5
    target_size: float | None = None
    size_tol: float = 0.5


@dataclass(frozen=True)
class Element:
    id: str
    nodes: tuple[tuple[float, float], ...]


def parse_mesh_limits(raw: object) -> MeshLimits:
    return _parse_limits(raw)


def check_mesh_data(data: object, *, limits: MeshLimits | None = None) -> Report:
    try:
        elements, parsed_limits = _parse_mesh(data, parse_limits=limits is None)
    except ValueError as exc:
        return Report.from_findings((Finding("spec", False, str(exc)),))
    effective = parsed_limits if limits is None else limits
    findings: list[Finding] = []
    for element in elements:
        findings.extend(_check_element(element, effective))
    return Report.from_findings(findings)


def _parse_mesh(data: object, *, parse_limits: bool = True) -> tuple[tuple[Element, ...], MeshLimits]:
    if not isinstance(data, dict):
        msg = "mesh spec must be an object"
        raise ValueError(msg)
    raw_elements = data.get("elements")
    if not isinstance(raw_elements, list) or not raw_elements:
        msg = "mesh spec needs a non-empty elements list"
        raise ValueError(msg)
    elements = tuple(_parse_element(raw, index) for index, raw in enumerate(raw_elements))
    limits = _parse_limits(data.get("limits")) if parse_limits else MeshLimits()
    return elements, limits


def _parse_element(raw: object, index: int) -> Element:
    if not isinstance(raw, dict):
        msg = f"element {index} must be an object"
        raise ValueError(msg)
    raw_id = raw.get("id", str(index))
    if not isinstance(raw_id, str) or not raw_id.strip():
        msg = f"element {index} needs an id"
        raise ValueError(msg)
    nodes_raw = raw.get("nodes")
    if not isinstance(nodes_raw, list) or len(nodes_raw) not in (3, 4):
        msg = f"element {raw_id} must have 3 or 4 nodes"
        raise ValueError(msg)
    return Element(raw_id, tuple(_parse_node(node, raw_id) for node in nodes_raw))


def _parse_node(raw: object, element_id: str) -> tuple[float, float]:
    if not isinstance(raw, list) or len(raw) != 2:
        msg = f"element {element_id} nodes must be [x, y] pairs"
        raise ValueError(msg)
    return (_number(raw[0], "coordinate"), _number(raw[1], "coordinate"))


def _parse_limits(raw: object) -> MeshLimits:
    if raw is None:
        return MeshLimits()
    if not isinstance(raw, dict):
        msg = "limits must be an object"
        raise ValueError(msg)
    target = raw.get("target_size")
    return MeshLimits(
        max_aspect=_positive(raw.get("max_aspect", 5.0), "max_aspect"),
        max_skew=_non_negative(raw.get("max_skew", 0.5), "max_skew"),
        target_size=None if target is None else _positive(target, "target_size"),
        size_tol=_non_negative(raw.get("size_tol", 0.5), "size_tol"),
    )


def _number(raw: object, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        msg = f"{label} must be a number"
        raise ValueError(msg)
    value = float(raw)
    if not math.isfinite(value):
        msg = f"{label} must be finite"
        raise ValueError(msg)
    return value


def _positive(raw: object, label: str) -> float:
    value = _number(raw, label)
    if value <= 0:
        msg = f"{label} must be positive"
        raise ValueError(msg)
    return value


def _non_negative(raw: object, label: str) -> float:
    value = _number(raw, label)
    if value < 0:
        msg = f"{label} must be non-negative"
        raise ValueError(msg)
    return value


def _check_element(element: Element, limits: MeshLimits) -> tuple[Finding, ...]:
    geometry_error = _geometry_error(element.nodes)
    if geometry_error is not None:
        return (Finding(f"geometry:{element.id}", False, geometry_error),)
    lengths = _edge_lengths(element.nodes)
    ratio = max(lengths) / min(lengths)
    aspect = Finding(
        f"aspect:{element.id}",
        ratio <= limits.max_aspect,
        f"aspect {ratio:.4g} limit {limits.max_aspect:.4g}",
    )
    ideal = 60.0 if len(element.nodes) == 3 else 90.0
    skewness = max(abs(angle - ideal) for angle in _angles(element.nodes)) / ideal
    skew = Finding(
        f"skew:{element.id}",
        skewness <= limits.max_skew,
        f"skew {skewness:.4g} limit {limits.max_skew:.4g}",
    )
    findings = [aspect, skew]
    if limits.target_size is not None:
        size = sum(lengths) / len(lengths)
        error = abs(size - limits.target_size) / limits.target_size
        findings.append(
            Finding(
                f"size:{element.id}",
                error <= limits.size_tol,
                f"size {size:.4g} target {limits.target_size:.4g}",
            )
        )
    return tuple(findings)


def _geometry_error(nodes: tuple[tuple[float, float], ...]) -> str | None:
    lengths = _edge_lengths(nodes)
    if min(lengths) == 0:
        return "zero length edge"
    max_len = max(lengths)
    coord_eps = 1e-12 * max_len
    area_eps = 1e-12 * max_len * max_len
    duplicate = _duplicate_node_error(nodes, coord_eps)
    if duplicate is not None:
        return duplicate
    if len(nodes) == 3:
        return "degenerate zero-area triangle" if abs(_orient(nodes[0], nodes[1], nodes[2])) <= area_eps else None
    return _quad_geometry_error(nodes, area_eps=area_eps, coord_eps=coord_eps)


def _duplicate_node_error(nodes: tuple[tuple[float, float], ...], coord_eps: float) -> str | None:
    count = len(nodes)
    for i in range(count):
        for j in range(i + 1, count):
            if math.hypot(nodes[j][0] - nodes[i][0], nodes[j][1] - nodes[i][1]) <= coord_eps:
                if j == i + 1 or (i == 0 and j == count - 1):
                    return "zero length edge"
                return "duplicate nodes"
    return None


def _quad_geometry_error(
    nodes: tuple[tuple[float, float], ...],
    *,
    area_eps: float,
    coord_eps: float,
) -> str | None:
    p0, p1, p2, p3 = nodes
    if _segments_intersect(p0, p1, p2, p3, area_eps=area_eps, coord_eps=coord_eps) or _segments_intersect(
        p1, p2, p3, p0, area_eps=area_eps, coord_eps=coord_eps
    ):
        return "self-crossing quadrilateral"
    turns = tuple(_orient(nodes[(i - 1) % 4], nodes[i], nodes[(i + 1) % 4]) for i in range(4))
    if any(abs(turn) <= area_eps for turn in turns):
        return "degenerate quadrilateral with collinear vertices"
    if not (all(turn > 0 for turn in turns) or all(turn < 0 for turn in turns)):
        return "non-convex quadrilateral"
    return None


def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: tuple[float, float], b: tuple[float, float], p: tuple[float, float], eps: float) -> bool:
    return (
        min(a[0], b[0]) - eps <= p[0] <= max(a[0], b[0]) + eps
        and min(a[1], b[1]) - eps <= p[1] <= max(a[1], b[1]) + eps
    )


def _segments_intersect(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    d: tuple[float, float],
    *,
    area_eps: float,
    coord_eps: float,
) -> bool:
    o1 = _orient(a, b, c)
    o2 = _orient(a, b, d)
    o3 = _orient(c, d, a)
    o4 = _orient(c, d, b)
    if ((o1 > area_eps and o2 < -area_eps) or (o1 < -area_eps and o2 > area_eps)) and (
        (o3 > area_eps and o4 < -area_eps) or (o3 < -area_eps and o4 > area_eps)
    ):
        return True
    return (
        (abs(o1) <= area_eps and _on_segment(a, b, c, coord_eps))
        or (abs(o2) <= area_eps and _on_segment(a, b, d, coord_eps))
        or (abs(o3) <= area_eps and _on_segment(c, d, a, coord_eps))
        or (abs(o4) <= area_eps and _on_segment(c, d, b, coord_eps))
    )


def _edge_lengths(nodes: tuple[tuple[float, float], ...]) -> tuple[float, ...]:
    count = len(nodes)
    lengths: list[float] = []
    for index in range(count):
        start = nodes[index]
        end = nodes[(index + 1) % count]
        lengths.append(math.hypot(end[0] - start[0], end[1] - start[1]))
    return tuple(lengths)


def _angles(nodes: tuple[tuple[float, float], ...]) -> tuple[float, ...]:
    count = len(nodes)
    angles: list[float] = []
    for index in range(count):
        current = nodes[index]
        previous = nodes[(index - 1) % count]
        nxt = nodes[(index + 1) % count]
        left = (previous[0] - current[0], previous[1] - current[1])
        right = (nxt[0] - current[0], nxt[1] - current[1])
        angles.append(_angle_deg(left, right))
    return tuple(angles)


def _angle_deg(left: tuple[float, float], right: tuple[float, float]) -> float:
    left_len = math.hypot(left[0], left[1])
    right_len = math.hypot(right[0], right[1])
    if left_len == 0 or right_len == 0:
        return 0.0
    cosine = (left[0] * right[0] + left[1] * right[1]) / (left_len * right_len)
    cosine = max(-1.0, min(1.0, cosine))
    return math.degrees(math.acos(cosine))
