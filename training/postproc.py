"""Python copy of the firmware's post-processing (firmware/edgeguard_postproc.c, eg_detect()).

Decodes a 30 x 40 x 5 output grid into boxes: sigmoid lookup, confidence
threshold, box decoding, non-maximum suppression and nested-box filter, with
the settings of firmware/app_config.h. EdgeGuard.ipynb (step 3.7) gets the same
results with it as with the C code.
"""
import numpy as np

GRID_H, GRID_W = 30, 40
CELL = 4
MAX_CAND, MAX_DETS = 48, 16


# ---------------------------------------------------------------- firmware post-processing (Python copy)
def s255(logits):
    """sigmoid * 255 rounded, as the firmware's lookup table."""
    x = np.clip(logits.astype(np.float32), -30, 30)
    return np.floor(255.0 / (1.0 + np.exp(-x)) + 0.5).astype(np.int32)


def _inter(a, b):
    ix0, iy0, ix1, iy1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return 0 if ix1 <= ix0 or iy1 <= iy0 else (ix1 - ix0) * (iy1 - iy0)


def _area(a):
    return (a[2] - a[0]) * (a[3] - a[1])


def postprocess(logits, c):
    """logits [30,40,5] float -> boxes (x0, y0, x1, y1, score 0..1), like eg_detect()."""
    s = s255(logits)
    thr = int(c["thr"] * 255 + 0.5)
    cand = []
    for r, col in zip(*np.nonzero(s[..., 0] >= thr)):
        v = s[r, col]
        cx = col * CELL + (v[1] * CELL + 127) // 255
        cy = r * CELL + (v[2] * CELL + 127) // 255
        w = (v[3] * 160 + 127) // 255
        h = (v[4] * 120 + 127) // 255
        if h < c["min_h"] or w < 2:
            continue
        b = (min(max(cx - w // 2, 0), 160), min(max(cy - h // 2, 0), 120),
             min(max(cx + (w + 1) // 2, 0), 160), min(max(cy + (h + 1) // 2, 0), 120), int(v[0]))
        if len(cand) < MAX_CAND:
            cand.append(b)
        else:
            k = min(range(len(cand)), key=lambda i: (cand[i][4], i))
            if b[4] > cand[k][4]:
                cand[k] = b
    cand.sort(key=lambda b: -b[4])          # stable, like the firmware's insertion sort
    dets = []
    for b in cand:
        if len(dets) >= MAX_DETS:
            break
        drop = False
        for d in dets:
            i = _inter(b, d)
            if i and (i * 100 > c["nms"] * (_area(b) + _area(d) - i) or
                      (c["contain"] and i * 100 > c["contain"] * min(_area(b), _area(d)))):
                drop = True
                break
        if not drop:
            dets.append(b)
    return [(b[0], b[1], b[2], b[3], b[4] / 255) for b in dets]
