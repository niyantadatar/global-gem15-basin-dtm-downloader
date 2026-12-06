# Global GEM-15 Basin DTM Downloader

Download Google GEM-15 Digital Terrain Model tiles for a basin polygon, mosaic the tiles, reproject the raster, and clip it to the supplied boundary. Tile footprints, IDs, and DTM asset URLs are read from the official STAC catalogue at runtime.

Developed by **Niyanta Datar** with assistance from **ChatGPT Codex (OpenAI)**.

## Features

- Accepts zipped or unpacked polygon Shapefiles, GeoPackages (`.gpkg`), KML (`.kml`), and compressed KML (`.kmz`) boundaries; validates geometry and CRS with GeoPandas.
- Reads linked STAC catalogs and item metadata to discover intersecting tiles and their actual `dtm` asset `href` values.
- Checks public tile availability before streaming downloads; retries transient requests and rejects incomplete or unreadable files.
- Uses Rasterio virtual warping and a disk-backed, memory-limited mosaic, then clips in raster blocks.
- Preserves floating point elevation values and NaN NoData; reports tiles, output metadata, catalogue failures, and uncovered basin geometry.
- Uses a user-selected output CRS. Default resolution approximates 15 m; an explicit pixel size can be supplied in output CRS units.

The project repository contains software and documentation only. Do not commit private basin boundaries, downloaded DEMs, reports, or other project data; `Input/` and `Output/` contents are ignored by Git.

## Dataset and attribution

This release uses **Google GEM-15 v1.1.0**, specifically its `dtm` asset, discovered from the [official v1.1 STAC collection](https://storage.googleapis.com/climate-and-sustainability/gem-15_v1.1.0/stac/gem-15/collection.json). GEM-15 provides approximately 15 m DSM and DTM Cloud Optimized GeoTIFFs in local UTM projections, with one STAC item per 1-degree cell. Google marks the earlier v1.0 dataset as deprecated and superseded by v1.1; this software release therefore uses the v1.1 catalogue.

### Software license

The downloader source code is licensed under the [MIT License](LICENSE). It permits use, modification, and redistribution subject to the included copyright and permission notice. This license applies to this project's code; it does not replace the separate terms for GEM-15 data or third-party dependencies.

### GEM-15 data license and required credit

Google's GEM-15 v1.1 dataset is licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Google requires this attribution: **“This dataset is produced by Google.”** When sharing a raster, map, figure, or other derived result, include that credit, link to the [dataset documentation](https://developers.google.com/earth-engine/datasets/catalog/projects_climate-and-sustainability_assets_gem-15_v1_1) and license, and describe changes. This downloader mosaics tiles, reprojects them, and clips the result to the supplied boundary. It writes the source credit and license into the GeoTIFF metadata and JSON report as well.

Suggested dataset citation (Google's linked preprint): Batchu, V. V., Neumann, M., Li, T., Allen, B., Zhang, J., & Van Arsdale, C. (2026). *GEM-15: Global surface and terrain elevation models (15 meters) from sub-meter optical stereo imagery*. EarthArXiv. [https://doi.org/10.31223/X55N75](https://doi.org/10.31223/X55N75).

## Installation

Requires Python 3.10 or newer. GeoPandas and Rasterio depend on native geospatial libraries; Conda users can install them from conda-forge for a consistent environment.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

On macOS/Linux, activate with `source .venv/bin/activate`.

## Folder structure

```text
Global-GEM15-Basin-DTM-Downloader/
├── gem15_basin_downloader.py
├── requirements.txt
├── README.md
├── LICENSE
├── .gitignore
├── Input/                 # Put local basin vector files here (ignored by Git)
├── Output/                # Raster products and reports (ignored by Git)
└── docs/screenshots/      # Optional project screenshots
```

## Usage

Input may be a ZIP containing the `.shp`, `.shx`, `.dbf`, and `.prj` files, an unpacked `.shp` with companion files, a GeoPackage (`.gpkg`), a KML (`.kml`), or a KMZ (`.kmz`). KML/KMZ coordinates use WGS 84. For a KMZ, the script uses `doc.kml` when present, otherwise the sole KML document; use `--kml-member` if the archive contains multiple KML documents. The CRS must be defined for Shapefile and GeoPackage inputs. All selected polygon features are combined into one basin geometry. Before contacting the STAC catalogue, the script checks the input structure, CRS, and polygon geometry. Invalid polygon features are repaired with Shapely `make_valid`; empty/collapsed features are dropped and recorded in the report. A GeoPackage with one polygon layer is selected automatically; for multiple polygon layers, use `--layer`. A missing or unreadable CRS cannot be inferred safely, so the script stops and asks for a correctly defined CRS.

If exactly one supported vector file (`.zip`, `.shp`, `.gpkg`, `.kml`, or `.kmz`) is in the project's `Input/` folder, you can run the script without basin arguments. It selects that file automatically and names the output from the input filename:

```powershell
python gem15_basin_downloader.py
```

With multiple supported files in `Input/`, specify one with `--basin` to avoid selecting the wrong watershed.

```powershell
python gem15_basin_downloader.py Input/basin_boundary.zip --crs EPSG:32633
```

GeoPackage example:

```powershell
python gem15_basin_downloader.py Input/basin_boundary.gpkg --crs EPSG:32633
```

KML/KMZ example:

```powershell
python gem15_basin_downloader.py Input/basin_boundary.kmz
```

If that GeoPackage contains more than one polygon layer, choose the intended layer explicitly:

```powershell
python gem15_basin_downloader.py Input/basin_boundary.gpkg --layer watershed_boundary --crs EPSG:32633
```

If a KMZ contains multiple KML documents and no unique `doc.kml`, choose the archive member:

```powershell
python gem15_basin_downloader.py Input/basins.kmz --kml-member boundaries/main.kml
```

The previous script's option style remains supported. If `--crs` is omitted, the input vector CRS is used, matching the previous script's output-CRS behavior:

```powershell
python gem15_basin_downloader.py --basin "Input/basin_boundary.zip" --outdir Output
```

This writes `Output/basin_boundary_GEM15_DTM.tif` and a matching JSON report.

Choose another output path, CRS, or pixel size as needed:

```powershell
python gem15_basin_downloader.py Input/watershed.zip `
  --output Output/watershed_dtm.tif `
  --report Output/watershed_report.json `
  --crs EPSG:4326 `
  --resolution 0.00015 `
  --retries 4 --timeout 90 --mem-limit 256
```

`--resolution` is measured in the output CRS units (degrees for EPSG:4326, metres for common projected CRSs). If omitted, the program approximates a 15 m pixel size at the basin centroid. Geographic CRS outputs have latitude-dependent scale; use a suitable projected CRS for consistent metric resolution over larger areas. `--mem-limit` controls Rasterio's chunked mosaic memory budget in MB. Downloads are retained in `Output/.gem15_downloads/` for diagnostics; a later run downloads them again. Download files are ignored by Git.

## Outputs

- GeoTIFF at the requested output path, clipped to the basin geometry, with float32 elevation and NaN NoData.
- JSON report beside the raster by default (`<output-stem>.report.json`). It records input CRS and validation results including repaired features, output CRS, basin bounds, output extent/resolution/dimensions/NoData, STAC IDs and URLs, per-tile download status, catalogue errors, and missing basin coverage geometry in WGS84.
- Downloaded tile COGs in a `.gem15_downloads` directory beside the output.

The report's missing-coverage area fraction is a planar approximation in geographic coordinates. Inspect its `missing_coverage_wgs84` geometry for spatial gaps.

## Limitations

- GEM-15 geographic coverage is limited to the coverage documented by Google (catalogue extent approximately 179°W–180°E and 61°S–84°N). Areas outside it will be reported as missing.
- Very large basins need substantial disk space and time because all intersecting source COGs are downloaded before mosaicking. The mosaic is disk-backed, but downloaded source files are retained.
- Basins spanning the antimeridian may have ambiguous conventional bounding boxes and are not specially split; split such a boundary before processing.
- Reprojection uses bilinear resampling, which interpolates elevations. The default resolution is an approximation of native 15 m in the chosen CRS.
- STAC or asset outages, missing catalogue entries, unavailable tiles, corrupt downloads, or unsupported source rasters can leave partial coverage. Check the report before using results.
- Google Earth Engine access is not used; the downloader reads public STAC metadata and public cloud asset URLs.

## Troubleshooting

- **Invalid ZIP / missing Shapefile parts:** Recreate the ZIP with the `.shp`, `.shx`, `.dbf`, and `.prj` components. Avoid including unrelated Shapefiles in the same archive.
- **Missing CRS:** Define the correct CRS in the source Shapefile or GeoPackage and re-export it; do not guess a CRS.
- **GeoPackage layer selection:** If a GeoPackage has multiple polygon layers, pass the intended layer name with `--layer`. The script reports available polygon layers when selection is needed.
- **KML/KMZ driver error:** Install GeoPandas with a GDAL/pyogrio build that includes the KML or LIBKML vector driver.
- **No intersecting tiles:** Confirm the basin is in the declared CRS and inside GEM-15 coverage. Review the report's catalogue errors and missing coverage.
- **HTTP errors or interrupted downloads:** Retry later, increase `--timeout` or `--retries`, and check connectivity to `storage.googleapis.com`.
- **Disk or memory pressure:** Ensure space for source COGs and the output. Reduce `--mem-limit` to lower mosaic working memory; this does not reduce needed disk space.
- **Unexpected output pixel size:** Supply `--resolution` in the units of `--crs`, or select a projected CRS suitable for the basin.

## License and credits

Project source code is under the [MIT License](LICENSE). GEM-15 data and derived raster products carry the separate CC BY 4.0 attribution requirements above. GeoPandas, Pyogrio, Rasterio, Shapely, PyProj, Requests, NumPy, and their respective contributors retain their own licenses.

