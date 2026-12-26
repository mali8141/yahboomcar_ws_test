"""Evaluate saved occupancy-grid maps against a ground-truth grid rasterized
from the Gazebo world file.

Usage: python3 eval_maps.py <world.sdf> <out_dir> <label>=<map.yaml> ...

Ground truth: every collision box of the world is rasterized at 5 cm in the
world frame. Only obstacle *surface* cells (obstacle cells with a free
4-neighbour) count as occupied; obstacle interiors are excluded, because no
range sensor can observe them. Free = all cells inside the outer border that
are not obstacle. The map frame is assumed to coincide with the world frame
(robot spawns at x=y=yaw=0).
"""
import sys, json, os
import xml.etree.ElementTree as ET
import numpy as np
import yaml
from PIL import Image
from scipy import ndimage
from scipy.spatial import cKDTree

RES = 0.05
X0, Y0, X1, Y1 = -10.5, -10.5, 10.5, 10.5   # evaluation window [m]
W = int(round((X1 - X0) / RES)); H = int(round((Y1 - Y0) / RES))
TOL = 0.10                                   # tolerance for P/R [m]


def gt_grid(world):
    r = ET.parse(world).getroot()
    obst = np.zeros((H, W), bool)
    for m in r.findall('.//world/model'):
        mp = [float(v) for v in (m.findtext('pose') or '0 0 0 0 0 0').split()]
        for l in m.findall('link'):
            lp = [float(v) for v in (l.findtext('pose') or '0 0 0 0 0 0').split()]
            # visual-only links (e.g. landmark pillars) are still seen by the
            # rendering-based gpu_lidar and depth camera -> treat as obstacles
            shapes = l.findall('collision') or [v for v in l.findall('visual')
                                                 if v.find('geometry/box') is not None
                                                 and float(v.find('geometry/box/size').text.split()[2]) > 0.1]
            for c in shapes:
                b = c.find('geometry/box')
                if b is None:
                    continue
                cp = [float(v) for v in (c.findtext('pose') or '0 0 0 0 0 0').split()]
                sx, sy, _ = [float(v) for v in b.findtext('size').split()]
                cx, cy = mp[0] + lp[0] + cp[0], mp[1] + lp[1] + cp[1]
                # thin walls (1 cm) still occupy at least one cell
                sx, sy = max(sx, RES), max(sy, RES)
                i0 = int(np.floor((cx - sx / 2 - X0) / RES)); i1 = int(np.ceil((cx + sx / 2 - X0) / RES))
                j0 = int(np.floor((cy - sy / 2 - Y0) / RES)); j1 = int(np.ceil((cy + sy / 2 - Y0) / RES))
                obst[max(j0, 0):min(j1, H), max(i0, 0):min(i1, W)] = True
    # inside = everything within the outer border (|x|,|y| < 10)
    xs = X0 + (np.arange(W) + 0.5) * RES; ys = Y0 + (np.arange(H) + 0.5) * RES
    XX, YY = np.meshgrid(xs, ys)
    inside = (np.abs(XX) < 10.0) & (np.abs(YY) < 10.0)
    free = inside & ~obst
    surface = obst & ndimage.binary_dilation(free, structure=[[0, 1, 0], [1, 1, 1], [0, 1, 0]])
    gt = np.full((H, W), -1, np.int8)        # -1 = not evaluated
    gt[free] = 0
    gt[surface] = 1
    return gt, inside


def load_map(yml, T=(0.0, 0.0, 0.0)):
    meta = yaml.safe_load(open(yml))
    img = np.array(Image.open(os.path.join(os.path.dirname(yml), meta['image'])).convert('L'))
    p = (255 - img.astype(float)) / 255.0 if not meta.get('negate', 0) else img / 255.0
    lab = np.full(img.shape, -1, np.int8)
    lab[p > meta['occupied_thresh']] = 1
    lab[(p < meta['free_thresh']) & (img != 205)] = 0   # 205 = unknown as written by map_saver
    lab = np.flipud(lab)                       # row 0 = lowest y
    ox, oy = meta['origin'][:2]
    res = meta['resolution']
    out = np.full((H, W), -1, np.int8)
    # resample onto the evaluation grid (same 5 cm resolution, shifted origin)
    xs = X0 + (np.arange(W) + 0.5) * RES; ys = Y0 + (np.arange(H) + 0.5) * RES
    # world = R(th) * map + t  ->  map = R(-th) * (world - t)
    tx, ty, th = T
    XX, YY = np.meshgrid(xs, ys)
    c, s_ = np.cos(th), np.sin(th)
    mx = c * (XX - tx) + s_ * (YY - ty); my = -s_ * (XX - tx) + c * (YY - ty)
    ii = np.floor((mx - ox) / res).astype(int); jj = np.floor((my - oy) / res).astype(int)
    v = (ii >= 0) & (ii < lab.shape[1]) & (jj >= 0) & (jj < lab.shape[0])
    out[v] = lab[jj[v], ii[v]]
    return out


def icp(gt, m, iters=60, trim=0.6):
    # rigid 2D alignment of mapped obstacle cells onto true surfaces (point-to-point, trimmed)
    g = pts(gt == 1); tree = cKDTree(g)
    src = pts(m == 1)
    R = np.eye(2); t = np.zeros(2)
    for _ in range(iters):
        p = src @ R.T + t
        d, idx = tree.query(p)
        k = d < trim
        a, b = p[k], g[idx[k]]
        ca, cb = a.mean(0), b.mean(0)
        U, _, Vt = np.linalg.svd((a - ca).T @ (b - cb))
        dR = (U @ Vt).T
        if np.linalg.det(dR) < 0:
            Vt[1] *= -1; dR = (U @ Vt).T
        R = dR @ R; t = dR @ (t - ca) + cb
        trim = max(0.25, trim * 0.95)
    return float(t[0]), float(t[1]), float(np.arctan2(R[1, 0], R[0, 0]))


def pts(mask):
    j, i = np.nonzero(mask)
    return np.c_[X0 + (i + 0.5) * RES, Y0 + (j + 0.5) * RES]


def metrics(gt, m, inside):
    both = (gt >= 0) & (m >= 0)
    acc = float(np.mean(gt[both] == m[both]))
    cov = float(np.mean(m[gt == 0] >= 0))            # share of true free space that the map knows
    spill = int(np.sum((m >= 0) & ~inside))          # known cells outside the maze
    res = {'accuracy': acc, 'coverage': cov, 'known_outside_cells': spill}
    for k, name in ((1, 'occ'), (0, 'free')):
        g, s = pts(gt == k), pts((m == k) & (inside | (k == 1)))
        tg, ts = cKDTree(g), cKDTree(s)
        d_s2g, _ = tg.query(s)                       # map cell -> nearest true cell of same class
        d_g2s, _ = ts.query(pts((gt == k) & (m >= 0)))  # true cell (seen region) -> nearest map cell
        res[f'adnn_{name}'] = float(d_s2g.mean())
        res[f'prec_{name}'] = float(np.mean(d_s2g <= TOL))
        res[f'rec_{name}'] = float(np.mean(d_g2s <= TOL))
    return res


def overlay(gt, m, path):
    rgb = np.full((H, W, 3), 235, np.uint8)
    rgb[m == 0] = (255, 255, 255)
    rgb[gt == 1] = (120, 170, 255)             # true surfaces (blue)
    rgb[m == 1] = (20, 20, 20)                 # mapped obstacles (black)
    rgb[(m == 1) & (gt == 1)] = (0, 140, 60)   # exact match (green)
    Image.fromarray(np.flipud(rgb)).resize((W * 2, H * 2), Image.NEAREST).save(path)


if __name__ == '__main__':
    world, outdir = sys.argv[1], sys.argv[2]
    os.makedirs(outdir, exist_ok=True)
    gt, inside = gt_grid(world)
    rgb = np.full((H, W, 3), 235, np.uint8); rgb[gt == 0] = 255; rgb[gt == 1] = (20, 20, 20)
    Image.fromarray(np.flipud(rgb)).resize((W * 2, H * 2), Image.NEAREST).save(f'{outdir}/gt.png')
    allres = {}
    for arg in sys.argv[3:]:
        label, yml = arg.split('=', 1)
        m0 = load_map(yml)
        raw = metrics(gt, m0, inside)
        T = icp(gt, m0)
        m = load_map(yml, T)
        al = metrics(gt, m, inside)
        allres[label] = {'raw': raw, 'aligned': al,
                         'offset': {'tx_m': T[0], 'ty_m': T[1], 'yaw_deg': float(np.degrees(T[2]))}}
        overlay(gt, m0, f'{outdir}/overlay_raw_{label}.png')
        overlay(gt, m, f'{outdir}/overlay_{label}.png')
    json.dump(allres, open(f'{outdir}/metrics.json', 'w'), indent=2)
    print(json.dumps(allres, indent=2))
