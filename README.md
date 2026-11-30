<p align="center"><img src="site/logo.svg" width="96" alt=""></p>

<h1 align="center">Carriole</h1>

<p align="center">ETL for geographic data: a desktop application for Windows and Linux, or a server shared in the
browser.<br>Flows are built on a canvas from modifiers; the output of every node can be checked on a table and a
map.</p>

<p align="center">
  <a href="https://github.com/TLecae/Carriole/releases/latest"><img alt="Download" src="https://img.shields.io/github/v/release/TLecae/Carriole?label=download"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-blue"></a>
  <a href="https://github.com/TLecae/Carriole/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/TLecae/Carriole/actions/workflows/ci.yml/badge.svg"></a>
</p>

<p align="center">
  <a href="https://tlecae.github.io/Carriole/">Website</a> ·
  <a href="https://github.com/TLecae/Carriole/releases/latest">Download (Windows, Linux)</a> ·
  <a href="docs/en/user_guide.md">User guide</a> ·
  <a href="README.fr.md">Français</a>
</p>

![A flow in the editor: communes read from a GeoParquet file, reprojected, population density computed; below, the output on the table and the map](site/img/editeur-en.webp)

[Video](https://tlecae.github.io/Carriole/#video): this flow built from an empty canvas, run, then its result inspected.

## Features

- **Formats**, read and written: PostgreSQL/PostGIS, GeoPackage, Shapefile, MapInfo (TAB, MIF), DXF (AutoCAD), GeoJSON,
  (Geo)Parquet (local or over https), FlatGeobuf, CSV with WKT or X/Y columns, Excel; Oracle and SQLite / SpatiaLite
  databases; LiDAR point clouds (LAS, LAZ, COPC) are read. [Formats](docs/formats.md)
- **About a hundred modifiers**: attributes, filters, joins, statistics; vector geometry (buffer, clip, dissolve,
  polygon overlay, spatial joins, reprojection with the IGN grids, validation…); rasters (GeoTIFF / COG, JPEG 2000,
  NetCDF, STAC search; calculator, terrain analysis, contours, zonal statistics…); LiDAR point clouds to DTM, DSM,
  intensity or density rasters. [Catalogue](docs/en/catalogue.md)
- **Inspector**: the output of any node on a table (column filters, sorting, SQL `WHERE`) and a map (colors by
  attribute, OpenStreetMap, satellite imagery or your own tile server), with the selection shared between the two.
  Queries run in DuckDB and the map is drawn from vector tiles, so large datasets stay usable.
- **Editing**: forms generated from the modifiers' parameters, with help on each field and a link to the catalogue.
  SQL and expression editors offer completion, error checking, and the list of attributes with their most frequent
  values.
- **Runs** in the background, with nodes in parallel and memory limited to the budget set in *Settings*. Each node's
  result is kept: the next run only recomputes what changed. Runs can be scheduled.
- **Flows are JSON files**, stored wherever the team wants; reusable components are shared through a folder.
- **Modifiers are Python files**: a plugin is one class in one file (see below).
- **AI assistant**, optional (Claude, OpenAI, OpenRouter, Ollama): it reads the flow and proposes changes, applied in
  one click; what it may read is configurable. [ADR 0027](docs/decisions/0027-assistant-ia.md)
- **Desktop or server**: on a computer, Carriole runs with the user's own permissions on local drives and network
  shares, with no server to install. On a shared machine, the server (Docker image) serves several users in their
  browser: local accounts managed by administrators; flows and connections private until shared with a user or a
  group; files limited to the folders the administrator allows; Python code
  of flows isolated (bubblewrap); fair queue and quotas per user; activity log; metadata in SQLite or PostgreSQL.
  [Server guide](docs/serveur.md) (French)
- Interface in English and French.

![Inspector in full page: communes colored by population density, table sorted by density, the selected commune highlighted on both](site/img/inspecteur-en.webp)

![Read query of a GeoParquet reader: attributes to read, filter, number of features kept](site/img/requete-en.webp)

## Install

Download from the [latest release](https://github.com/TLecae/Carriole/releases/latest):

| System | File | |
| --- | --- | --- |
| Windows 10/11 (x64) | `Carriole-Setup-<version>.exe` | Installer for all users of the computer. It is not code-signed: on the SmartScreen warning, click *More info* → *Run anyway*. |
| Linux (x64) | `Carriole-<version>-x86_64.AppImage` | `chmod +x` the file and run it: no installation, no admin rights. |

Everything is bundled (Python, GDAL, DuckDB Spatial, PROJ grids): no Internet access is needed to work.
More in the [installation guide](docs/installation.md) (French).

### Server

On a shared server, several users work with Carriole in their browser. Each release publishes a Docker image,
`ghcr.io/tlecae/carriole`. On a Linux server with Docker and its Compose plugin, nothing else is needed (no clone,
no build):

```bash
mkdir carriole && cd carriole
curl -fsSLO https://raw.githubusercontent.com/TLecae/Carriole/main/docker/compose.yaml
curl -fsSL -o carriole.env https://raw.githubusercontent.com/TLecae/Carriole/main/docker/carriole.env.example
nano carriole.env                      # ETL_ADMIN_PASSWORD: password of the first administrator, "admin"
mkdir donnees && sudo chown 10001:10001 donnees   # folder the users read and write; as root, without sudo
docker compose pull && docker compose up -d
```

Carriole then answers on `http://127.0.0.1:8080`: sign in as `admin`, then create the users' accounts in
*Tools → Accounts*. Put an HTTPS proxy (nginx, Caddy…) in front of port 8080 to open it to the network.
To update without losing flows or accounts (backup, then `docker compose pull && docker compose up -d`), follow
*Mettre à jour* in the [server guide](docs/serveur.md#mettre-à-jour). A `.env` file next to `compose.yaml` holds the Compose
variables: `CARRIOLE_VERSION=0.2.1` pins a version, `CARRIOLE_DONNEES=/mnt/share` mounts another folder,
`CARRIOLE_BIND=0.0.0.0` opens the port to the network without a proxy (for a trial: passwords then travel in clear).

Allowed folders, administrators, quotas, PostgreSQL and the other `ETL_*` settings are described in the
[server guide](docs/serveur.md) (French). From a clone of the repository: `docker compose up -d --build` in the
`docker` folder; without Docker: `etl serve --server`.

## Write a modifier

A modifier is one Python class in one file. Its parameters become a form in the editor; it receives batches of
features (Arrow tables, geometry as WKB) and returns one batch per output port.

```python
class SurfaceCalculator(Modifier):
    name = "SurfaceCalculator"
    label = "Surface area"
    category = "Geometry"
    inputs = ("input",)
    outputs = ("output",)

    class Params(Params):
        attribute: str = "surface"
        unit: Literal["m2", "ha"] = "m2"  # a drop-down list in the form

    def process(self, batch: pa.Table) -> dict[str, pa.Table]:
        area = shapely.area(geometries(batch))
        if self.params.unit == "ha":
            area = area / 10_000
        return {"output": batch.append_column(self.params.attribute, pa.array(area))}
```

Drop the file in your plugins folder: it appears in the palette, no rebuild needed. Full example with rejected
features and output schema: [examples/modifiers/surface_calculator.py](examples/modifiers/surface_calculator.py).
Guide: [writing a modifier](docs/ecrire_un_modificateur.md) (French).

## Develop

Requirements: [Git](https://git-scm.com/), [uv](https://docs.astral.sh/uv/) and Node.js 22+. The commands below
work the same in PowerShell and in a Linux shell.

First time: download the code and build it.

```bash
git clone https://github.com/TLecae/Carriole.git
cd Carriole
uv sync              # Python environment (.venv folder)
cd frontend
npm ci               # interface dependencies
npx vite build       # builds the interface (frontend/dist), served by the local backend
cd ..
```

Start, from the `Carriole` folder:

```bash
uv run etl open      # starts the local backend and opens the interface in the browser
```

Or the desktop window (Electron):

```bash
cd desktop
npm ci               # first time and after each update
npm start
```

Update to the latest code, from the `Carriole` folder (close Carriole first):

```bash
git pull
uv sync
cd frontend
npm ci
npx vite build       # the interface must be rebuilt after each update
cd ..
```

Then `npm ci` in `desktop/` if you use the desktop window.

| Folder | Role |
| --- | --- |
| `engine/` | engine, modifier SDK, `etl` command line |
| `api/` | FastAPI API and local backend (`etl serve`) |
| `worker/` | run execution (separate processes) |
| `frontend/` | editor and inspector (React, React Flow, MapLibre) |
| `desktop/` | desktop application (Electron): Windows installer (NSIS), Linux AppImage |
| `store/` | local metadata: runs, connections, schedules (SQLite) |
| `assistant/` | AI assistant |
| `docs/` | guides, architecture decision records (ADR), catalogue |

Tests: `uv run pytest engine api store worker assistant -m "not slow"`; on Windows, `scripts\ci.ps1` runs the whole
chain including Playwright. Website screenshots and video: `scripts\site_media.ps1` (replays
`e2e/media`). See [CONTRIBUTING.md](CONTRIBUTING.md). Most developer documentation and code comments are
in French; issues and pull requests are welcome in English or French.

## Built with

Main open source libraries used:

- **Data engine**: [DuckDB](https://duckdb.org) and its Spatial extension, [Apache Arrow](https://arrow.apache.org),
  [GDAL](https://gdal.org) (through [pyogrio](https://pyogrio.readthedocs.io) and
  [Rasterio](https://rasterio.readthedocs.io)), [Shapely](https://shapely.readthedocs.io) / GEOS,
  [PROJ](https://proj.org) / pyproj, [NumPy](https://numpy.org), [laspy](https://laspy.readthedocs.io) /
  [lazrs](https://github.com/laz-rs/laz-rs-python)
- **Databases**: [psycopg](https://www.psycopg.org), [python-oracledb](https://python-oracledb.readthedocs.io),
  SQLite, [SQLAlchemy](https://www.sqlalchemy.org)
- **Backend**: [FastAPI](https://fastapi.tiangolo.com), [Uvicorn](https://www.uvicorn.org),
  [Pydantic](https://docs.pydantic.dev), [Typer](https://typer.tiangolo.com)
- **Interface**: [React](https://react.dev), [React Flow](https://reactflow.dev),
  [MapLibre GL JS](https://maplibre.org), [CodeMirror](https://codemirror.net),
  [TanStack Virtual](https://tanstack.com/virtual), [i18next](https://www.i18next.com), [Zustand](https://zustand.docs.pmnd.rs),
  [Vite](https://vite.dev)
- **Desktop and packaging**: [Electron](https://www.electronjs.org), [electron-builder](https://www.electron.build),
  [uv](https://docs.astral.sh/uv/) and python-build-standalone
- **Maps and data**: [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, IGN transformation grids

Full list with licenses: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Privacy

Carriole will not transfer any information to other networked systems unless specifically requested by the user or
the person installing or operating it. What it sends, and when:

- the inspector map loads its background from the basemap chosen on the map (OpenStreetMap by default, Esri, IGN, or
  a custom address), which receives the area shown; *None (offline)* turns it off;
- modifiers that call a web service (web request, STAC search, geocoding…) send what the flow gives them to the
  address set in their parameters, when the flow runs;
- the AI assistant, once a provider is set up in its settings, sends that provider the flow and what its privacy
  settings allow ([ADR 0027](docs/decisions/0027-assistant-ia.md));
- databases and network shares are read and written as the flows say.

Carriole collects no usage statistics and does not check for updates.

## License

[MIT](LICENSE) © Thomas Lecae. Bundled third-party components: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
