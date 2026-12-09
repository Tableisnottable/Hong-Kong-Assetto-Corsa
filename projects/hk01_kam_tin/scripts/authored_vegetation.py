"""Source-canopy placement and reusable alpha-tested broadleaf tree geometry."""
import math

import numpy as np


def canopy_peaks(points, ground_height, forbidden):
    """Find separated crown maxima on a metre grid, excluding roads and roofs."""
    from scipy.ndimage import gaussian_filter, maximum_filter
    import shapely as geo

    lower = np.floor(points[:, :2].min(axis=0)) - 2
    cells = np.floor(points[:, :2] - lower).astype(int)
    dimensions = cells.max(axis=0) + 3
    canopy = np.full(tuple(dimensions), -np.inf)
    np.maximum.at(canopy, tuple(cells.T), points[:, 2])
    occupied = np.isfinite(canopy)
    weights = gaussian_filter(occupied.astype(float), 1.)
    smooth = gaussian_filter(np.where(occupied, canopy, 0.), 1.) / np.maximum(weights, 1e-8)
    peaks = occupied & (weights > .3) & (smooth == maximum_filter(smooth, size=9))
    indices = np.argwhere(peaks)
    xy = indices + lower + .5
    ground = ground_height(xy)
    tops = smooth[tuple(indices.T)]
    heights = tops - ground
    keep = np.isfinite(ground) & (heights >= 4.) & (heights <= 40.)
    keep &= ~geo.intersects(geo.points(xy), forbidden)
    rows = []
    for index in np.argsort(-heights, kind="stable"):
        if not keep[index]:
            continue
        position = xy[index]
        if any(np.linalg.norm(position - row["xy"]) < 5. for row in rows):
            continue
        rows.append({"xy": position.tolist(), "ground_z_m": float(ground[index]),
                     "height_m": float(heights[index]), "source_crown_top_m": float(tops[index])})
    return rows


def tree_variant(seed, sprays=240):
    """Return leaf and bark triangles at unit height with a varied broad crown."""
    rng = np.random.default_rng(seed)
    leaves, leaf_faces, leaf_uv = [], [], []
    bark, bark_faces, bark_uv = [], [], []

    def branch(start, end, radius_start, radius_end):
        start, end = np.array(start, dtype=float), np.array(end, dtype=float)
        tangent = end - start
        tangent /= np.linalg.norm(tangent)
        side = np.cross(tangent, [0, 1, 0])
        side /= np.linalg.norm(side)
        axis = np.cross(tangent, side)
        offset = len(bark)
        for position, radius in ((start, radius_start), (end, radius_end)):
            for j in range(7):
                angle = j * math.tau / 7
                bark.append(position + radius * (side * math.cos(angle) + axis * math.sin(angle)))
                bark_uv.append((j / 7, position[2] * 12))
        for j in range(7):
            k = (j + 1) % 7
            bark_faces.extend(((offset+j, offset+k, offset+7+k),
                               (offset+j, offset+7+k, offset+7+j)))

    branch((0, 0, 0), (.018, -.012, .74), .018, .005)
    for j in range(14):
        angle = j * math.tau / 14 + rng.uniform(-.3, .3)
        length = rng.uniform(.18, .29)
        branch((0, 0, .34+j*.023),
               (math.cos(angle)*length, math.sin(angle)*length, rng.uniform(.62, .85)), .006, .001)
    crown = np.array([rng.uniform(.27, .33), rng.uniform(.26, .32), .25])
    for _ in range(sprays):
        direction = rng.normal(size=3)
        direction /= np.linalg.norm(direction)
        center = direction * crown * rng.uniform(.3, 1.)**(1/3) + [0, 0, .69]
        angle, pitch = rng.uniform(0, math.tau), rng.uniform(-.8, .8)
        normal = np.array([math.cos(angle)*math.cos(pitch), math.sin(angle)*math.cos(pitch), math.sin(pitch)])
        side = np.cross(normal, [0, 0, 1])
        side /= np.linalg.norm(side)
        axis = np.cross(side, normal)
        length = rng.uniform(.07, .095)
        width = length * rng.uniform(.7, 1.)
        offset = len(leaves)
        leaves.extend((center-axis*length-side*width, center-axis*length+side*width,
                       center+axis*length+side*width, center+axis*length-side*width))
        tile = int(rng.integers(0, 4))
        u, v = tile % 2 * .5, tile // 2 * .5
        leaf_uv.extend(((u+.003, v+.003), (u+.497, v+.003), (u+.497, v+.497), (u+.003, v+.497)))
        leaf_faces.extend(((offset, offset+1, offset+2), (offset, offset+2, offset+3),
                           (offset+2, offset+1, offset), (offset+3, offset+2, offset)))
    return [(np.asarray(vertices, dtype=np.float32), np.asarray(faces, dtype=np.int32),
             np.asarray(uv, dtype=np.float32))
            for vertices, faces, uv in ((leaves, leaf_faces, leaf_uv), (bark, bark_faces, bark_uv))]
