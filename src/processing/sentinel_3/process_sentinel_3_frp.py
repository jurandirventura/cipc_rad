#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Processamento diário do Sentinel-3 SLSTR Level-2 FRP.

Lê produtos .SEN3 em ZIP ou diretórios já extraídos, extrai as detecções
dos arquivos FRP_in.nc / FRP_an.nc / FRP_bn.nc, agrupa por dia UTC e
gera rasters separados para:
  - FRP_MWIR: detecções térmicas no grid de 1 km (FRP_in.nc)
  - FRP_SWIR: detecções SWIR no grid de 500 m (FRP_an.nc / FRP_bn.nc)

Os valores dos GeoTIFFs são a soma de FRP (MW) por célula. Os CSVs
preservam os registros individuais e seus atributos.

Dependências: numpy, h5py, rasterio.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import logging
import re
import sys
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import h5py
import numpy as np
import rasterio
from rasterio.transform import from_origin

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from src.config.settings import DATA_DIR
except Exception as exc:
    raise ImportError(
        "Não foi possível importar DATA_DIR de src.config.settings. "
        "Execute o script a partir da raiz do projeto cipc_rad."
    ) from exc

LOG = logging.getLogger("process_sentinel_3_frp")
UTC_EPOCH = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
NODATA = -9999.0

CSV_FIELDS = [
    "date_utc", "datetime_utc", "satellite", "product_name", "frp_file",
    "detection_grid", "latitude", "longitude",
    "FRP_MWIR_MW", "FRP_SWIR_MW",
    "FRP_uncertainty_MWIR_MW", "FRP_uncertainty_SWIR_MW",
    "classification", "used_channel", "day_night", "S5_confirm",
    "TCWV_kg_m2", "IFOV_area_m2", "glint_angle_deg",
    "i", "j",
]


def parse_args() -> argparse.Namespace:
    default_input = Path(DATA_DIR) / "L2"
    default_output = Path(DATA_DIR) / "geotiff" / "S3_FRP"

    parser = argparse.ArgumentParser(
        description="Agrupa focos Sentinel-3A/B FRP por dia e gera GeoTIFFs."
    )
    parser.add_argument(
        "--input-dir", type=Path, default=default_input,
        help=f"Raiz dos downloads (padrão: {default_input}). "
             "Procura recursivamente ZIPs e diretórios .SEN3.",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=default_output,
        help=f"Diretório de saída (padrão: {default_output}).",
    )
    parser.add_argument(
        "--start", type=lambda x: dt.date.fromisoformat(x),
        help="Data inicial UTC (YYYY-MM-DD), inclusive.",
    )
    parser.add_argument(
        "--end", type=lambda x: dt.date.fromisoformat(x),
        help="Data final UTC (YYYY-MM-DD), inclusive.",
    )
    parser.add_argument(
        "--bbox", nargs=4, type=float,
        metavar=("WEST", "SOUTH", "EAST", "NORTH"),
        default=(-86.17, -59.01, -30.12, 15.00),
        help="Recorte em EPSG:4326. Padrão: -86.17 -59.01 -30.12 15.00.",
    )
    parser.add_argument(
        "--mwir-resolution", type=float, default=0.01,
        help="Resolução angular do raster MWIR em graus (padrão: 0.01).",
    )
    parser.add_argument(
        "--swir-resolution", type=float, default=0.005,
        help="Resolução angular do raster SWIR em graus (padrão: 0.005).",
    )
    parser.add_argument("--overwrite", action="store_true",
                        help="Sobrescreve saídas existentes.")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def decode_attr(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def scalar_at(dataset: h5py.File, name: str, idx: int) -> Any:
    if name not in dataset:
        return ""
    values = dataset[name]
    if values.ndim == 0 or idx >= values.shape[0]:
        return ""
    value = values[idx]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return ""
    return value


def to_float(value: Any) -> float | None:
    try:
        number = float(value)
        return number if np.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def to_datetime(value: Any) -> dt.datetime | None:
    try:
        micros = int(value)
        if micros < 0 or micros > 10**16:
            return None
        return UTC_EPOCH + dt.timedelta(microseconds=micros)
    except (TypeError, ValueError, OverflowError):
        return None


def read_detection_file(
    nc_path: Path, product_name: str, satellite: str
) -> list[dict[str, Any]]:
    """Lê uma lista de focos de um dos NetCDF FRP do produto."""
    records: list[dict[str, Any]] = []

    with h5py.File(nc_path, "r") as ds:
        required = ("latitude", "longitude", "time")
        if not all(name in ds for name in required):
            LOG.warning("NetCDF sem latitude/longitude/time: %s", nc_path)
            return records

        count = len(ds["latitude"])
        if count == 0:
            LOG.info("%s: nenhum foco.", nc_path.name)
            return records

        # O arquivo _in representa a detecção MWIR no grid de 1 km.
        # Os arquivos _an/_bn representam a detecção SWIR no grid de 500 m.
        suffix = nc_path.stem.lower()
        if suffix.endswith("_in"):
            grid = "MWIR_1km"
        elif suffix.endswith("_an") or suffix.endswith("_bn"):
            grid = "SWIR_500m"
        else:
            LOG.warning("Tipo de arquivo FRP não reconhecido: %s", nc_path.name)
            return records

        for idx in range(count):
            lat = to_float(scalar_at(ds, "latitude", idx))
            lon = to_float(scalar_at(ds, "longitude", idx))
            if lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
                continue

            when = to_datetime(scalar_at(ds, "time", idx))
            if when is None:
                continue

            mwir = to_float(scalar_at(ds, "FRP_MWIR", idx))
            swir = to_float(scalar_at(ds, "FRP_SWIR", idx))
            unc_mwir = to_float(scalar_at(ds, "FRP_uncertainty_MWIR", idx))
            unc_swir = to_float(scalar_at(ds, "FRP_uncertainty_SWIR", idx))

            # -1 e valores não positivos são códigos/valores inválidos para FRP.
            # Não os convertemos em zero no CSV; ficam vazios no raster.
            if mwir is not None and mwir <= 0:
                mwir = None
            if swir is not None and swir <= 0:
                swir = None

            record = {
                "date_utc": when.date().isoformat(),
                "datetime_utc": when.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "satellite": satellite,
                "product_name": product_name,
                "frp_file": nc_path.name,
                "detection_grid": grid,
                "latitude": lat,
                "longitude": lon,
                "FRP_MWIR_MW": mwir if mwir is not None else "",
                "FRP_SWIR_MW": swir if swir is not None else "",
                "FRP_uncertainty_MWIR_MW": unc_mwir if unc_mwir is not None and unc_mwir >= 0 else "",
                "FRP_uncertainty_SWIR_MW": unc_swir if unc_swir is not None and unc_swir >= 0 else "",
                "classification": scalar_at(ds, "classification", idx),
                "used_channel": scalar_at(ds, "used_channel", idx),
                "day_night": scalar_at(ds, "Day_night", idx),
                "S5_confirm": scalar_at(ds, "S5_confirm", idx),
                "TCWV_kg_m2": scalar_at(ds, "TCWV", idx),
                "IFOV_area_m2": scalar_at(ds, "IFOV_area", idx),
                "glint_angle_deg": scalar_at(ds, "Glint_angle", idx),
                "i": scalar_at(ds, "i", idx),
                "j": scalar_at(ds, "j", idx),
            }
            records.append(record)

    return records


def discover_products(input_dir: Path) -> list[Path]:
    products: set[Path] = set()
    if not input_dir.exists():
        raise FileNotFoundError(f"Diretório de entrada não existe: {input_dir}")

    for path in input_dir.rglob("*.zip"):
        if "FRP" in path.name.upper() and path.is_file():
            products.add(path)

    for path in input_dir.rglob("*.SEN3"):
        if path.is_dir():
            products.add(path)

    return sorted(products)


def product_satellite(product: Path) -> str:
    match = re.search(r"\b(S3A|S3B)_", product.name.upper())
    if match:
        return match.group(1)
    return "S3?"


def product_start_date(product_name: str) -> dt.date | None:
    match = re.search(r"_(\d{8})T\d{6}_", product_name)
    if not match:
        return None
    try:
        return dt.datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def extract_product(product: Path, temp_parent: Path) -> tuple[Path, str]:
    if product.is_dir() and product.suffix.upper() == ".SEN3":
        return product, product.name

    product_dir = temp_parent / (product.stem + ".SEN3")
    product_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(product) as archive:
        # Evita extração de caminhos absolutos ou ../ vindos do ZIP.
        for member in archive.infolist():
            target = (product_dir / member.filename).resolve()
            if product_dir.resolve() not in target.parents and target != product_dir.resolve():
                raise ValueError(f"Caminho inseguro dentro do ZIP: {member.filename}")
        archive.extractall(product_dir)

    nested = list(product_dir.rglob("xfdumanifest.xml"))
    if nested:
        return nested[0].parent, product.stem
    return product_dir, product.stem


def inside_bbox(record: dict[str, Any], bbox: tuple[float, float, float, float]) -> bool:
    west, south, east, north = bbox
    return west <= float(record["longitude"]) <= east and south <= float(record["latitude"]) <= north


def write_daily_csv(records: list[dict[str, Any]], out_path: Path, overwrite: bool) -> None:
    if out_path.exists() and not overwrite:
        LOG.info("CSV já existe; mantendo: %s", out_path)
        return
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sorted(records, key=lambda r: (r["datetime_utc"], r["satellite"], r["frp_file"])))


def write_frp_geotiff(
    records: list[dict[str, Any]],
    out_path: Path,
    value_field: str,
    resolution: float,
    bbox: tuple[float, float, float, float],
    overwrite: bool,
) -> int:
    if out_path.exists() and not overwrite:
        LOG.info("GeoTIFF já existe; mantendo: %s", out_path)
        return 0

    west, south, east, north = bbox
    width = int(np.ceil((east - west) / resolution))
    height = int(np.ceil((north - south) / resolution))
    if width <= 0 or height <= 0:
        raise ValueError("BBox/resolução inválidos.")

    raster = np.zeros((height, width), dtype=np.float32)
    valid_count = 0

    for record in records:
        value = to_float(record.get(value_field))
        if value is None or value <= 0:
            continue
        lon = float(record["longitude"])
        lat = float(record["latitude"])
        col = int(np.floor((lon - west) / resolution))
        row = int(np.floor((north - lat) / resolution))
        if 0 <= row < height and 0 <= col < width:
            raster[row, col] += np.float32(value)
            valid_count += 1

    # Pixels sem foco ficam como NoData para transparência no visualizador.
    raster[raster == 0] = NODATA
    out_path.parent.mkdir(parents=True, exist_ok=True)
    profile = {
        "driver": "GTiff",
        "height": height,
        "width": width,
        "count": 1,
        "dtype": "float32",
        "crs": "EPSG:4326",
        "transform": from_origin(west, north, resolution, resolution),
        "nodata": NODATA,
        "compress": "deflate",
        "predictor": 3,
        "tiled": True,
        "BIGTIFF": "IF_SAFER",
    }
    with rasterio.open(out_path, "w", **profile) as dst:
        dst.write(raster, 1)
        dst.set_band_description(1, f"{value_field} - soma de FRP por célula (MW)")
        dst.update_tags(
            product="Sentinel-3 SLSTR Level-2 FRP",
            units="MW",
            aggregation="sum",
            resolution_degrees=str(resolution),
            bbox=",".join(map(str, bbox)),
        )
    return valid_count


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    bbox = tuple(args.bbox)
    west, south, east, north = bbox
    if not (west < east and south < north):
        raise ValueError("BBox inválido: use WEST SOUTH EAST NORTH.")
    if args.mwir_resolution <= 0 or args.swir_resolution <= 0:
        raise ValueError("As resoluções devem ser maiores que zero.")
    if args.start and args.end and args.start > args.end:
        raise ValueError("--start não pode ser posterior a --end.")

    products = discover_products(args.input_dir)
    if not products:
        LOG.warning("Nenhum ZIP ou diretório .SEN3 encontrado em %s", args.input_dir)
        return 0

    daily: dict[dt.date, list[dict[str, Any]]] = defaultdict(list)
    processed_products = 0

    with tempfile.TemporaryDirectory(prefix="s3_frp_") as temp_name:
        temp_parent = Path(temp_name)

        for product in products:
            sat = product_satellite(product)
            try:
                product_dir, product_name = extract_product(product, temp_parent)
                frp_files = [
                    product_dir / "FRP_in.nc",
                    product_dir / "FRP_an.nc",
                    product_dir / "FRP_bn.nc",
                ]
                found = False
                for nc_path in frp_files:
                    if not nc_path.is_file():
                        continue
                    found = True
                    rows = read_detection_file(nc_path, product_name, sat)
                    for row in rows:
                        day = dt.date.fromisoformat(row["date_utc"])
                        if args.start and day < args.start:
                            continue
                        if args.end and day > args.end:
                            continue
                        if inside_bbox(row, bbox):
                            daily[day].append(row)

                if found:
                    processed_products += 1
                else:
                    LOG.warning(
                        "Não encontrei FRP_in.nc / FRP_an.nc / FRP_bn.nc em %s. "
                        "Este processador está preparado para o formato FRP legado.",
                        product_name,
                    )
            except Exception:
                LOG.exception("Falha ao processar produto: %s", product)

    if not daily:
        LOG.warning("Nenhuma detecção dentro do período e do recorte solicitados.")
        return 0

    total_detections = 0
    for day, records in sorted(daily.items()):
        day_dir = args.output_dir / str(day.year) / day.strftime("%Y%m%d")
        day_dir.mkdir(parents=True, exist_ok=True)

        csv_path = day_dir / f"S3_FRP_{day:%Y%m%d}.csv"
        write_daily_csv(records, csv_path, args.overwrite)

        mwir_records = [r for r in records if r["detection_grid"] == "MWIR_1km"]
        swir_records = [r for r in records if r["detection_grid"] == "SWIR_500m"]

        mwir_count = write_frp_geotiff(
            mwir_records, day_dir / f"S3_FRP_MWIR_{day:%Y%m%d}.tif",
            "FRP_MWIR_MW", args.mwir_resolution, bbox, args.overwrite,
        )
        swir_count = write_frp_geotiff(
            swir_records, day_dir / f"S3_FRP_SWIR_{day:%Y%m%d}.tif",
            "FRP_SWIR_MW", args.swir_resolution, bbox, args.overwrite,
        )

        total_detections += len(records)
        sat_counts = {}
        for row in records:
            sat_counts[row["satellite"]] = sat_counts.get(row["satellite"], 0) + 1
        LOG.info(
            "%s | focos=%d | S3A/S3B=%s | MWIR rasterizados=%d | SWIR rasterizados=%d",
            day, len(records), sat_counts, mwir_count, swir_count,
        )

    LOG.info(
        "Concluído: %d produto(s) lido(s), %d dia(s), %d detecção(ões). Saída: %s",
        processed_products, len(daily), total_detections, args.output_dir,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
