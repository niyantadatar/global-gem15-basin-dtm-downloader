#!/usr/bin/env python3
"""Download and process Google GEM-15 DTM tiles for a basin vector boundary."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import math
import os
import sys
import tempfile
import time
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin

import numpy as np
import pyproj
import requests
# A host installation (for example PostGIS) can set PROJ_LIB to an older PROJ
# database that is incompatible with Rasterio's GDAL. Keep GDAL/PROJ and PyProj
# pointed at the same bundled database for this process.
os.environ["PROJ_DATA"] = pyproj.datadir.get_data_dir()
os.environ["PROJ_LIB"] = pyproj.datadir.get_data_dir()

import geopandas as gpd
import rasterio
from pyproj import CRS
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.merge import merge
from rasterio.transform import from_bounds
from rasterio.warp import calculate_default_transform
from rasterio.vrt import WarpedVRT
from shapely import make_valid
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, box, mapping, shape
from shapely.ops import unary_union

STAC_COLLECTION_URL = (
    "https://storage.googleapis.com/climate-and-sustainability/"
    "gem-15_v1.1.0/stac/gem-15/collection.json"
)
APP_VERSION = "1.1.0"
DATASET_DOCUMENTATION_URL = (
    "https://developers.google.com/earth-engine/datasets/catalog/"
    "projects_climate-and-sustainability_assets_gem-15_v1_1"
)
DATASET_LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
DATASET_ATTRIBUTION = "This dataset is produced by Google"
LOGGER = logging.getLogger("gem15")
PROJECT_DIR = Path(__file__).resolve().parent


class ProcessingError(RuntimeError):
    """An actionable input, catalogue, or raster processing error."""


@dataclass
class TileRecord:
    tile_id: str
    item_url: str | None = None
    asset_url: str | None = None
    status: str = "discovered"
    detail: str = ""
    footprint: dict[str, Any] | None = None
    local_path: str | None = None


def get_json(session: requests.Session, url: str, retries: int, timeout: int) -> dict[str, Any]:
    """Fetch a STAC JSON document with bounded retries."""
    error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            response = session.get(url, timeout=timeout)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ProcessingError(f"Expected a JSON object at {url}")
            return data
        except (requests.RequestException, ValueError) as exc:
            error = exc
            if attempt < retries:
                time.sleep(min(2**attempt, 8))
    raise ProcessingError(f"Unable to retrieve STAC metadata at {url}: {error}")


def validate_input(input_path: Path, layer: str | None = None,
                   kml_member: str | None = None) -> tuple[gpd.GeoDataFrame, Any]:
    """Validate a basin boundary file with GeoPandas and repair polygon geometry."""
    input_suffix = input_path.suffix.lower()
    if not input_path.is_file() or input_suffix not in {".zip", ".shp", ".gpkg", ".kml", ".kmz"}:
        raise ProcessingError(f"Input must be an existing .zip, .shp, .gpkg, .kml, or .kmz vector file: {input_path}")
    source_count = 0
    repaired_indices: list[str] = []
    dropped_count = 0
    try:
        if input_suffix == ".zip":
            if layer:
                raise ProcessingError("--layer applies only to GeoPackage inputs.")
            if kml_member:
                raise ProcessingError("--kml-member applies only to KMZ inputs.")
            with zipfile.ZipFile(input_path) as archive:
                names = [n for n in archive.namelist() if not n.endswith("/")]
                if archive.testzip() is not None:
                    raise ProcessingError("The input ZIP is damaged.")
                shp_names = [n for n in names if Path(n).suffix.lower() == ".shp"]
                if len(shp_names) != 1:
                    raise ProcessingError(f"ZIP must contain exactly one .shp file; found {len(shp_names)}.")
                shp_path = Path(shp_names[0])
                for suffix in (".shx", ".dbf", ".prj"):
                    expected = str(shp_path.with_suffix(suffix)).replace("\\", "/").lower()
                    if expected not in {n.replace("\\", "/").lower() for n in names}:
                        raise ProcessingError(f"ZIP is missing {suffix} for {shp_path.name}.")
            frame = gpd.read_file(f"zip://{input_path.resolve()}")
        elif input_suffix == ".shp":
            if layer or kml_member:
                raise ProcessingError("--layer is for GeoPackages and --kml-member is for KMZ files.")
            for component_suffix in (".shx", ".dbf", ".prj"):
                if not input_path.with_suffix(component_suffix).is_file():
                    raise ProcessingError(f"Shapefile is missing required component: {input_path.with_suffix(component_suffix).name}")
            frame = gpd.read_file(input_path)
        elif input_suffix == ".gpkg":
            if kml_member:
                raise ProcessingError("--kml-member applies only to KMZ inputs.")
            layers = gpd.list_layers(input_path)
            layer_names = layers["name"].astype(str).tolist()
            if not layer_names:
                raise ProcessingError("The GeoPackage contains no vector layers.")
            if layer:
                if layer not in layer_names:
                    raise ProcessingError(f"GeoPackage layer '{layer}' was not found. Available layers: {', '.join(layer_names)}")
                selected_layer = layer
            else:
                polygon_layers = [
                    str(row["name"]) for _, row in layers.iterrows()
                    if "polygon" in str(row.get("geometry_type", "")).lower()
                ]
                if len(polygon_layers) == 1:
                    selected_layer = polygon_layers[0]
                elif not polygon_layers:
                    raise ProcessingError("The GeoPackage has no polygon or multipolygon layers.")
                else:
                    raise ProcessingError(
                        "The GeoPackage has multiple polygon layers. Select one with --layer. "
                        f"Available polygon layers: {', '.join(polygon_layers)}"
                    )
            frame = gpd.read_file(input_path, layer=selected_layer)
        elif input_suffix == ".kml":
            if layer or kml_member:
                raise ProcessingError("--layer is for GeoPackages and --kml-member is for KMZ files.")
            frame = gpd.read_file(input_path)
        else:
            if layer:
                raise ProcessingError("--layer applies only to GeoPackage inputs.")
            try:
                with zipfile.ZipFile(input_path) as archive:
                    kml_members = [n for n in archive.namelist()
                                   if not n.endswith("/") and Path(n).suffix.lower() == ".kml"]
                    if kml_member:
                        if kml_member not in kml_members:
                            raise ProcessingError(
                                f"KMZ member '{kml_member}' was not found. "
                                f"Available KML members: {', '.join(kml_members) or 'none'}"
                            )
                        selected_member = kml_member
                    else:
                        doc_members = [n for n in kml_members if Path(n).name.lower() == "doc.kml"]
                        if len(doc_members) == 1:
                            selected_member = doc_members[0]
                        elif len(kml_members) == 1:
                            selected_member = kml_members[0]
                        else:
                            raise ProcessingError(
                                "KMZ must have one KML document or a single doc.kml. "
                                "Use --kml-member to select one."
                            )
                    kml_bytes = archive.read(selected_member)
            except zipfile.BadZipFile as exc:
                raise ProcessingError(f"KMZ is not a valid ZIP archive: {exc}") from exc
            with tempfile.TemporaryDirectory(prefix="gem15_kmz_") as temp_dir:
                kml_path = Path(temp_dir) / "selected.kml"
                kml_path.write_bytes(kml_bytes)
                frame = gpd.read_file(kml_path)
    except Exception as exc:
        if isinstance(exc, ProcessingError):
            raise
        raise ProcessingError(f"Cannot read vector input {input_path}: {exc}") from exc
    if frame.empty:
        raise ProcessingError("The input vector layer contains no features.")
    if frame.crs is None:
        if input_suffix in {".kml", ".kmz"}:
            # KML coordinates are defined in the WGS84 longitude/latitude CRS.
            frame = frame.set_crs("EPSG:4326")
        else:
            raise ProcessingError("The input vector has no CRS. Define its correct CRS; it cannot be inferred safely.")
    try:
        CRS.from_user_input(frame.crs)
    except Exception as exc:
        raise ProcessingError(f"The input vector CRS is invalid or unsupported: {exc}") from exc
    source_count = len(frame)
    source_geometries = [g for g in frame.geometry if g is not None and not g.is_empty]
    if not source_geometries:
        raise ProcessingError("The input vector contains no non-empty geometries.")
    if not all(g.geom_type in {"Polygon", "MultiPolygon"} for g in source_geometries):
        raise ProcessingError("All basin features must have Polygon or MultiPolygon geometry.")

    def polygon_parts(geometry: Any) -> list[Any]:
        if isinstance(geometry, Polygon):
            return [geometry]
        if isinstance(geometry, MultiPolygon):
            return list(geometry.geoms)
        if isinstance(geometry, GeometryCollection):
            return [part for child in geometry.geoms for part in polygon_parts(child)]
        return []

    try:
        valid_indices = []
        repaired_features = []
        for index, geometry in frame.geometry.items():
            if geometry is None or geometry.is_empty:
                dropped_count += 1
                continue
            if not geometry.is_valid:
                geometry = make_valid(geometry)
                repaired_indices.append(str(index))
            parts = polygon_parts(geometry)
            if not parts:
                dropped_count += 1
                continue
            repaired = unary_union(parts)
            if not repaired.is_valid:
                repaired = make_valid(repaired)
            if repaired.is_empty:
                dropped_count += 1
                continue
            valid_indices.append(index)
            repaired_features.append(repaired)
        if not repaired_features:
            raise ProcessingError("No valid polygon area remains after geometry repair.")
        frame = frame.loc[valid_indices].copy()
        frame.geometry = repaired_features
        frame.attrs["input_validation"] = {
            "source_feature_count": source_count,
            "valid_polygon_feature_count": len(repaired_features),
            "repaired_feature_indices": repaired_indices,
            "repaired_feature_count": len(repaired_indices),
            "dropped_empty_or_nonpolygon_count": dropped_count,
            "repair_method": "shapely.make_valid" if repaired_indices else None,
        }
        geom = unary_union(repaired_features)
        if not geom.is_valid:
            geom = make_valid(geom)
        if geom.is_empty or geom.geom_type not in {"Polygon", "MultiPolygon"}:
            raise ProcessingError("Basin geometry is invalid or has no polygonal area.")
        geom_wgs84 = gpd.GeoSeries([geom], crs=frame.crs).to_crs("EPSG:4326").iloc[0]
    except Exception as exc:
        raise ProcessingError(f"Cannot transform basin geometry to geographic coordinates: {exc}") from exc
    if not geom_wgs84.is_valid or geom_wgs84.is_empty:
        raise ProcessingError("Basin geometry is invalid after transformation to EPSG:4326.")
    return frame, geom_wgs84


def _group_code(value: int) -> str:
    return f"p{value}" if value >= 0 else f"m{abs(value)}"


def candidate_group_ids(bounds: tuple[float, float, float, float]) -> set[str]:
    """Return 10-degree STAC group keys covering a WGS84 bounding box."""
    minx, miny, maxx, maxy = bounds
    # Expand very slightly so tiles touching a group seam are discovered too;
    # the item geometry intersection below removes non-intersecting neighbors.
    eps = 1e-9
    lon_groups = range(math.floor((minx - eps) / 10), math.floor((maxx + eps) / 10) + 1)
    lat_groups = range(math.floor((miny - eps) / 10), math.floor((maxy + eps) / 10) + 1)
    return {f"{_group_code(lat * 10)}_{_group_code(lon * 10)}"
            for lat in lat_groups for lon in lon_groups}


def discover_tiles(session: requests.Session, basin_wgs84: Any, retries: int = 3,
                   timeout: int = 30) -> tuple[list[TileRecord], list[str]]:
    """Follow official collection/catalog links, then select intersecting items."""
    collection = get_json(session, STAC_COLLECTION_URL, retries, timeout)
    linked_groups = {
        str(link.get("title")): urljoin(STAC_COLLECTION_URL, link["href"])
        for link in collection.get("links", [])
        if link.get("rel") == "child" and link.get("href") and link.get("title")
    }
    if not linked_groups:
        raise ProcessingError("The GEM-15 collection has no linked child catalogs.")
    candidates = candidate_group_ids(basin_wgs84.bounds)
    records: list[TileRecord] = []
    catalog_errors: list[str] = []
    for group_id in sorted(candidates & linked_groups.keys()):
        catalog_url = linked_groups[group_id]
        try:
            catalog = get_json(session, catalog_url, retries, timeout)
        except ProcessingError as exc:
            catalog_errors.append(f"{group_id}: {exc}")
            continue
        item_links = [link for link in catalog.get("links", [])
                      if link.get("rel") == "item" and link.get("href")]

        def fetch_item(link: dict[str, Any]) -> tuple[dict[str, Any], str, dict[str, Any] | None, Exception | None]:
            item_url = urljoin(catalog_url, link["href"])
            try:
                return link, item_url, get_json(session, item_url, retries, timeout), None
            except Exception as exc:
                return link, item_url, None, exc

        with ThreadPoolExecutor(max_workers=min(16, max(1, len(item_links)))) as executor:
            futures = [executor.submit(fetch_item, link) for link in item_links]
            fetched = [future.result() for future in as_completed(futures)]
        for link, item_url, item, error in fetched:
            try:
                if error:
                    raise error
                assert item is not None
                footprint = shape(item.get("geometry")) if item.get("geometry") else box(*item["bbox"])
                if not footprint.intersects(basin_wgs84):
                    continue
                tile_id = str(item.get("id") or link.get("title") or item_url.rsplit("/", 1)[-1])
                asset = item.get("assets", {}).get("dtm")
                href = asset.get("href") if isinstance(asset, dict) else None
                records.append(TileRecord(tile_id=tile_id, item_url=item_url,
                                          asset_url=urljoin(item_url, href) if href else None,
                                          status="discovered" if href else "missing_asset",
                                          detail="" if href else "STAC item has no DTM asset",
                                          footprint=mapping(footprint)))
            except (ProcessingError, KeyError, TypeError, ValueError) as exc:
                records.append(TileRecord(tile_id=str(link.get("title") or item_url),
                                          item_url=item_url, status="metadata_error", detail=str(exc)))
    # Groups absent from the official linked catalog cannot be assumed to have
    # data; report as possible missing coverage rather than inventing tile IDs.
    missing_groups = sorted(candidates - linked_groups.keys())
    catalog_errors.extend(f"{group}: no linked catalog in collection" for group in missing_groups)
    return records, catalog_errors


def check_asset(session: requests.Session, url: str, retries: int, timeout: int) -> tuple[bool, str]:
    """Verify public tile availability before transferring its contents."""
    last_error = ""
    for attempt in range(retries + 1):
        try:
            response = session.head(url, allow_redirects=True, timeout=timeout)
            if response.status_code in (405, 501):
                response.close()
                response = session.get(url, headers={"Range": "bytes=0-0"}, stream=True,
                                       allow_redirects=True, timeout=timeout)
            ok = response.status_code in (200, 206)
            detail = f"HTTP {response.status_code}"
            response.close()
            if ok:
                return True, detail
            last_error = detail
        except requests.RequestException as exc:
            last_error = str(exc)
        if attempt < retries:
            time.sleep(min(2**attempt, 8))
    return False, last_error


def download_asset(session: requests.Session, url: str, destination: Path,
                   retries: int, timeout: int) -> tuple[bool, str]:
    """Stream to a temporary file, validate it, and atomically finalize."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".part")
    last_error = ""
    for attempt in range(retries + 1):
        try:
            with session.get(url, stream=True, timeout=timeout) as response:
                response.raise_for_status()
                expected = response.headers.get("Content-Length")
                written = 0
                with partial.open("wb") as stream:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            stream.write(chunk)
                            written += len(chunk)
                if written == 0 or (expected and written != int(expected)):
                    raise IOError(f"Incomplete download ({written} of {expected or 'unknown'} bytes)")
            with rasterio.open(partial) as ds:
                if ds.count < 1 or ds.width < 1 or ds.height < 1:
                    raise IOError("Downloaded file is not a readable raster")
            os.replace(partial, destination)
            return True, f"Downloaded {written} bytes"
        except (requests.RequestException, OSError, rasterio.errors.RasterioError, ValueError) as exc:
            last_error = str(exc)
            partial.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(min(2**attempt, 8))
    return False, last_error


def _output_resolution(crs: CRS, basin_output: Any, requested: float | None) -> tuple[float, float]:
    if requested is not None:
        if requested <= 0:
            raise ProcessingError("Resolution must be greater than zero.")
        return requested, requested
    if crs.is_projected:
        factor = crs.axis_info[0].unit_conversion_factor if crs.axis_info else 1.0
        return 15.0 / factor, 15.0 / factor
    # Approximate 15 m in angular coordinates at the basin centroid.
    latitude = basin_output.centroid.y if crs.to_epsg() == 4326 else 0.0
    degree_y = 15.0 / 111_320.0
    degree_x = degree_y / max(abs(math.cos(math.radians(latitude))), 1e-5)
    if crs.to_epsg() == 4326:
        return degree_x, degree_y
    # Other geographic CRS use angular units; transform a tiny 15 m offset.
    try:
        from pyproj import Transformer
        to_geo = Transformer.from_crs(crs, 4326, always_xy=True)
        lon, lat = to_geo.transform(basin_output.centroid.x, basin_output.centroid.y)
        dx, dy = degree_x, degree_y
        from_geo = Transformer.from_crs(4326, crs, always_xy=True)
        x0, y0 = from_geo.transform(lon, lat)
        xx, _ = from_geo.transform(lon + dx, lat)
        _, yy = from_geo.transform(lon, lat + dy)
        return abs(xx - x0), abs(yy - y0)
    except Exception as exc:
        raise ProcessingError(f"Cannot estimate 15 m resolution in {crs}: {exc}") from exc


def mosaic_and_clip(tiles: list[Path], basin_geometry: Any, basin_crs: Any,
                    output_path: Path, output_crs: str, resolution: float | None,
                    mem_limit_mb: int) -> dict[str, Any]:
    """Warp tiles on read, mosaic to disk in chunks, then mask in raster blocks."""
    target_crs = CRS.from_user_input(output_crs)
    basin_in = gpd.GeoSeries([basin_geometry], crs=basin_crs).to_crs(target_crs).iloc[0]
    xres, yres = _output_resolution(target_crs, basin_in, resolution)
    minx, miny, maxx, maxy = basin_in.bounds
    left = math.floor(minx / xres) * xres
    right = math.ceil(maxx / xres) * xres
    bottom = math.floor(miny / yres) * yres
    top = math.ceil(maxy / yres) * yres
    width = max(1, int(round((right - left) / xres)))
    height = max(1, int(round((top - bottom) / yres)))
    transform = from_bounds(left, bottom, right, top, width, height)
    vrt_sources = []
    datasets = []
    temp_mosaic: Path | None = None
    try:
        for path in tiles:
            source = rasterio.open(path)
            datasets.append(source)
            src_transform, src_width, src_height = calculate_default_transform(
                source.crs, target_crs, source.width, source.height, *source.bounds,
                resolution=(xres, yres),
            )
            vrt = WarpedVRT(source, crs=target_crs, transform=src_transform,
                            width=src_width, height=src_height, resampling=Resampling.bilinear,
                            src_nodata=source.nodata, nodata=np.nan, dtype="float32")
            vrt_sources.append(vrt)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_mosaic = output_path.with_name(output_path.stem + ".mosaic.tmp.tif")
        merge(
            vrt_sources, bounds=(left, bottom, right, top), res=(xres, yres),
            nodata=np.nan, dtype="float32", indexes=[1],
            method="first", dst_path=temp_mosaic, mem_limit=max(1, mem_limit_mb),
            dst_kwds={"driver": "GTiff", "compress": "deflate", "predictor": 3,
                      "tiled": True, "blockxsize": 256, "blockysize": 256,
                      "BIGTIFF": "IF_SAFER", "nodata": "nan"},
        )
        # With dst_path supplied, Rasterio writes the mosaic in bounded chunks.
        with rasterio.open(temp_mosaic, "r+") as dst:
            geom = basin_in.__geo_interface__
            for _, window in dst.block_windows(1):
                data = dst.read(1, window=window)
                window_transform = rasterio.windows.transform(window, dst.transform)
                outside = geometry_mask([geom], out_shape=data.shape, transform=window_transform,
                                        invert=False, all_touched=False)
                data[outside] = np.nan
                dst.write(data, 1, window=window)
            dst.update_tags(
                1, dataset="Google GEM-15 v1.1.0", product="Digital Terrain Model",
                attribution=DATASET_ATTRIBUTION, dataset_license="CC BY 4.0",
                processing_software=f"GEM-15 Basin DTM Downloader {APP_VERSION}",
                dataset_license_url=DATASET_LICENSE_URL,
                dataset_documentation=DATASET_DOCUMENTATION_URL,
                vertical_units="m", vertical_datum="EGM2008 geoid (EPSG:3855)",
                resampling="bilinear",
                processing_modifications=("Mosaicked from GEM-15 tiles, reprojected with bilinear resampling, "
                                          "and clipped to the supplied basin boundary."),
                source_catalog=STAC_COLLECTION_URL,
            )
            dst.set_band_description(1, "GEM-15 DTM elevation")
            dst.set_band_unit(1, "m")
            bounds = dst.bounds
            nodata = dst.nodata
            final_transform = dst.transform
            final_width, final_height = dst.width, dst.height
        os.replace(temp_mosaic, output_path)
        return {"crs": target_crs.to_string(), "resolution": [abs(final_transform.a), abs(final_transform.e)],
                "extent": [bounds.left, bounds.bottom, bounds.right, bounds.top],
                "width": final_width, "height": final_height,
                "nodata": "NaN" if nodata is not None and math.isnan(nodata) else nodata,
                "dtype": "float32", "resampling": "bilinear"}
    except Exception:
        if temp_mosaic is not None:
            temp_mosaic.unlink(missing_ok=True)
        raise
    finally:
        for source in vrt_sources:
            source.close()
        for source in datasets:
            source.close()


def generate_report(report_path: Path, input_path: Path, input_crs: str,
                    target_crs: str, basin_wgs84: Any, tile_records: list[TileRecord],
                    catalog_errors: list[str], raster_info: dict[str, Any] | None,
                    output_path: Path | None, processing_error: str | None,
                    input_validation: dict[str, Any] | None = None) -> dict[str, Any]:
    available_footprints = [shape(t.footprint) for t in tile_records
                            if t.footprint and t.status == "downloaded"]
    coverage = unary_union(available_footprints) if available_footprints else None
    missing = basin_wgs84.difference(coverage) if coverage else basin_wgs84
    report = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "software_version": APP_VERSION,
        "dataset": "Google GEM-15 v1.1.0 DTM",
        "dataset_attribution": DATASET_ATTRIBUTION,
        "dataset_license": "CC BY 4.0",
        "dataset_license_url": DATASET_LICENSE_URL,
        "dataset_documentation": DATASET_DOCUMENTATION_URL,
        "catalogue": STAC_COLLECTION_URL,
        "input": str(input_path),
        "input_crs": input_crs,
        "input_validation": input_validation or {},
        "basin_extent_wgs84": list(basin_wgs84.bounds),
        "output": str(output_path) if raster_info and output_path and output_path.exists() else None,
        "output_raster": raster_info,
        "tiles": [asdict(t) for t in tile_records],
        "catalog_errors": catalog_errors,
        "missing_coverage_wgs84": mapping(missing) if not missing.is_empty else None,
        "missing_coverage_area_fraction": (float(missing.area / basin_wgs84.area)
                                            if not missing.is_empty and basin_wgs84.area else 0.0),
        "processing_error": processing_error,
        "notes": ["Coverage fraction uses planar area in EPSG:4326 and is approximate.",
                  "GEM-15 v1.1.0 has approximately 15 m native pixels; reprojection uses bilinear resampling.",
                  "Output modifies the source by mosaicking, reprojection, and clipping to the input basin.",
                  "Source vertical datum is EGM2008 geoid (EPSG:3855)."],
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    return report


def run(args: argparse.Namespace) -> int:
    input_path = Path(args.input).expanduser().resolve()
    output_path = Path(args.output).expanduser().resolve()
    report_path = Path(args.report).expanduser().resolve() if args.report else output_path.with_suffix(".report.json")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame = None
    basin_wgs84 = None
    records: list[TileRecord] = []
    catalog_errors: list[str] = []
    info = None
    processing_error = None
    try:
        frame, basin_wgs84 = validate_input(
            input_path, getattr(args, "layer", None), getattr(args, "kml_member", None)
        )
        output_crs = args.crs or frame.crs.to_string()
        validation = frame.attrs.get("input_validation", {})
        LOGGER.info("Input checks passed: %d polygon feature(s), CRS %s.",
                    len(frame), frame.crs.to_string())
        if validation.get("repaired_feature_count"):
            LOGGER.warning("Repaired %d invalid polygon feature(s) with make_valid: %s",
                           validation["repaired_feature_count"],
                           ", ".join(validation["repaired_feature_indices"]))
        if validation.get("dropped_empty_or_nonpolygon_count"):
            LOGGER.warning("Dropped %d empty or collapsed feature(s) during validation.",
                           validation["dropped_empty_or_nonpolygon_count"])
        with requests.Session() as session:
            session.headers.update({"User-Agent": "GEM15-Basin-DTM-Downloader/1.1.0"})
            records, catalog_errors = discover_tiles(session, basin_wgs84, args.retries, args.timeout)
            for record in records:
                if not record.asset_url:
                    continue
                available, detail = check_asset(session, record.asset_url, args.retries, args.timeout)
                if not available:
                    record.status, record.detail = "unavailable", detail
                    continue
                record.status, record.detail = "available", detail
                local = output_path.parent / ".gem15_downloads" / f"{record.tile_id.replace('/', '_')}.tif"
                ok, detail = download_asset(session, record.asset_url, local, args.retries, args.timeout)
                record.status = "downloaded" if ok else "download_failed"
                record.detail = detail
                if ok:
                    record.local_path = str(local)
            downloaded = [Path(r.local_path) for r in records if r.status == "downloaded" and r.local_path]
            if not downloaded:
                raise ProcessingError("No intersecting GEM-15 DTM tiles were downloaded successfully.")
            info = mosaic_and_clip(downloaded, frame.geometry.unary_union, frame.crs,
                                   output_path, output_crs, args.resolution, args.mem_limit)
            if catalog_errors:
                LOGGER.warning("Some catalogue groups could not be inspected; coverage may be incomplete.")
    except Exception as exc:
        processing_error = str(exc)
        LOGGER.error("Processing failed: %s", processing_error)
    if basin_wgs84 is not None and frame is not None:
        generate_report(report_path, input_path, frame.crs.to_string(),
                        args.crs or frame.crs.to_string(),
                        basin_wgs84, records, catalog_errors, info, output_path,
                        processing_error, frame.attrs.get("input_validation", {}))
        LOGGER.info("Report: %s", report_path)
    if processing_error:
        return 1
    LOGGER.info("Output raster: %s", output_path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    parser.add_argument("input_pos", nargs="?", help="Input basin .zip, .shp, .gpkg, .kml, or .kmz; defaults to the only supported file in Input/")
    parser.add_argument("--basin", dest="input_option", help="Compatibility alias for the input vector file")
    parser.add_argument("--layer", help="Polygon layer name for a GeoPackage containing multiple polygon layers")
    parser.add_argument("--kml-member", help="KML document member to use when a KMZ contains multiple KML files")
    parser.add_argument("--output", help="Output GeoTIFF path")
    parser.add_argument("--outdir", help="Compatibility option: output directory; names raster after input")
    parser.add_argument("--report", help="JSON report path (default: alongside output raster)")
    parser.add_argument("--crs", help="Output CRS, e.g. EPSG:32633 or EPSG:4326; defaults to input CRS")
    parser.add_argument("--resolution", type=float, help="Pixel size in output CRS units; default approximates 15 m")
    parser.add_argument("--retries", type=int, default=3, help="Retries per catalogue/network/download operation (default: 3)")
    parser.add_argument("--timeout", type=int, default=60, help="HTTP timeout in seconds (default: 60)")
    parser.add_argument("--mem-limit", type=int, default=128, help="Mosaic working memory limit in MB (default: 128)")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.input_pos and args.input_option:
        parser.error("Provide the basin path either positionally or with --basin, not both")
    input_value = args.input_option or args.input_pos
    if not input_value:
        input_dir = PROJECT_DIR / "Input"
        candidates = (sorted(p for p in input_dir.iterdir()
                             if p.is_file() and p.suffix.lower() in {".zip", ".shp", ".gpkg", ".kml", ".kmz"})
                      if input_dir.is_dir() else [])
        if len(candidates) == 1:
            input_value = str(candidates[0])
        elif not candidates:
            parser.error(f"No basin path provided and no supported vector files found in {input_dir}")
        else:
            names = ", ".join(p.name for p in candidates)
            parser.error(f"Found multiple supported vector files in {input_dir}: {names}. Specify one with --basin.")
    args.input = input_value
    if args.output and args.outdir:
        parser.error("Use either --output or --outdir, not both")
    if not args.output:
        if args.outdir:
            basin_stem = Path(args.input).stem.replace(" ", "_")
            args.output = str(Path(args.outdir) / f"{basin_stem}_GEM15_DTM.tif")
        else:
            basin_stem = Path(args.input).stem.replace(" ", "_")
            args.output = str(PROJECT_DIR / "Output" / f"{basin_stem}_GEM15_DTM.tif")
    if args.retries < 0 or args.timeout <= 0 or args.mem_limit <= 0:
        parser.error("--retries must be nonnegative; --timeout and --mem-limit must be positive")
    if args.crs:
        try:
            CRS.from_user_input(args.crs)
        except Exception as exc:
            parser.error(f"Invalid --crs: {exc}")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
