#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Download Sentinel-3A/B SLSTR Level-2 FRP from Copernicus Data Space.

Product type: SL_2_FRP___
Output: DATA_DIR/L2/S3A_FRP/YYYY/ and DATA_DIR/L2/S3B_FRP/YYYY/

CDSE OData returns the original SAFE product as a ZIP archive. This module
only downloads; daily merging, South America cropping and GeoTIFF conversion
are reserved for the subsequent processing module.

.env credentials:
    CDSE_USER=...
    CDSE_PASS=...

Example:
    python src/download/download_product_sentinel_3_frp.py S3AB_FRP 2024-08-15 2024-08-25
    python src/download/download_product_sentinel_3_frp.py S3A_FRP 2024-08-23 2024-08-23 --list-only
"""

import argparse
import datetime as dt
import os
import re
import sys
import time
from pathlib import Path



import requests
from dotenv import load_dotenv

# Raiz do projeto cipc_rad
PROJECT_ROOT = Path(__file__).resolve().parents[2]

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from src.config.settings import DATA_DIR

except ImportError as exc:
    raise ImportError(
        "Não foi possível importar DATA_DIR de src.config.settings. "
        "Execute o script a partir da raiz do projeto cipc_rad."
    ) from exc


TOKEN_URL = (
    "https://identity.dataspace.copernicus.eu/"
    "auth/realms/CDSE/protocol/openid-connect/token"
)
CATALOGUE_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
DOWNLOAD_URL = "https://download.dataspace.copernicus.eu/odata/v1/Products"
COLLECTION_NAME = "SENTINEL-3"
FRP_PRODUCT_TYPE = "SL_2_FRP___"
DEFAULT_BBOX = (-86.17, -59.01, -30.12, 15.00)  # W, S, E, N
CHUNK_SIZE = 1024 * 1024
TIMEOUT = (30, 180)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Download Sentinel-3A/B SLSTR Level-2 FRP (CDSE/OData)."
    )
    parser.add_argument(
        "product", choices=("S3A_FRP", "S3B_FRP", "S3AB_FRP")
    )
    parser.add_argument("start_date", help="YYYY-MM-DD")
    parser.add_argument("end_date", help="YYYY-MM-DD (inclusive)")
    parser.add_argument(
        "--bbox", nargs=4, type=float,
        metavar=("WEST", "SOUTH", "EAST", "NORTH"),
        default=DEFAULT_BBOX,
        help="Bounding box EPSG:4326; order W S E N.",
    )
    parser.add_argument("--list-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--retries", type=int, default=3)
    args = parser.parse_args()

    try:
        args.start = dt.datetime.strptime(args.start_date, "%Y-%m-%d")
        args.end = dt.datetime.strptime(args.end_date, "%Y-%m-%d")
    except ValueError:
        parser.error("Datas inválidas. Use YYYY-MM-DD.")
    if args.end < args.start:
        parser.error("A data final deve ser igual ou posterior à inicial.")
    w, s, e, n = args.bbox
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        parser.error("BBOX inválida; use WEST SOUTH EAST NORTH.")
    if not 1 <= args.page_size <= 1000:
        parser.error("--page-size deve estar entre 1 e 1000.")
    if args.retries < 1:
        parser.error("--retries deve ser maior que zero.")
    return args


def satellites_for(product):
    return {
        "S3A_FRP": ["Sentinel-3A"],
        "S3B_FRP": ["Sentinel-3B"],
        "S3AB_FRP": ["Sentinel-3A", "Sentinel-3B"],
    }[product]


def utc_text(value):
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def polygon_wkt(bbox):
    west, south, east, north = bbox
    return (
        f"POLYGON(({west} {south}, {east} {south}, "
        f"{east} {north}, {west} {north}, {west} {south}))"
    )


def create_session():
    load_dotenv()
    username = os.getenv("CDSE_USER")
    password = os.getenv("CDSE_PASS")
    if not username or not password:
        raise RuntimeError(
            "Defina CDSE_USER e CDSE_PASS no arquivo .env do cipc_rad."
        )

    print("\nAutenticando no Copernicus Data Space...")
    response = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "password",
            "username": username,
            "password": password,
            "client_id": "cdse-public",
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("CDSE não retornou access_token.")

    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}"})
    print("[OK] Autenticação CDSE concluída.")
    return session


def make_filter(start, end_exclusive, bbox, satellite):
    spatial = (
        "OData.CSC.Intersects(area=geography"
        f"'SRID=4326;{polygon_wkt(bbox)}')"
    )
    filters = [
        f"Collection/Name eq '{COLLECTION_NAME}'",
        (
            "Attributes/OData.CSC.StringAttribute/any("
            "att:att/Name eq 'productType' and "
            "att/OData.CSC.StringAttribute/Value eq "
            f"'{FRP_PRODUCT_TYPE}')"
        ),
        f"ContentDate/Start ge {utc_text(start)}",
        f"ContentDate/Start lt {utc_text(end_exclusive)}",
        spatial,
    ]
    if satellite == "Sentinel-3A":
        filters.append("startswith(Name,'S3A_SL_2_FRP')")
    else:
        filters.append("startswith(Name,'S3B_SL_2_FRP')")
    return " and ".join(filters)


def search_products(session, start, end_exclusive, bbox, satellite, page_size):
    params = {
        "$filter": make_filter(start, end_exclusive, bbox, satellite),
        "$orderby": "ContentDate/Start",
        "$top": page_size,
    }
    url = CATALOGUE_URL
    results = []

    print("\n" + "=" * 68)
    print(f"BUSCA FRP - {satellite}")
    print("=" * 68)
    print(f"Produto: {FRP_PRODUCT_TYPE}")
    print(f"Período: {start:%Y-%m-%d} até {(end_exclusive - dt.timedelta(days=1)):%Y-%m-%d}")
    print(f"BBOX: {bbox}")

    while url:
        response = session.get(
            url, params=params if url == CATALOGUE_URL else None,
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        results.extend(payload.get("value", []))
        url = payload.get("@odata.nextLink")
        params = None

    print(f"Produtos encontrados: {len(results)}")
    return results


def safe_name(value):
    return re.sub(r'[\\/:*?"<>|]', "_", value)


def acquisition_year(product, fallback_year):
    value = product.get("ContentDate", {}).get("Start", "")
    try:
        return dt.datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).strftime("%Y")
    except (ValueError, AttributeError):
        return fallback_year


def download_product(session, product, output_dir, retries, overwrite):
    product_id = product.get("Id")
    product_name = product.get("Name", "")
    if not product_id or not product_name:
        print("[ERRO] Produto sem Id ou Name; ignorado.")
        return "error"

    filename = safe_name(product_name)
    if not filename.lower().endswith(".zip"):
        filename += ".zip"
    final_path = output_dir / filename
    partial_path = output_dir / (filename + ".part")

    if final_path.exists() and final_path.stat().st_size > 0 and not overwrite:
        print(f"[EXISTE] {final_path.name}")
        return "existing"

    url = f"{DOWNLOAD_URL}({product_id})/$value"
    for attempt in range(1, retries + 1):
        try:
            print(f"\n[DOWN] {product_name}")
            with session.get(
                url, stream=True, allow_redirects=True, timeout=TIMEOUT
            ) as response:
                response.raise_for_status()
                with partial_path.open("wb") as output:
                    for chunk in response.iter_content(CHUNK_SIZE):
                        if chunk:
                            output.write(chunk)

            if not partial_path.exists() or partial_path.stat().st_size == 0:
                raise RuntimeError("Arquivo recebido está vazio.")
            with partial_path.open("rb") as stream:
                if stream.read(2) != b"PK":
                    raise RuntimeError(
                        "Resposta não parece ser um ZIP válido; "
                        "verifique o retorno da API."
                    )
            partial_path.replace(final_path)
            print(f"[OK] Salvo: {final_path}")
            return "downloaded"

        except Exception as exc:
            print(f"[ERRO] Tentativa {attempt}/{retries}: {exc}")
            partial_path.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(2 * attempt)
    return "error"


def main():
    args = parse_args()
    end_exclusive = args.end + dt.timedelta(days=1)
    output_base = args.output_dir or (Path(DATA_DIR) / "L2")

    totals = {"found": 0, "downloaded": 0, "existing": 0, "errors": 0}
    session = create_session()

    try:
        for satellite in satellites_for(args.product):
            products = search_products(
                session, args.start, end_exclusive, tuple(args.bbox),
                satellite, args.page_size,
            )
            totals["found"] += len(products)

            if args.list_only:
                for item in products:
                    print(
                        f"{item.get('ContentDate', {}).get('Start', '')} | "
                        f"{item.get('Name', '')}"
                    )
                continue

            sat_dir = "S3A_FRP" if satellite == "Sentinel-3A" else "S3B_FRP"
            for item in products:
                year = acquisition_year(item, args.start.strftime("%Y"))
                out_dir = output_base / sat_dir / year
                filename = safe_name(item.get("Name", "")) + ".zip"

                if args.dry_run:
                    print(f"[DRY-RUN] {out_dir / filename}")
                    continue

                out_dir.mkdir(parents=True, exist_ok=True)
                result = download_product(
                    session, item, out_dir, args.retries, args.overwrite
                )
                totals[result] += 1

    finally:
        session.close()

    print("\n" + "=" * 68)
    print("RESUMO DO DOWNLOAD SENTINEL-3 FRP")
    print("=" * 68)
    print(f"Encontrados: {totals['found']}")
    print(f"Baixados:    {totals['downloaded']}")
    print(f"Existentes:  {totals['existing']}")
    print(f"Erros:       {totals['errors']}")
    print(f"Destino:     {output_base}")

    return 2 if totals["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
