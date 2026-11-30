"""Nuages de points : PointCloudReader (en-têtes, emprises) et PointCloudToRaster (MNT, MNS…)."""

import csv

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import shapely
from etl_engine import duck
from etl_engine.data import GEOM, get_crs, with_crs
from etl_engine.executor import run_flow
from etl_engine.modifiers.pointcloud_reader import PointCloudReader
from etl_engine.modifiers.pointcloud_to_raster import PointCloudToRaster
from etl_engine.modifiers.reader import Reader
from etl_engine.pointcloud import core
from etl_engine.raster import core as core_raster
from etl_engine.sdk import ConfigError, Context
from etl_engine.testing import run_modifier
from pointcloud_support import cloud_table, grid_points, make_las
from raster_support import read

from conftest import make_flow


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


# ------------------------------------------------------------------ passage en raster
def _random_cloud(rng, n=4000, x0=600000.0, y0=6500000.0, size=20.0):
    x = np.round(x0 + rng.random(n) * size, 2)
    y = np.round(y0 + rng.random(n) * size, 2)
    z = np.round(150 + rng.random(n) * 30, 2)
    return x, y, z


def _reference(x, y, values, cell, reduce, frame=None):
    """Raster attendu, pixel par pixel (boucle de test : la clarté avant la vitesse), sur l'emprise de `frame` (x, y de
    tous les points du fichier, comme son en-tête) ou des points donnés."""
    fx, fy = frame if frame is not None else (x, y)
    col0, row1 = int(np.floor(fx.min() / cell)), int(np.floor(fy.max() / cell))
    width = int(np.floor(fx.max() / cell)) - col0 + 1
    height = row1 - int(np.floor(fy.min() / cell)) + 1
    cols = np.floor(x / cell).astype(int) - col0
    rows = row1 - np.floor(y / cell).astype(int)
    out = np.full((height, width), np.nan)
    for r in range(height):
        for c in range(width):
            here = values[(rows == r) & (cols == c)]
            if len(here):
                out[r, c] = reduce(here)
    return out


def _majority(values):
    uniques, counts = np.unique(values, return_counts=True)
    return uniques[np.argmax(counts)]


@pytest.mark.parametrize(
    ("method", "reduce"),
    [("max", np.max), ("min", np.min), ("mean", np.mean), ("median", np.median), ("majority", _majority)],
)
def test_each_method_matches_a_numpy_reference(tmp_path, method, reduce):
    rng = np.random.default_rng(1)
    x, y, z = _random_cloud(rng)
    z[::3] = 160.0  # des valeurs répétées : la majoritaire a un sens
    path = make_las(tmp_path / "a.laz", x, y, z)
    out = run_modifier(PointCloudToRaster, {"cell_size": 2.0, "method": method}, cloud_table(path), ctx=_ctx(tmp_path))
    out = out["output"]
    got = read(out)[0].filled(np.nan)
    expected = _reference(x, y, z, 2.0, reduce)
    assert got.shape == expected.shape
    assert np.allclose(got, expected, atol=1e-3, equal_nan=True)
    desc = core_raster.descriptors(out)[0]
    assert desc["band_names"] == ["z"] and desc["crs"] == "EPSG:2154"
    assert desc["transform"][2] % 2.0 == 0 and desc["transform"][5] % 2.0 == 0  # grille alignée sur le pas


@pytest.mark.parametrize("cell", [0.25, 1.7321, 3.0])  # 1,7321 n'est pas un multiple de l'échelle : calcul flottant
def test_integer_and_float_pixel_paths_agree_with_the_reference(tmp_path, cell):
    rng = np.random.default_rng(5)
    x, y, z = _random_cloud(rng, n=3000, size=12.0)
    path = make_las(tmp_path / "a.laz", x, y, z)
    out = run_modifier(PointCloudToRaster, {"cell_size": cell, "value": "count"}, cloud_table(path), ctx=_ctx(tmp_path))
    got = read(out["output"])[0].filled(np.nan)
    assert np.array_equal(got, np.nan_to_num(_reference(x, y, z, cell, len)))


def test_counts_density_intensity_classes_noise_withheld_and_returns(tmp_path):
    rng = np.random.default_rng(2)
    x, y, z = _random_cloud(rng, n=3000)
    cls = rng.choice([1, 2, 6, 7, 18], len(x))
    intensity = rng.integers(0, 4000, len(x))
    number = rng.integers(1, 4, len(x))
    count = np.maximum(number, rng.integers(1, 4, len(x)))
    withheld = (rng.random(len(x)) < 0.1).astype("uint8")
    path = make_las(
        tmp_path / "a.laz",
        x,
        y,
        z,
        classification=cls,
        intensity=intensity,
        return_number=number,
        number_of_returns=count,
        withheld=withheld,
    )
    table = cloud_table(path)

    def raster(**params):
        out = run_modifier(PointCloudToRaster, {"cell_size": 5.0, **params}, table, ctx=_ctx(tmp_path))
        return read(out["output"])[0]

    keep = ~np.isin(cls, [7, 18]) & (withheld == 0)
    counts = raster(value="count").filled(np.nan)
    expected = _reference(x[keep], y[keep], z[keep], 5.0, len, (x, y))
    assert np.array_equal(counts, np.nan_to_num(expected))  # un pixel sans point compte 0
    assert np.allclose(raster(value="density").filled(np.nan), counts / 25.0)
    mean_intensity = raster(value="intensity", method="mean").filled(np.nan)
    assert np.allclose(
        mean_intensity, _reference(x[keep], y[keep], intensity[keep], 5.0, np.mean, (x, y)), equal_nan=True
    )
    ground = keep & (cls == 2)
    assert np.allclose(
        raster(classes=[2], method="max").filled(np.nan),
        _reference(x[ground], y[ground], z[ground], 5.0, np.max, (x, y)),
        equal_nan=True,
    )
    noise = (cls == 7) & (withheld == 0)
    assert np.nansum(raster(classes=[7], value="count").filled(0)) == noise.sum()
    for returns, wanted in (("first", number == 1), ("last", number == count), ("single", count == 1)):
        got = np.nansum(raster(returns=returns, value="count").filled(0))
        assert got == (keep & wanted).sum(), returns
    majority = raster(value="classification", method="majority").filled(np.nan)
    assert np.allclose(majority, _reference(x[keep], y[keep], cls[keep], 5.0, _majority, (x, y)), equal_nan=True)


def test_adjacent_tiles_join_without_seam_like_a_single_file(tmp_path):
    rng = np.random.default_rng(3)
    x, y, z = _random_cloud(rng, n=6000, size=40.0)
    west = x < 600020.0
    make_las(tmp_path / "ouest.laz", x[west], y[west], z[west])
    make_las(tmp_path / "est.las", x[~west], y[~west], z[~west])  # LAS et LAZ mêlés
    make_las(tmp_path / "seul.laz", x, y, z)
    tiles = run_modifier(
        PointCloudToRaster,
        {"cell_size": 1.5},
        cloud_table(tmp_path / "ouest.laz", tmp_path / "est.las"),
        ctx=_ctx(tmp_path),
    )["output"]
    single = run_modifier(
        PointCloudToRaster, {"cell_size": 1.5}, cloud_table(tmp_path / "seul.laz"), ctx=_ctx(tmp_path)
    )["output"]
    assert tiles.num_rows == 1 and core_raster.descriptors(tiles)[0]["driver"] == "VRT"
    a, b = read(tiles)[0].filled(np.nan), read(single)[0].filled(np.nan)
    assert a.shape == b.shape and np.allclose(a, b, equal_nan=True)


@pytest.mark.parametrize("method", ["median", "max", "mean"])
def test_overlapping_files_are_combined_point_by_point(tmp_path, method):
    rng = np.random.default_rng(4)
    x, y, z = _random_cloud(rng, n=5000, size=30.0)
    strip = rng.random(len(x)) < 0.5  # deux bandes de vol qui couvrent la même zone, sans point en double
    make_las(tmp_path / "bande_1.laz", x[strip], y[strip], z[strip])
    make_las(tmp_path / "bande_2.laz", x[~strip], y[~strip], z[~strip])
    make_las(tmp_path / "seul.laz", x, y, z)
    params = {"cell_size": 2.0, "method": method}
    both = cloud_table(tmp_path / "bande_1.laz", tmp_path / "bande_2.laz")
    a = read(run_modifier(PointCloudToRaster, params, both, ctx=_ctx(tmp_path))["output"])[0].filled(np.nan)
    single = cloud_table(tmp_path / "seul.laz")
    b = read(run_modifier(PointCloudToRaster, params, single, ctx=_ctx(tmp_path))["output"])[0].filled(np.nan)
    assert np.allclose(a, b, equal_nan=True)


def test_fill_closes_holes_identically_across_tiles(tmp_path):
    x, y = grid_points(600000.0, 6500000.0, 40.0, 0.5)
    z = 100 + (x - 600000.0) * 0.1 + (y - 6500000.0) * 0.05  # un plan incliné
    hole = (np.abs(x - 600020.0) < 6) & (np.abs(y - 6500020.0) < 6)  # un bâtiment à cheval sur deux dalles
    x, y, z = x[~hole], y[~hole], np.round(z[~hole], 2)
    west = x < 600020.0
    make_las(tmp_path / "ouest.laz", x[west], y[west], z[west])
    make_las(tmp_path / "est.laz", x[~west], y[~west], z[~west])
    make_las(tmp_path / "seul.laz", x, y, z)
    params = {"cell_size": 1.0, "method": "mean", "fill_distance": 8.0}
    two = run_modifier(
        PointCloudToRaster, params, cloud_table(tmp_path / "ouest.laz", tmp_path / "est.laz"), ctx=_ctx(tmp_path)
    )["output"]
    one = run_modifier(PointCloudToRaster, params, cloud_table(tmp_path / "seul.laz"), ctx=_ctx(tmp_path))["output"]
    a, b = read(two)[0].filled(np.nan), read(one)[0].filled(np.nan)
    assert not np.isnan(a).any()  # le trou de 12 m est comblé (8 m depuis chaque bord suffisent)
    assert np.allclose(a, b)  # même résultat que sur un seul fichier : pas de couture entre les dalles
    assert abs(float(a[20, 20]) - (100 + 20.5 * 0.1 + 19.5 * 0.05)) < 0.5  # interpolé près du plan
    near = run_modifier(
        PointCloudToRaster, {**params, "fill_distance": 2.0}, cloud_table(tmp_path / "seul.laz"), ctx=_ctx(tmp_path)
    )["output"]
    assert np.isnan(read(near)[0].filled(np.nan)[20, 20])  # trop loin des bords


def test_one_raster_per_file_with_its_attributes(tmp_path):
    make_las(tmp_path / "a.laz", [600000.5, 600003.5], [6500000.5, 6500001.5], [10.0, 12.0])
    make_las(tmp_path / "b.laz", [600010.5], [6500000.5], [20.0])
    table = run_modifier(PointCloudReader, {"path": str(tmp_path / "*.laz")})["output"]
    out = run_modifier(PointCloudToRaster, {"mosaic": False, "band_name": "mns"}, table, ctx=_ctx(tmp_path))["output"]
    assert out.column("filename").to_pylist() == ["a.laz", "b.laz"]
    assert [d["band_names"] for d in core_raster.descriptors(out)] == [["mns"], ["mns"]]
    assert float(read(out, 1)[0].max()) == 20.0


def test_configuration_errors(tmp_path, monkeypatch):
    path = make_las(tmp_path / "a.laz", [600000.5, 600030.5], [6500000.5, 6500030.5], [1.0, 2.0])
    other = make_las(tmp_path / "b.laz", [1.5], [1.5], [1.0], crs="EPSG:4326")
    with pytest.raises(ConfigError, match="classe invalide"):
        run_modifier(PointCloudToRaster, {"classes": [300]}, cloud_table(path))
    with pytest.raises(ConfigError, match="même système"):
        run_modifier(PointCloudToRaster, {}, cloud_table(path, other), ctx=_ctx(tmp_path))
    with pytest.raises(ConfigError, match="pas un nuage de points"):
        PointCloudToRaster(PointCloudToRaster.Params(), Context()).output_schema({"input": core_raster.raster_schema()})
    monkeypatch.setattr(duck, "run_memory_mb", lambda: 1)
    with pytest.raises(ConfigError, match="trop gros"):
        run_modifier(PointCloudToRaster, {"cell_size": 0.01, "method": "median"}, cloud_table(path), ctx=_ctx(tmp_path))


def test_building_height_flow(registry, tmp_path):
    """Dalles → MNS (max) et MNT (sol, comblé) → MNH → hauteur médiane du bâtiment : le flux type."""
    x, y = grid_points(600000.0, 6500000.0, 60.0, 0.5)
    roof = (np.abs(x - 600030.0) < 10) & (np.abs(y - 6500030.0) < 10)
    z = np.where(roof, 162.0, 150.0)
    cls = np.where(roof, 6, 2)
    west = x < 600030.0
    make_las(tmp_path / "dalle_1.laz", x[west], y[west], z[west], classification=cls[west])
    make_las(tmp_path / "dalle_2.laz", x[~west], y[~west], z[~west], classification=cls[~west])
    box = shapely.box(600022, 6500022, 600038, 6500038)
    building = with_crs(pa.table({"id": ["b1"], GEOM: pa.array([shapely.to_wkb(box)], pa.binary())}), "EPSG:2154")
    pq.write_table(building, tmp_path / "batiments.parquet")
    flow = make_flow(
        [
            {"id": "r", "type": "PointCloudReader", "params": {"path": str(tmp_path / "dalle_*.laz")}},
            {"id": "mns", "type": "PointCloudToRaster", "params": {"cell_size": 1.0, "band_name": "mns"}},
            {
                "id": "mnt",
                "type": "PointCloudToRaster",
                "params": {"cell_size": 1.0, "method": "mean", "classes": [2], "fill_distance": 15, "band_name": "mnt"},
            },
            {
                "id": "c",
                "type": "RasterCalculator",
                "params": {"inputs": ["a", "b"], "calculations": [{"name": "h", "expression": "a_mns - b_mnt"}]},
            },
            {"id": "b", "type": "Reader", "params": {"path": str(tmp_path / "batiments.parquet")}},
            {"id": "q", "type": "ZonalStatistics", "params": {"bands": ["h"], "stats": ["median"]}},
            {"id": "w", "type": "Writer", "params": {"path": str(tmp_path / "hauteurs.csv")}},
        ],
        [
            ("r", "output", "mns", "input"),
            ("r", "output", "mnt", "input"),
            ("mns", "output", "c", "a"),
            ("mnt", "output", "c", "b"),
            ("b", "output", "q", "zones"),
            ("c", "output", "q", "raster"),
            ("q", "output", "w", "input"),
        ],
    )
    result = run_flow(flow, registry, tmp_path / "run")
    assert result.status == "done", result.error
    with open(tmp_path / "hauteurs.csv", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["id"] == "b1" and abs(float(rows[0]["h_median"]) - 12.0) < 0.01
