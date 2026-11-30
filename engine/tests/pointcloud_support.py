"""Nuages de points de test : de petits fichiers LAS/LAZ synthétiques, sans réseau."""

from __future__ import annotations

from pathlib import Path

import laspy
import numpy as np
import pyarrow as pa
import pyproj
from etl_engine.pointcloud import core


def make_las(
    path: Path,
    x,
    y,
    z,
    *,
    classification=None,
    intensity=None,
    return_number=None,
    number_of_returns=None,
    withheld=None,
    crs: str | None = "EPSG:2154",
    point_format: int = 6,
) -> Path:
    """Écrit les points en LAS ou LAZ (selon l'extension de `path`), coordonnées au centimètre."""
    x, y, z = (np.asarray(v, dtype="float64") for v in (x, y, z))
    header = laspy.LasHeader(point_format=point_format, version="1.4")
    header.scales = [0.01, 0.01, 0.01]
    header.offsets = [float(np.floor(x.min())) if len(x) else 0.0, float(np.floor(y.min())) if len(y) else 0.0, 0.0]
    if crs:
        header.add_crs(pyproj.CRS(crs))
    las = laspy.LasData(header)
    las.x, las.y, las.z = x, y, z
    n = len(x)
    las.classification = np.asarray(classification if classification is not None else np.full(n, 2), dtype="uint8")
    if intensity is not None:
        las.intensity = np.asarray(intensity, dtype="uint16")
    las.return_number = np.asarray(return_number if return_number is not None else np.ones(n), dtype="uint8")
    las.number_of_returns = np.asarray(
        number_of_returns if number_of_returns is not None else np.ones(n), dtype="uint8"
    )
    if withheld is not None:
        las.withheld = np.asarray(withheld, dtype="uint8")
    las.write(path)
    return path


def grid_points(x0: float, y0: float, size: float, step: float) -> tuple[np.ndarray, np.ndarray]:
    """Un point au centre de chaque maille de `step` sur un carré de côté `size`."""
    centers = np.arange(step / 2, size, step)
    xx, yy = np.meshgrid(x0 + centers, y0 + centers)
    return xx.ravel(), yy.ravel()


def cloud_table(*paths: Path | str, **attributes: list) -> pa.Table:
    """Table de nuages de points (une ligne par fichier), comme la produirait PointCloudReader."""
    return core.to_table([core.describe(str(p)) for p in paths], attributes or None)
