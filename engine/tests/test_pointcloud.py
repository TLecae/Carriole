"""Nuages de points : PointCloudReader (en-têtes, emprises) et PointCloudToRaster (MNT, MNS…)."""

import numpy as np
import pytest
import shapely
from etl_engine.data import GEOM, get_crs
from etl_engine.modifiers.pointcloud_reader import PointCloudReader
from etl_engine.modifiers.reader import Reader
from etl_engine.pointcloud import core
from etl_engine.sdk import ConfigError, Context
from etl_engine.testing import run_modifier
from pointcloud_support import make_las


def _ctx(tmp_path) -> Context:
    return Context(work_dir=tmp_path / "work")


# ------------------------------------------------------------------ lecture
def test_reader_describes_files_from_their_header(tmp_path):
    make_las(tmp_path / "a.laz", [600000.5, 600010.0], [6500000.0, 6500020.0], [150.0, 162.5], classification=[2, 6])
    make_las(tmp_path / "b.las", [600100.0], [6500000.0], [151.0])
    out = run_modifier(PointCloudReader, {"path": str(tmp_path / "*.la?")})["output"]
    assert out.column("filename").to_pylist() == ["a.laz", "b.las"]
    a, b = core.descriptors(out)
    assert (a["format"], a["version"], a["point_format"], a["point_count"]) == ("LAZ", "1.4", 6, 2)
    assert (b["format"], b["point_count"]) == ("LAS", 1)
    assert a["crs"] == "EPSG:2154" and get_crs(out) == "EPSG:2154"
    assert a["bounds"] == pytest.approx([600000.5, 6500000.0, 150.0, 600010.0, 6500020.0, 162.5])
    assert {"X", "Y", "Z", "classification", "intensity"} <= set(a["dimensions"])
    box = shapely.from_wkb(out.column(GEOM)[0].as_py())
    assert box.bounds == pytest.approx((600000.5, 6500000.0, 600010.0, 6500020.0))


def test_reader_keeps_the_plane_part_of_a_compound_crs_and_can_force_one(tmp_path):
    make_las(tmp_path / "c.laz", [1.0, 2.0], [1.0, 2.0], [0.0, 1.0], crs="EPSG:2154+5720")
    make_las(tmp_path / "n.laz", [1.0, 2.0], [1.0, 2.0], [0.0, 1.0], crs=None)
    compound = run_modifier(PointCloudReader, {"path": str(tmp_path / "c.laz")})["output"]
    assert core.descriptors(compound)[0]["crs"] == "EPSG:2154"
    unknown = run_modifier(PointCloudReader, {"path": str(tmp_path / "n.laz")})["output"]
    assert core.descriptors(unknown)[0]["crs"] is None
    forced = run_modifier(PointCloudReader, {"path": str(tmp_path / "n.laz"), "crs": "EPSG:3945"})["output"]
    assert core.descriptors(forced)[0]["crs"] == "EPSG:3945" and get_crs(forced) == "EPSG:3945"


def test_reader_errors_and_fingerprint(tmp_path):
    with pytest.raises(ConfigError, match="non renseigné"):
        run_modifier(PointCloudReader, {})
    with pytest.raises(ConfigError, match="introuvable"):
        run_modifier(PointCloudReader, {"path": str(tmp_path / "absent.laz")})
    (tmp_path / "faux.laz").write_bytes(b"pas un nuage")
    with pytest.raises(ConfigError, match="illisible"):
        run_modifier(PointCloudReader, {"path": str(tmp_path / "faux.laz")})
    path = make_las(tmp_path / "a.laz", [1.0], [1.0], [1.0])
    params = PointCloudReader.Params.model_validate({"path": str(path)})
    before = PointCloudReader(params, Context()).fingerprint_extra()
    make_las(path, [1.0, 2.0], [1.0, 2.0], [1.0, 2.0])
    assert PointCloudReader(params, Context()).fingerprint_extra() != before


def test_generic_reader_points_to_the_point_cloud_reader(tmp_path):
    path = make_las(tmp_path / "a.laz", [1.0], [1.0], [1.0])
    with pytest.raises(ConfigError, match="PointCloudReader"):
        run_modifier(Reader, {"path": str(path)})


def test_open_points_reads_only_what_is_asked(tmp_path):
    path = make_las(tmp_path / "a.laz", [1.0, 2.0], [3.0, 4.0], [5.0, 6.0], intensity=[10, 20], classification=[2, 7])
    with core.open_points(str(path), ["z"]) as reader:
        points = next(reader.chunk_iterator(10))
        assert np.asarray(points.z).tolist() == [5.0, 6.0]
        assert core.keep_mask(points, [], "all").tolist() == [True, False]  # bruit (7) écarté par défaut
        assert core.keep_mask(points, [7], "all").tolist() == [False, True]
