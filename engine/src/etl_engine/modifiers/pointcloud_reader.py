"""PointCloudReader : référence des nuages de points (LAS, LAZ, COPC) sans lire leurs points."""

from __future__ import annotations

import glob
import os
from collections.abc import Mapping
from typing import Any

import pyarrow as pa
from pydantic import Field

from etl_engine import paths
from etl_engine.pointcloud import core
from etl_engine.sdk import ConfigError, Crs, Emit, FilePath, Modifier, Params


class PointCloudReader(Modifier):
    name = "PointCloudReader"
    label = "Lecture de nuages de points"
    category = "Nuages de points"
    description = "Référence un ou plusieurs nuages de points LiDAR (LAS, LAZ, COPC) : une entité par fichier."
    help = (
        "Les points ne sont pas lus : chaque entité décrit un fichier (format, nombre de points, système de "
        "coordonnées, altitudes minimale et maximale, champs disponibles), d'après son en-tête, et porte son emprise "
        "comme géométrie : des milliers de dalles se référencent en quelques secondes, se voient sur la carte et se "
        "filtrent (par exemple avec ExtractByLocation sur une zone d'étude) avant d'être calculées. Le chemin accepte "
        "un fichier, un motif (D:/lidar/*.laz, **/*.copc.laz) ou une liste (« Autres fichiers »). « Système de "
        "coordonnées » remplace celui des fichiers (s'il manque ou s'il est faux) ; pour un système composé "
        "(Lambert-93 + altitude NGF), seule la partie plane est gardée."
    )
    inputs = ()
    rejected = False

    class Params(Params):
        path: FilePath = Field(
            "",
            title="Fichier",
            description="Fichier ou motif (*.laz, **/*.las).",
            examples=["D:/donnees/lidar/*.laz"],
        )
        paths: list[FilePath] = Field(
            default_factory=list, title="Autres fichiers", description="Fichiers ou motifs lus en plus de « Fichier »."
        )
        crs: Crs = Field("", title="Système de coordonnées", description="Vide = celui des fichiers.")
        add_filename: bool = Field(
            True, title="Ajouter le nom du fichier", description="Ajoute l'attribut « filename »."
        )

    def _patterns(self) -> list[str]:
        return [x for x in [self.params.path, *self.params.paths] if x]

    def _files(self) -> list[str]:
        files: list[str] = []
        for pattern in self._patterns():
            found = sorted(f for f in glob.glob(pattern, recursive=True) if os.path.isfile(f))
            for f in found:
                paths.check(f, "read")
            files.extend(found)
        return list(dict.fromkeys(files))

    def fingerprint_extra(self) -> str:
        parts = []
        for f in self._files():
            st = os.stat(f)
            parts.append(f"{f}:{st.st_mtime_ns}:{st.st_size}")
        return "|".join(parts)

    def output_schema(self, inputs: Mapping[str, pa.Schema | None]) -> dict[str, pa.Schema | None]:
        if not self._patterns():
            raise ConfigError("chemin du fichier non renseigné")
        extra = [pa.field("filename", pa.string())] if self.params.add_filename else []
        return {"output": core.pointcloud_schema(extra, self.params.crs or None)}

    def run(self, inputs: Mapping[str, Any], emit: Emit) -> None:
        if not self._patterns():
            raise ConfigError("chemin du fichier non renseigné")
        files = self._files()
        if not files:
            raise ConfigError(f"fichier introuvable : {self.params.path or ', '.join(self.params.paths)}")
        descs = []
        for uri in files:
            self.ctx.check_cancel()
            try:
                descs.append(core.describe(uri, self.params.crs or None))
            except Exception as exc:  # noqa: BLE001 - laspy lève des erreurs de types variés selon le défaut du fichier
                raise ConfigError(f"nuage de points illisible : {uri} ({exc})") from exc
        names = {"filename": [os.path.basename(u) for u in files]} if self.params.add_filename else None
        table = core.to_table(descs, names)
        points = sum(d["point_count"] for d in descs)
        self.ctx.info(f"{len(descs)} nuage(s) de points référencé(s), {points} point(s)")
        emit("output", table)
