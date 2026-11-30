"""PointCloudToRaster : raster d'un nuage de points (MNT, MNS, intensité, densité, classe majoritaire)."""

from __future__ import annotations

import math
import os
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pyarrow as pa
import rasterio
from pydantic import Field
from rasterio.errors import NotGeoreferencedWarning
from rasterio.fill import fillnodata
from rasterio.windows import Window

from etl_engine.blocking import collect
from etl_engine.data import GEOM, get_crs
from etl_engine.pointcloud import core as pc
from etl_engine.pointcloud.grid import (
    CELL_BYTES,
    KEY_BYTES,
    POINT_BYTES,
    SHARED_BYTES,
    Grid,
    Rect,
    Reducer,
    in_rects,
    shared_rects,
)
from etl_engine.raster import core, vrt
from etl_engine.sdk import ConfigError, Emit, Modifier, Params, ordered_map

Value = Literal["z", "intensity", "count", "density", "classification"]
Method = Literal["max", "min", "mean", "median", "majority"]
Returns = Literal["all", "first", "last", "single"]

RAW = {"z": "Z", "intensity": "intensity", "classification": "classification"}  # champ brut (entier) de chaque valeur
FILL_BYTES = 12  # mémoire d'un pixel pendant le comblement : lecture, masque, résultat

# fillnodata travaille sur une image en mémoire, sans géoréférence : son avertissement n'apprend rien
warnings.filterwarnings("ignore", category=NotGeoreferencedWarning, module=r"rasterio\.fill")


class PointCloudToRaster(Modifier):
    name = "PointCloudToRaster"
    label = "Nuage de points vers raster"
    category = "Nuages de points"
    mode = "blocking"  # lit tous les points de ses fichiers : compté parmi les nœuds lourds du run
    description = "Fait un raster d'un nuage de points : MNT, MNS, intensité, densité, classe majoritaire…"
    help = (
        "Chaque pixel de « Taille du pixel » prend une valeur calculée sur les points qui y tombent : « Valeur » (z, "
        "intensity, classification) réduite par « Calcul par pixel » (max, min, mean, median, majority : la valeur la "
        "plus fréquente), ou le nombre de points (count) ou leur densité (density : points par unité de surface). "
        "Recettes : MNS = z, max, toutes les classes ; MNT = z, mean, classes 2 (sol) et 9 (eau), avec « Combler les "
        "trous jusqu'à » quelques dizaines de mètres pour passer sous les bâtiments ; MNH = MNS - MNT dans "
        "RasterCalculator, puis hauteur des bâtiments avec ZonalStatistics (median ou max). Les pixels sont alignés sur "
        "une grille commune (multiples de la taille du pixel) : les dalles voisines se raccordent sans couture, et le "
        "comblement tient compte des dalles voisines. Le bruit (classes 7 et 18) et les points retenus (withheld) sont "
        "écartés, sauf si « Classes » les demande. Pour être assemblées, les dalles doivent avoir le même système de "
        "coordonnées. Les points sont lus par paquets dans la mémoire réglée dans Paramètres → Calcul ; median et "
        "majority gardent en mémoire les points d'une dalle."
    )
    rejected = False

    class Params(Params):
        cell_size: float = Field(
            1.0, gt=0, title="Taille du pixel", description="Dans l'unité du système des nuages (mètres en Lambert-93)."
        )
        value: Value = Field(
            "z",
            title="Valeur",
            description="z (altitude), intensity, classification, count (nombre de points) ou density (par unité de "
            "surface).",
        )
        method: Method = Field(
            "max",
            title="Calcul par pixel",
            description="max (MNS), min, mean (MNT), median ou majority ; sans effet pour count et density.",
        )
        classes: list[int] = Field(
            default_factory=list,
            title="Classes",
            description="Codes ASPRS gardés (2 : sol, 6 : bâtiment, 9 : eau…) ; vide = toutes sauf le bruit (7, 18).",
            examples=[[2, 9]],
        )
        returns: Returns = Field(
            "all", title="Retours", description="all (tous), first (premiers), last (derniers) ou single (uniques)."
        )
        fill_distance: float = Field(
            0.0,
            ge=0,
            title="Combler les trous jusqu'à",
            description="Distance (unité du système) jusqu'où les pixels sans point sont interpolés ; 0 = aucun "
            "comblement.",
        )
        mosaic: bool = Field(
            True,
            title="Assembler les dalles",
            description="Un seul raster pour tous les fichiers ; décoché : un raster par fichier, avec ses attributs.",
        )
        band_name: str = Field(
            "", title="Nom de la bande", description="Vide = le nom de la valeur ; sert dans RasterCalculator."
        )

    def _check(self) -> None:
        bad = [c for c in self.params.classes if not 0 <= c <= 255]
        if bad:
            raise ConfigError(f"classe invalide : {bad[0]} (de 0 à 255)")

    def _band(self) -> str:
        return self.params.band_name or self.params.value

    def output_schema(self, inputs: Mapping[str, pa.Schema | None]) -> dict[str, pa.Schema | None]:
        self._check()
        schema = inputs.get("input")
        pc.check_schema(schema)
        crs = get_crs(schema) if schema is not None else None
        if self.params.mosaic or schema is None:
            return {"output": core.raster_schema(crs=crs)}
        extra = [f for f in schema if f.name not in (pc.POINTCLOUD, GEOM)]
        return {"output": core.raster_schema(extra, crs)}

    def run(self, inputs: Mapping[str, Any], emit: Emit) -> None:
        self._check()
        p = self.params
        table = collect(inputs.get("input", ()))
        if table is None or table.num_rows == 0:
            self.ctx.warning("aucun nuage de points reçu ; rien n'est produit")
            return
        descs = pc.descriptors(table)
        if p.mosaic and len({d["crs"] for d in descs}) > 1:
            raise ConfigError(
                "les dalles à assembler doivent avoir le même système de coordonnées (sinon décocher « Assembler les "
                "dalles »)"
            )
        band = self._band()
        grids = [Grid.of_bounds(d["bounds"], p.cell_size) for d in descs]
        shared = shared_rects(grids, [d["crs"] for d in descs])
        reserve = SHARED_BYTES * sum(
            d["point_count"] * min(1.0, sum((c1 - c0 + 1) * (r1 - r0 + 1) for c0, c1, r0, r1 in rects) / g.cells)
            for d, g, rects in zip(descs, grids, shared, strict=True)
        )
        collected: dict[str | None, list[tuple[np.ndarray, np.ndarray, np.ndarray | None, float]]] = {}
        rasters, kept = [], 0
        for desc, grid, rects in zip(descs, grids, shared, strict=True):
            self.ctx.check_cancel()
            parts = collected.setdefault(desc["crs"], [])
            raster, count = self._tile(desc, grid, rects, band, int(reserve), parts)
            rasters.append(raster)
            kept += count
        self._join_shared(rasters, grids, shared, collected)
        if not kept:
            self.ctx.warning("aucun point retenu (classes, retours) : le raster est vide")
        if p.fill_distance > 0 and p.value not in ("count", "density"):
            rasters = self._fill(rasters, band)
        if p.mosaic:
            _, mosaic = vrt.mosaic(rasters, core.output_path(self.ctx, band, ".vrt"), [band])
            out = core.to_table([mosaic])
        else:
            out = core.to_table(rasters, pc.attributes_of(table) or None)
        self.ctx.info(f"{kept} point(s) retenu(s) dans {len(descs)} fichier(s), pixels de {p.cell_size}")
        emit("output", out)

    # ------------------------------------------------------------------ une dalle
    def _method(self) -> str:
        return "count" if self.params.value in ("count", "density") else self.params.method

    def _tile(
        self, desc: dict[str, Any], grid: Grid, rects: list[Rect], band: str, reserve: int, parts: list
    ) -> tuple[dict[str, Any], int]:
        """Le raster d'un fichier (GeoTIFF dans le dossier du nœud) et le nombre de points retenus. Les points des
        pixels partagés avec d'autres fichiers (`rects`) sont mis de côté dans `parts` : (colonnes, rangées, valeurs
        réelles, pas de quantification)."""
        p = self.params
        method = self._method()
        fixed = reserve + grid.cells * CELL_BYTES
        if method in ("median", "majority"):
            fixed += desc["point_count"] * KEY_BYTES
        chunk = (pc.budget_bytes() - fixed) // POINT_BYTES
        if grid.cells >= 2**31 or chunk < pc.MIN_CHUNK:
            raise pc.too_big(desc["uri"], fixed + pc.MIN_CHUNK * POINT_BYTES)
        reducer = Reducer(method, grid.cells, np.int32)  # valeurs brutes d'un fichier : 32 bits au plus
        local = [grid.local(rect) for rect in rects]
        kept = 0
        scale, offset = 1.0, 0.0
        with pc.open_points(desc["uri"], [p.value]) as reader:
            scales, offsets = list(reader.header.scales), list(reader.header.offsets)
            if p.value == "z":
                scale, offset = float(scales[2]), float(offsets[2])
            for points in reader.chunk_iterator(int(chunk)):
                self.ctx.check_cancel()
                # pixels de tous les points (calcul entier rapide), puis un seul masque : moins de copies
                index, keep, col, row = grid.pixels(np.asarray(points.X), np.asarray(points.Y), scales, offsets)
                keep &= pc.keep_mask(points, p.classes, p.returns)
                raw = None if method == "count" else np.asarray(getattr(points, RAW[p.value]))
                reducer.add(index[keep], None if raw is None else raw[keep])
                if local:
                    mine = keep & in_rects(col, row, local)
                    if mine.any():
                        real = None if raw is None else raw[mine] * scale + offset
                        global_col = col[mine].astype(np.int64) + grid.col0
                        global_row = grid.row1 - row[mine].astype(np.int64)
                        parts.append((global_col, global_row, real, scale))
                kept += int(np.count_nonzero(keep))
                self.ctx.progress(len(points))
        data = reducer.result(scale, offset)
        if p.value == "density":
            data /= p.cell_size**2
        stem = os.path.splitext(os.path.basename(desc["uri"]))[0]
        array = data.reshape(grid.height, grid.width)
        temporary = p.fill_distance > 0 and method != "count"  # réécrite après comblement : compression rapide
        return self._write(array, grid.transform, desc["crs"], f"{stem}_{band}", band, temporary), kept

    def _write(
        self, array: np.ndarray, transform: list[float], crs: str | None, name: str, band: str, temporary: bool = False
    ) -> dict:
        height, width = array.shape
        grid = {"crs": crs, "transform": transform, "width": width, "height": height}
        path = core.output_path(self.ctx, name)
        profile = core.profile_like({**grid, "count": 1, "dtype": "float32", "nodata": float("nan")})
        if temporary:
            profile["compress"] = "LZW"
        with core.writer(path, profile, [band]) as dst:
            dst.write(array.astype("float32", copy=False), 1)
        return core.describe(str(path), [band])

    # ------------------------------------------------------------------ pixels partagés entre fichiers
    def _join_shared(
        self, rasters: list[dict[str, Any]], grids: list[Grid], shared: list[list[Rect]], collected: dict
    ) -> None:
        """Recalcule les pixels partagés par plusieurs fichiers (limite de dalles hors multiple du pas, recouvrement)
        sur les points de tous ces fichiers, et les réécrit dans chaque raster concerné : la mosaïque est alors
        identique au calcul sur un seul fichier, quelle que soit la dalle qui l'emporte."""
        method = self._method()
        for crs, parts in collected.items():
            if not parts:
                continue
            col = np.concatenate([part[0] for part in parts])
            row = np.concatenate([part[1] for part in parts])
            step = min(part[3] for part in parts)  # le pas le plus fin des fichiers : valeurs réelles exactes
            values = None if method == "count" else np.round(np.concatenate([part[2] for part in parts]) / step)
            parts.clear()
            bounds = (int(col.min()), int(col.max()), int(row.min()), int(row.max()))
            span = bounds[1] - bounds[0] + 1
            keys, inverse = np.unique((row - bounds[2]) * span + (col - bounds[0]), return_inverse=True)
            reducer = Reducer(method, len(keys))
            reducer.add(inverse.ravel(), None if values is None else values.astype(np.int64))
            combined = reducer.result(step if method != "count" else 1.0, 0.0)
            if self.params.value == "density":
                combined /= self.params.cell_size**2
            for raster, grid, rects in zip(rasters, grids, shared, strict=True):
                if rects and raster["crs"] == crs:
                    _patch(raster["uri"], grid, rects, keys, combined, bounds)

    # ------------------------------------------------------------------ comblement des trous
    def _fill(self, rasters: list[dict[str, Any]], band: str) -> list[dict[str, Any]]:
        """Interpole les pixels sans point jusqu'à « Combler les trous jusqu'à ». Chaque dalle est comblée sur sa
        fenêtre élargie de cette distance dans la mosaïque de toutes les dalles : le résultat ne dépend pas du
        découpage en dalles (pas de couture)."""
        margin = math.ceil(self.params.fill_distance / self.params.cell_size)
        groups: dict[str | None, list[int]] = {}
        for i, raster in enumerate(rasters):
            groups.setdefault(raster["crs"], []).append(i)
        out = list(rasters)
        budget = pc.budget_bytes()
        for indexes in groups.values():
            raw = [rasters[i] for i in indexes]
            path, mosaic = vrt.mosaic(raw, core.output_path(self.ctx, f"{band}_brut", ".vrt"), [band])
            largest = max((r["width"] + 2 * margin) * (r["height"] + 2 * margin) for r in raw) * FILL_BYTES
            if largest > budget:
                raise pc.too_big(raw[0]["uri"], largest)
            workers = max(1, min(self.ctx.workers, budget // (2 * largest)))
            filled = ordered_map(lambda r, m=mosaic: self._fill_tile(m, r, margin, band), raw, workers, self.ctx)
            for i, desc in zip(indexes, filled, strict=True):
                out[i] = desc
            Path(path).unlink(missing_ok=True)
            for r in raw:
                Path(r["uri"]).unlink(missing_ok=True)
        return out

    def _fill_tile(self, mosaic: dict[str, Any], raster: dict[str, Any], margin: int, band: str) -> dict[str, Any]:
        cell = abs(mosaic["transform"][0])
        col = round((raster["transform"][2] - mosaic["transform"][2]) / cell)
        row = round((mosaic["transform"][5] - raster["transform"][5]) / cell)
        col0, row0 = max(0, col - margin), max(0, row - margin)
        col1 = min(mosaic["width"], col + raster["width"] + margin)
        row1 = min(mosaic["height"], row + raster["height"] + margin)
        with core.gdal_env(), rasterio.open(mosaic["uri"]) as ds:
            data = ds.read(1, window=Window(col0, row0, col1 - col0, row1 - row0))
        valid = ~np.isnan(data)
        if valid.any() and not valid.all():
            data = fillnodata(
                data, mask=valid.astype("uint8"), max_search_distance=float(margin), smoothing_iterations=0
            )
        center = data[row - row0 : row - row0 + raster["height"], col - col0 : col - col0 + raster["width"]]
        name = Path(raster["uri"]).stem.rsplit("_", 1)[0]  # le nom du fichier brut, sans son suffixe unique
        return self._write(center, raster["transform"], raster["crs"], name, band)


def _patch(
    uri: str, grid: Grid, rects: list[Rect], keys: np.ndarray, values: np.ndarray, bounds: tuple[int, int, int, int]
) -> None:
    """Réécrit dans le GeoTIFF `uri` les pixels de `rects` qui ont une valeur recalculée (`keys` triées, codées sur
    `bounds` : col0, col1, row0, row1 globaux)."""
    col0, col1, row0, row1 = bounds
    span = col1 - col0 + 1
    with core.gdal_env(), rasterio.open(uri, "r+") as dst:
        for c0, c1, r0, r1 in rects:
            window = Window(c0 - grid.col0, grid.row1 - r1, c1 - c0 + 1, r1 - r0 + 1)
            data = dst.read(1, window=window)
            rows, cols = np.meshgrid(np.arange(r1, r0 - 1, -1), np.arange(c0, c1 + 1), indexing="ij")
            wanted = (rows - row0) * span + (cols - col0)
            position = np.clip(np.searchsorted(keys, wanted), 0, len(keys) - 1)
            found = (cols >= col0) & (cols <= col1) & (rows >= row0) & (rows <= row1) & (keys[position] == wanted)
            if found.any():
                data[found] = values[position[found]]
                dst.write(data, 1, window=window)
