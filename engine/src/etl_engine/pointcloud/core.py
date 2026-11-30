"""Nuages de points dans le flux : modèle de données, lecture par paquets, budget mémoire.

**Un port nuage de points est une table Arrow dont chaque ligne est un fichier LAS, LAZ ou COPC** (ADR 0061). Colonnes :
- `pointcloud` : structure (uri, format, version, point_format, point_count, crs, bounds, dimensions), lue dans
  l'en-tête du fichier ;
- `geometry` : l'emprise 2D du fichier (WKB), dans le système du premier fichier de la table : l'inspecteur la montre
  sur la carte, et ExtractByLocation, les jointures… travaillent dessus comme sur n'importe quelle entité ;
- les autres colonnes sont des attributs (nom du fichier…).

Les points ne passent jamais par Arrow : les modificateurs qui en ont besoin les lisent dans le fichier, par paquets
dont la taille découle du budget mémoire du run (*Paramètres → Calcul*).
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from typing import Any

import laspy
import numpy as np
import pyarrow as pa
import pyproj
import shapely

from etl_engine import duck
from etl_engine.data import GEOM, transformer, with_crs
from etl_engine.sdk import ConfigError

POINTCLOUD = "pointcloud"
NOISE = (7, 18)  # classes ASPRS du bruit (bas, haut) : écartées, sauf si « Classes » les demande
MIN_CHUNK = (
    50_000  # points d'un paquet au moins : la taille d'un bloc LAZ, en deçà la décompression perd son parallélisme
)

STRUCT = pa.struct(
    [
        ("uri", pa.string()),
        ("format", pa.string()),
        ("version", pa.string()),
        ("point_format", pa.int16()),
        ("point_count", pa.int64()),
        ("crs", pa.string()),
        ("bounds", pa.list_(pa.float64())),  # xmin, ymin, zmin, xmax, ymax, zmax
        ("dimensions", pa.list_(pa.string())),
    ]
)

_DS = laspy.DecompressionSelection
FIELDS = {"z": _DS.Z, "intensity": _DS.INTENSITY, "classification": _DS.CLASSIFICATION}


# ------------------------------------------------------------------ descripteurs et tables
def crs_name(crs: pyproj.CRS | None) -> str | None:
    """Le système plan d'un fichier : la partie horizontale d'un système composé (Lambert-93 + NGF-IGN69 →
    EPSG:2154)."""
    if crs is None:
        return None
    if crs.is_compound and crs.sub_crs_list:
        crs = crs.sub_crs_list[0]
    authority = crs.to_authority()
    return f"{authority[0]}:{authority[1]}" if authority else crs.to_wkt()


def describe(uri: str, crs: str | None = None) -> dict[str, Any]:
    """Métadonnées d'un fichier LAS/LAZ/COPC, lues dans son en-tête (aucun point n'est lu). `crs` remplace celui du
    fichier."""
    with laspy.open(uri) as reader:
        header = reader.header
        if not crs:
            try:
                crs = crs_name(header.parse_crs())
            except Exception:  # noqa: BLE001 - un SCR illisible (WKT abîmé) laisse le système inconnu
                crs = None
        copc = any(getattr(vlr, "user_id", "") == "copc" for vlr in header.vlrs)
        return {
            "uri": uri,
            "format": "COPC" if copc else ("LAZ" if header.are_points_compressed else "LAS"),
            "version": str(header.version),
            "point_format": int(header.point_format.id),
            "point_count": int(header.point_count),
            "crs": crs,
            "bounds": [float(v) for v in (*header.mins, *header.maxs)],
            "dimensions": list(header.point_format.dimension_names),
        }


def to_table(descs: Sequence[dict[str, Any]], attributes: dict[str, Sequence[Any]] | None = None) -> pa.Table:
    """Table de nuages de points : colonne `pointcloud`, emprise `geometry`, attributs facultatifs."""
    crs = next((d["crs"] for d in descs if d.get("crs")), None)
    boxes = []
    for d in descs:
        xmin, ymin, _, xmax, ymax, _ = d["bounds"]
        if crs and d.get("crs") and d["crs"] != crs:  # emprise ramenée au système du premier fichier
            xmin, ymin, xmax, ymax = transformer(d["crs"], crs).transform_bounds(xmin, ymin, xmax, ymax)
        boxes.append(shapely.box(xmin, ymin, xmax, ymax))
    columns: dict[str, pa.Array] = {POINTCLOUD: pa.array([dict(d) for d in descs], STRUCT)}
    for name, values in (attributes or {}).items():
        columns[name] = pa.array(list(values))
    columns[GEOM] = pa.array(shapely.to_wkb(np.array(boxes, dtype=object)), pa.binary())
    return with_crs(pa.table(columns), crs)


def descriptors(table: pa.Table) -> list[dict[str, Any]]:
    """Les fichiers d'une table, un dictionnaire par ligne."""
    if POINTCLOUD not in table.column_names:
        raise ConfigError("l'entrée n'est pas un nuage de points : elle n'a pas de colonne « pointcloud »")
    return table.column(POINTCLOUD).to_pylist()


def attributes_of(table: pa.Table) -> dict[str, list[Any]]:
    """Les colonnes autres que `pointcloud` et `geometry` (attributs des fichiers)."""
    return {n: table.column(n).to_pylist() for n in table.column_names if n not in (POINTCLOUD, GEOM)}


def pointcloud_schema(extra: Sequence[pa.Field] = (), crs: str | None = None) -> pa.Schema:
    """Schéma d'un port nuage de points (pour `output_schema`)."""
    return with_crs(
        pa.schema([pa.field(POINTCLOUD, STRUCT), *extra, pa.field(GEOM, pa.binary())]).empty_table(), crs
    ).schema


def check_schema(schema: pa.Schema | None) -> None:
    if schema is not None and POINTCLOUD not in schema.names:
        raise ConfigError("l'entrée n'est pas un nuage de points : elle n'a pas de colonne « pointcloud »")


# ------------------------------------------------------------------ lecture des points
def open_points(uri: str, fields: Iterable[str] = ()) -> laspy.LasReader:
    """Lecteur d'un fichier qui ne décompresse (LAZ 1.4) que les champs utiles : x, y, retours, classe et ses
    indicateurs (filtres), plus `fields` (z, intensity).

    La décompression LAZ (lazrs) se répartit sur un pool de threads propre au processus, créé à la première lecture :
    il prend le budget de cœurs du moteur (*Paramètres → Calcul*), sauf si `RAYON_NUM_THREADS` est déjà posé. Lire
    les fichiers l'un après l'autre avec ce pool va bien plus vite que plusieurs lectures en parallèle (le décodeur
    simple garde le GIL).
    """
    os.environ.setdefault("RAYON_NUM_THREADS", str(duck.machine_threads()))
    selection = _DS.base() | _DS.CLASSIFICATION | _DS.FLAGS
    for name in fields:
        selection |= FIELDS.get(name, _DS(0))
    try:
        return laspy.open(
            uri,
            laz_backend=(laspy.LazBackend.LazrsParallel, laspy.LazBackend.Lazrs),
            decompression_selection=selection,
        )
    except (OSError, laspy.LaspyException) as exc:
        raise ConfigError(f"nuage de points illisible : {uri} ({exc})") from exc


def class_mask(cls: np.ndarray, classes: Sequence[int]) -> np.ndarray:
    """Points des `classes` (vide = toutes sauf le bruit) : quelques comparaisons directes, une table au-delà
    (`np.isin` est dix fois plus lent sur des dizaines de millions de points)."""
    if not classes:
        return (cls != NOISE[0]) & (cls != NOISE[1])
    if len(classes) <= 4:
        mask = cls == classes[0]
        for code in classes[1:]:
            mask |= cls == code
        return mask
    table = np.zeros(256, dtype=bool)
    table[list(classes)] = True
    return table[cls]


def keep_mask(points: Any, classes: Sequence[int], returns: str) -> np.ndarray:
    """Points gardés d'un paquet : `classes` (vide = toutes sauf le bruit), jamais les points retenus (*withheld*),
    et les retours demandés (all, first, last, single)."""
    keep = class_mask(np.asarray(points.classification), classes)
    keep &= np.asarray(points.withheld) == 0
    if returns != "all":
        number = np.asarray(points.return_number)
        count = np.asarray(points.number_of_returns)
        if returns == "first":
            keep &= number <= 1
        elif returns == "last":
            keep &= number >= count
        else:
            keep &= count <= 1
    return keep


def budget_bytes() -> int:
    """Mémoire d'un nœud lourd pendant son calcul : le budget du run (*Paramètres → Calcul*) partagé entre les nœuds
    lourds qui tournent ensemble."""
    return int(duck.run_memory_mb() * 2**20 // duck.heavy_share())


def too_big(uri: str, needed: int) -> ConfigError:
    """Fichier trop gros pour le budget mémoire : le message dit quoi faire."""
    return ConfigError(
        f"nuage de points trop gros pour la mémoire réglée : {os.path.basename(uri)} demande environ "
        f"{needed / 2**20:.0f} Mo ({budget_bytes() / 2**20:.0f} Mo disponibles) ; choisir max, min ou mean, agrandir "
        "le pixel, découper les dalles ou augmenter la mémoire dans Paramètres → Calcul"
    )
