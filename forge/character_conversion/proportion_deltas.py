"""Factor a DAZ-evaluated whole fit into separate local morph deltas."""

import heapq

import numpy as np

from forge.character_conversion.shape_transfer import _edges


def unapply_proportions(target, posed_base, probes, step):
    """Invert DAZ's measured local-morph response at the chosen proportions."""
    target, posed_base, probes = map(np.asarray, (target, posed_base, probes))
    if (target.shape != posed_base.shape or target.ndim != 2 or target.shape[1] != 3
            or probes.shape != (3, *posed_base.shape) or not np.isfinite(step) or step <= 0
            or not np.isfinite(target).all()):
        raise ValueError("Invalid sampled proportions geometry.")
    jacobian = ((probes - posed_base) / step).transpose(1, 2, 0)
    if not np.isfinite(jacobian).all() or np.linalg.cond(jacobian).max() > 25:
        raise ValueError("Native proportions produced an unstable local transform.")
    return np.linalg.solve(jacobian, (target - posed_base)[..., None])[..., 0]


def anatomical_head_vertices(geometry):
    """Include disconnected mouth geometry by stock material membership."""
    groups = geometry["polygon_material_groups"]["values"]
    regions = {"Head", "Mouth Cavity"}
    if not regions.issubset(groups):
        raise ValueError("The Genesis 9 geometry does not identify both Head and Mouth Cavity.")
    return np.array(sorted({index for face in geometry["polylist"]["values"]
                            if groups[face[1]] in regions for index in face[2:]}))


def anatomical_split(base, faces, head_vertices, motion, *, transition=4.5):
    """Give the entire head and mouth to Head; blend only into connected neck skin."""
    points = np.asarray(base)
    head = np.asarray(head_vertices, dtype=int)
    if not len(head) or transition <= 0 or np.any((head < 0) | (head >= len(points))):
        raise ValueError("Missing or invalid anatomical head membership.")
    graph = [[] for _ in points]
    for a, b in _edges(faces):
        distance = float(np.linalg.norm(points[a] - points[b]))
        graph[a].append((b, distance))
        graph[b].append((a, distance))
    distance = np.full(len(points), transition)
    distance[head] = 0
    queue = [(0.0, int(i)) for i in np.unique(head)]
    heapq.heapify(queue)
    while queue:
        length, i = heapq.heappop(queue)
        if length != distance[i]:
            continue
        for j, edge in graph[i]:
            reached = length + edge
            if reached < distance[j]:
                distance[j] = reached
                heapq.heappush(queue, (reached, int(j)))
    weight = 1 - distance / transition
    delta_head = motion * (weight**2 * (3 - 2 * weight))[:, None]
    delta_body = motion - delta_head
    return {"Head": delta_head, "Body": delta_body}
