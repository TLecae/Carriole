"""Points vers pixels : grille alignée sur des multiples de la taille du pixel, réductions vectorisées par pixel.

Toutes les grilles d'un même pas partagent l'origine 0 : le pixel d'un point est (floor(x / pas), floor(y / pas)),
quelle que soit la dalle. Deux dalles voisines tombent donc sur la même grille et se raccordent sans couture.

Les valeurs sont réduites sous leur forme brute, entière (Z en unités de l'échelle du fichier, intensité, classe), puis
converties (× échelle + décalage) à la fin : min, max, médiane et valeur majoritaire restent exactes.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import shapely

POINT_BYTES = 120  # mémoire d'un point d'un paquet pendant le calcul : enregistrement brut, x, y, indices, masques
KEY_BYTES = 40  # mémoire d'un point gardé pour median / majority : clé int64, sa copie concaténée, tri, pixel, valeur
CELL_BYTES = 28  # mémoire d'un pixel : accumulateur, compte, résultat en float64 puis float32
SHARED_BYTES = 48  # mémoire d'un point d'un pixel partagé entre fichiers : colonne, rangée, valeur, copies

_SHIFT = 2**31  # une valeur brute (int32 au plus) + 2**31 tient dans les 32 bits bas d'une clé
_LOW = 2**32 - 1


@dataclass(frozen=True)
class Grid:
    """Grille d'une dalle : `col0` est la colonne globale (floor(x / pas)) du premier pixel, `row1` la rangée globale
    (floor(y / pas)) du pixel du haut."""

    cell: float
    col0: int
    row1: int
    width: int
    height: int

    @classmethod
    def of_bounds(cls, bounds: list[float], cell: float) -> Grid:
        """La grille qui couvre `bounds` (xmin, ymin, zmin, xmax, ymax, zmax)."""
        xmin, ymin, _, xmax, ymax, _ = bounds
        col0, col1 = math.floor(xmin / cell), math.floor(xmax / cell)
        row0, row1 = math.floor(ymin / cell), math.floor(ymax / cell)
        return cls(cell, col0, row1, col1 - col0 + 1, row1 - row0 + 1)

    @property
    def cells(self) -> int:
        return self.width * self.height

    @property
    def col1(self) -> int:
        return self.col0 + self.width - 1

    @property
    def row0(self) -> int:
        return self.row1 - self.height + 1

    @property
    def transform(self) -> list[float]:
        return [self.cell, 0.0, self.col0 * self.cell, 0.0, -self.cell, (self.row1 + 1) * self.cell]

    def local(self, rect: Rect) -> Rect:
        """Un rectangle global en colonnes et lignes de cette grille (lignes comptées depuis le haut)."""
        c0, c1, r0, r1 = rect
        return c0 - self.col0, c1 - self.col0, self.row1 - r1, self.row1 - r0

    def pixels(
        self, xs: np.ndarray, ys: np.ndarray, scales: Sequence[float], offsets: Sequence[float]
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Pixel des points d'après leurs coordonnées brutes (les entiers du fichier, × échelle + décalage) : (indice
        ligne × largeur + colonne, masque des points dans la grille, colonne, ligne). Un en-tête dont l'emprise est trop
        étroite ne fait pas planter : ses points hors grille sont écartés.

        En entiers 32 bits, exact, quand le pas est un multiple de l'échelle et le décalage un multiple de l'échelle
        (cas courant : échelle 0,01 ou 0,001, pas de 0,5 m, décalage rond) : deux fois plus rapide qu'en flottants."""
        steps = [_ratio(self.cell, s) for s in scales[:2]]
        shifts = [_ratio(o, s) for o, s in zip(offsets[:2], scales[:2], strict=True)]
        exact = None not in shifts and all(k is not None and k > 0 for k in steps) and _fits(xs) and _fits(ys)
        if exact:
            (kx, ky), (sx, sy) = steps, shifts
            qx, rx = divmod(sx, kx)
            qy, ry = divmod(sy, ky)
            col = np.floor_divide(xs.astype(np.int32, copy=False) + np.int32(rx), np.int32(kx))
            col += np.int32(qx - self.col0)
            row = np.int32(self.row1 - qy) - np.floor_divide(
                ys.astype(np.int32, copy=False) + np.int32(ry), np.int32(ky)
            )
            width, unsigned = np.int32(self.width), np.uint32
        else:
            col = (np.floor((xs * scales[0] + offsets[0]) / self.cell) - self.col0).astype(np.int64)
            row = (self.row1 - np.floor((ys * scales[1] + offsets[1]) / self.cell)).astype(np.int64)
            width, unsigned = np.int64(self.width), np.uint64
        inside = (col.view(unsigned) < self.width) & (row.view(unsigned) < self.height)
        return row * width + col, inside, col, row


def _ratio(value: float, step: float) -> int | None:
    """`value / step` s'il est entier (à l'arrondi près), sinon None."""
    if not step:
        return None
    q = value / step
    r = round(q)
    return r if abs(q - r) <= 1e-9 * max(1.0, abs(q)) else None


def _fits(raw: np.ndarray) -> bool:
    """Les coordonnées brutes laissent de la marge en 32 bits (décalages ajoutés sans débordement)."""
    return not len(raw) or (raw.dtype.itemsize <= 4 and int(raw.min()) > -(2**30) and int(raw.max()) < 2**30)


Rect = tuple[int, int, int, int]  # col0, col1, row0, row1 globaux, bornes comprises


def shared_rects(grids: list[Grid], keys: list[object]) -> list[list[Rect]]:
    """Pour chaque grille, les rectangles de pixels qu'elle partage avec les autres grilles de même clé (même système) :
    une bande d'un pixel quand la limite entre deux dalles ne tombe pas sur un multiple du pas, une zone entière quand
    des fichiers se recouvrent ; rien quand les dalles se touchent sur une limite de pixel (cas courant)."""
    # boîtes en coordonnées de pixels, fermées à droite d'un demi-pixel : se toucher sur un bord n'est pas partager
    boxes = shapely.box(
        [g.col0 for g in grids], [g.row0 for g in grids], [g.col1 + 0.5 for g in grids], [g.row1 + 0.5 for g in grids]
    )
    first, second = shapely.STRtree(boxes).query(boxes, predicate="intersects")
    out: list[list[Rect]] = [[] for _ in grids]
    for i, j in zip(first.tolist(), second.tolist(), strict=True):  # paires de fichiers voisins, pas d'entités
        if i == j or keys[i] != keys[j]:
            continue
        a, b = grids[i], grids[j]
        out[i].append((max(a.col0, b.col0), min(a.col1, b.col1), max(a.row0, b.row0), min(a.row1, b.row1)))
    return out


def in_rects(col: np.ndarray, row: np.ndarray, rects: list[Rect]) -> np.ndarray:
    """Masque des points dont le pixel tombe dans l'un des rectangles."""
    mask = np.zeros(len(col), dtype=bool)
    for c0, c1, r0, r1 in rects:
        mask |= (col >= c0) & (col <= c1) & (row >= r0) & (row <= r1)
    return mask


class Reducer:
    """Réduction par pixel des valeurs brutes des points, paquet après paquet : max, min, mean, count (sans valeur),
    median et majority (toutes les valeurs de la dalle triées en une fois)."""

    def __init__(self, method: str, cells: int, dtype: type = np.int64) -> None:
        """`dtype` : entier des valeurs brutes (int32 pour celles d'un fichier : `ufunc.at` plus rapide)."""
        self.method = method
        self.cells = cells
        self.keys: list[np.ndarray] = []
        if method == "max":
            self.acc = np.full(cells, np.iinfo(dtype).min, dtype=dtype)
        elif method == "min":
            self.acc = np.full(cells, np.iinfo(dtype).max, dtype=dtype)
        elif method in ("mean", "count"):
            self.count = np.zeros(cells, dtype=np.int64)
            if method == "mean":
                self.sum = np.zeros(cells, dtype=np.float64)

    def add(self, index: np.ndarray, values: np.ndarray | None) -> None:
        if not len(index):
            return
        method = self.method
        if method in ("max", "min"):
            ufunc = np.maximum if method == "max" else np.minimum
            ufunc.at(self.acc, index, values.astype(self.acc.dtype, copy=False))
        elif method == "count":
            self.count += np.bincount(index, minlength=self.cells)
        elif method == "mean":
            self.count += np.bincount(index, minlength=self.cells)
            self.sum += np.bincount(index, weights=values, minlength=self.cells)
        else:  # median, majority : clé triable (pixel, valeur) sur un entier
            self.keys.append((index.astype(np.int64) << 32) | (values.astype(np.int64) + _SHIFT))

    def result(self, scale: float = 1.0, offset: float = 0.0) -> np.ndarray:
        """Valeur de chaque pixel (float64), convertie en unités réelles ; NaN sans point (0 pour count)."""
        method = self.method
        if method == "count":
            return self.count.astype(np.float64)
        if method in ("max", "min"):
            limits = np.iinfo(self.acc.dtype)
            empty = self.acc == (limits.min if method == "max" else limits.max)
            out = self.acc * scale + offset
            out[empty] = np.nan
            return out
        if method == "mean":
            out = np.full(self.cells, np.nan)
            np.divide(self.sum, self.count, out=out, where=self.count > 0)
            return out * scale + offset
        out = np.full(self.cells, np.nan)
        if not self.keys:
            return out
        keys = np.concatenate(self.keys)
        self.keys = []
        keys.sort()
        pixel = keys >> 32
        value = (keys & _LOW) - _SHIFT
        if method == "median":
            starts = np.flatnonzero(np.r_[True, pixel[1:] != pixel[:-1]])
            counts = np.diff(np.r_[starts, len(keys)])
            middle = (value[starts + (counts - 1) // 2] + value[starts + counts // 2]) / 2
            out[pixel[starts]] = middle * scale + offset
            return out
        # majority : la plus longue suite de valeurs égales de chaque pixel ; à égalité, la plus petite valeur
        runs = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1]])
        lengths = np.diff(np.r_[runs, len(keys)])
        run_pixel = pixel[runs]
        firsts = np.flatnonzero(np.r_[True, run_pixel[1:] != run_pixel[:-1]])
        best = np.repeat(np.maximum.reduceat(lengths, firsts), np.diff(np.r_[firsts, len(runs)]))
        winners = np.flatnonzero(lengths == best)
        first_winner = winners[np.r_[True, run_pixel[winners][1:] != run_pixel[winners][:-1]]]
        out[run_pixel[first_winner]] = value[runs[first_winner]] * scale + offset
        return out
