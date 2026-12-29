"""Thin dark ink and walk each branch once, preserving loops and junctions."""
import numpy as np


def simplify(p, tolerance=1.2):
    stack = [(0, len(p)-1)]
    keep = {0, len(p)-1}
    while stack:
        i, j = stack.pop()
        if j <= i+1:
            continue
        d = p[j]-p[i]
        q = p[i+1:j]-p[i]
        t = np.clip(q@d/max(d@d, 1), 0, 1)
        distances = np.linalg.norm(q-t[:, None]*d, axis=1)
        k = distances.argmax()
        if distances[k] > tolerance:
            m = i+1+int(k)
            keep.add(m)
            stack.extend(((i, m), (m, j)))
    return sorted(keep)


def trace(gray, visible=None):
    ink = gray < 155
    if visible is not None and not visible.any():
        return
    if (ink if visible is None else ink[visible]).mean() > .5:
        ink = ~ink
    if visible is not None:
        ink &= visible
    mask = np.pad(ink.astype(np.uint8), 1)
    for _ in range(32):
        changed = False
        for phase in (0, 1):
            n = [mask[:-2, 1:-1], mask[:-2, 2:], mask[1:-1, 2:], mask[2:, 2:],
                 mask[2:, 1:-1], mask[2:, :-2], mask[1:-1, :-2], mask[:-2, :-2]]
            total = sum(n)
            crossings = sum((1-a)*b for a, b in zip(n, n[1:]+n[:1]))
            a, b, c, d = n[::2]
            protected = (a*b*c | b*c*d) if not phase else (a*b*d | a*c*d)
            center = mask[1:-1, 1:-1]
            remove = (center == 1) & (total >= 2) & (total <= 6) & (crossings == 1) & (protected == 0)
            if remove.any():
                center[remove] = 0
                changed = True
        if not changed:
            break
    if mask.sum() > 250000:
        raise ValueError("too many scan pixels; crop to the drawing")
    pixels = set(zip(*np.nonzero(mask[1:-1, 1:-1].T)))
    graph = {}
    for x, y in pixels:
        graph[x, y] = [(x+i, y+j) for i in (-1, 0, 1) for j in (-1, 0, 1)
                       if (i or j) and (x+i, y+j) in pixels and
                       not (i and j and ((x+i, y) in pixels or (x, y+j) in pixels))]
    visited = set()
    for start in sorted(graph, key=lambda p: (len(graph[p]) == 2, p)):
        for nxt in graph[start]:
            if (start, nxt) in visited:
                continue
            chain = [start]
            while (chain[-1], nxt) not in visited:
                prev = chain[-1]
                visited.update(((prev, nxt), (nxt, prev)))
                chain.append(nxt)
                if len(graph[nxt]) != 2 or nxt == start:
                    break
                nxt = next(pt for pt in graph[nxt] if pt != prev)
            # A few pixels between two nearby junctions can be a critical
            # connector. Keep these while still filtering isolated specks and
            # single edges inside residual blocks of solid ink.
            bridge = (len(chain) >= 3 and len(graph[start]) >= 3 and
                      len(graph[chain[-1]]) >= 3)
            if len(chain) >= 5 or bridge:
                yield chain, simplify(np.asarray(chain))
