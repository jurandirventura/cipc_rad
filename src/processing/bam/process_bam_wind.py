#!/usr/bin/env python3
"""
Processa vento do modelo BAM/CPTEC-INPE a partir de arquivo GRIB.

Gera GeoTIFFs de:
    - componente zonal U (m/s)
    - componente meridional V (m/s)
    - velocidade do vento (m/s)
    - direção meteorológica do vento (graus)

Níveis:
    - superfície: uves / vves
    - 1000 hPa:    uvel / vvel
    - 850 hPa:     uvel / vvel
    - 500 hPa:     uvel / vvel
    - 200 hPa:     uvel / vvel

IMPORTANTE:
    A rotina NÃO utiliza geoiterator do ecCodes.
    Também NÃO solicita arrays de latitudes e longitudes.

    A grade é reconstruída utilizando:
        Ni
        Nj
        latitudeOfFirstGridPointInDegrees
        longitudeOfFirstGridPointInDegrees
        latitudeOfLastGridPointInDegrees
        longitudeOfLastGridPointInDegrees
        iDirectionIncrementInDegrees
        jDirectionIncrementInDegrees
        iScansNegatively
        jScansPositively
        jPointsAreConsecutive
        alternativeRowScanning

Dependências:
    pip install numpy rasterio affine eccodes

Exemplo:
    python process_bam_wind.py arquivo.grb

    python process_bam_wind.py arquivo.grb \
        --output-dir /home/jurandir/cipc_data/BAM/WIND

    python process_bam_wind.py arquivo.grb --overwrite --verbose
"""

from __future__ import annotations

import argparse
import logging
import sys

from datetime import datetime
from pathlib import Path

import numpy as np
import rasterio
from rasterio.windows import Window, from_bounds, transform as window_transform

from affine import Affine

from eccodes import (
    codes_get,
    codes_get_values,
    codes_grib_new_from_file,
    codes_release,
)


LOGGER = logging.getLogger("process_bam_wind")


# ============================================================
# CONFIGURAÇÃO
# ============================================================

PRESSURE_LEVELS = (1000, 850, 500, 200)


WIND_FIELDS = {
    ("surface", 0): ("uves", "vves", "SURFACE"),

    **{
        ("isobaricInhPa", level): (
            "uvel",
            "vvel",
            f"{level}hPa",
        )
        for level in PRESSURE_LEVELS
    },
}


NODATA = -9999.0


# ============================================================
# LEITURA DE CHAVES GRIB
# ============================================================

def _get_optional(gid, key, default=None):
    """
    Obtém uma chave GRIB.

    Retorna default quando a chave não existe.
    """

    try:
        return codes_get(gid, key)

    except Exception:
        return default


def _get_int(gid, key, default=0):
    """
    Obtém uma chave GRIB como inteiro.
    """

    value = _get_optional(gid, key, default)

    try:
        return int(value)

    except (TypeError, ValueError):
        return int(default)


def _get_float(gid, key, default=None):
    """
    Obtém uma chave GRIB como float.
    """

    value = _get_optional(gid, key, default)

    try:
        return float(value)

    except (TypeError, ValueError):
        return default


# ============================================================
# DATA E HORA
# ============================================================

def _message_datetime(gid):
    """
    Retorna a data/hora de validade do campo GRIB.
    """

    date = _get_optional(gid, "validityDate")
    time = _get_optional(gid, "validityTime")

    if date is not None and time is not None:

        try:
            return datetime.strptime(
                f"{int(date):08d}{int(time):04d}",
                "%Y%m%d%H%M",
            )

        except ValueError:
            pass

    date = _get_optional(gid, "dataDate")
    time = _get_optional(gid, "dataTime")

    if date is not None and time is not None:

        try:
            return datetime.strptime(
                f"{int(date):08d}{int(time):04d}",
                "%Y%m%d%H%M",
            )

        except ValueError:
            pass

    return None


def _message_key(gid):
    """
    Identifica um campo GRIB pelo nível e horário.

    Permite associar corretamente os componentes U e V.
    """

    return (
        _get_optional(gid, "typeOfLevel"),

        _get_int(gid, "level"),

        _get_int(gid, "dataDate"),

        _get_int(gid, "dataTime"),

        _get_int(gid, "validityDate"),

        _get_int(gid, "validityTime"),

        _get_int(gid, "step"),

        str(_get_optional(gid, "stepType", "")),
    )


# ============================================================
# RECONSTRUÇÃO DA GRADE
# ============================================================

def _longitude_increment(first_lon, last_lon, ni):
    """
    Determina o incremento longitudinal.

    Considera também a possibilidade de cruzamento do meridiano
    de 180 graus.
    """

    if ni < 2:
        raise ValueError("Ni precisa ser maior ou igual a 2.")

    difference = last_lon - first_lon

    if difference > 180:
        difference -= 360

    elif difference < -180:
        difference += 360

    return abs(difference) / (ni - 1)


def _build_grid(gid):
    """
    Reconstrói a grade regular do GRIB sem utilizar geoiterator.

    Retorna:
        ni
        nj
        latitudes
        longitudes
        flags de varredura
    """

    ni = _get_int(gid, "Ni")
    nj = _get_int(gid, "Nj")

    if ni <= 1 or nj <= 1:
        raise ValueError(
            f"Dimensões de grade inválidas: Ni={ni}, Nj={nj}"
        )

    first_lat = _get_float(
        gid,
        "latitudeOfFirstGridPointInDegrees",
    )

    first_lon = _get_float(
        gid,
        "longitudeOfFirstGridPointInDegrees",
    )

    last_lat = _get_float(
        gid,
        "latitudeOfLastGridPointInDegrees",
    )

    last_lon = _get_float(
        gid,
        "longitudeOfLastGridPointInDegrees",
    )

    if None in (first_lat, first_lon, last_lat, last_lon):
        raise ValueError(
            "Não foi possível obter as coordenadas dos extremos da grade."
        )

    # Incrementos informados pelo GRIB.

    di = _get_float(
        gid,
        "iDirectionIncrementInDegrees",
    )

    dj = _get_float(
        gid,
        "jDirectionIncrementInDegrees",
    )

    # Caso o GRIB não informe os incrementos, calcula pelos extremos.

    if di is None or di <= 0:
        di = _longitude_increment(
            first_lon,
            last_lon,
            ni,
        )

    if dj is None or dj <= 0:
        dj = abs(last_lat - first_lat) / (nj - 1)

    if di <= 0 or dj <= 0:
        raise ValueError(
            f"Incrementos inválidos: di={di}, dj={dj}"
        )

    # Flags de varredura.

    i_scans_negatively = bool(
        _get_int(gid, "iScansNegatively", 0)
    )

    j_scans_positively = bool(
        _get_int(gid, "jScansPositively", 0)
    )

    j_points_consecutive = bool(
        _get_int(gid, "jPointsAreConsecutive", 0)
    )

    alternative_row_scanning = bool(
        _get_int(gid, "alternativeRowScanning", 0)
    )

    # Reconstrução dos eixos.

    sign_i = -1.0 if i_scans_negatively else 1.0

    # Para latitude, compara a direção declarada pelo bit de varredura
    # com a direção efetivamente indicada pelos pontos inicial/final.
    # No GRIB BAM examinado (GRIB1 regular_ll), jScansPositively=0,
    # mas a latitude vai de -90 para +90. Nesse caso, os extremos têm
    # precedência para reconstruir a sequência dos valores.
    endpoint_delta = last_lat - first_lat
    if abs(endpoint_delta) > 1e-8:
        sign_j = 1.0 if endpoint_delta > 0 else -1.0
        flag_sign_j = 1.0 if j_scans_positively else -1.0
        if sign_j != flag_sign_j:
            LOGGER.warning(
                "Inconsistência GRIB: jScansPositively=%s, mas latitude "
                "inicial/final indicam varredura %s. Usando os extremos "
                "para reconstruir a ordem dos pontos (%s -> %s).",
                int(j_scans_positively),
                "sul-norte" if sign_j > 0 else "norte-sul",
                first_lat,
                last_lat,
            )
    else:
        sign_j = 1.0 if j_scans_positively else -1.0

    longitude_axis = (
        first_lon
        + sign_i * np.arange(ni, dtype=np.float64) * di
    )

    latitude_axis = (
        first_lat
        + sign_j * np.arange(nj, dtype=np.float64) * dj
    )

    # Verificação dos extremos.
    # A longitude é comparada considerando a periodicidade de 360 graus.

    calculated_last_lon = longitude_axis[-1]

    longitude_difference = (
        calculated_last_lon - last_lon + 180.0
    ) % 360.0 - 180.0

    if abs(longitude_difference) > max(0.01, di * 0.05):

        LOGGER.warning(
            "Longitude final reconstruída difere da informada: "
            "%.6f versus %.6f.",
            calculated_last_lon,
            last_lon,
        )

    if not np.isclose(
        latitude_axis[-1],
        last_lat,
        atol=max(0.01, dj * 0.05),
    ):

        LOGGER.warning(
            "Latitude final reconstruída difere da informada: "
            "%.6f versus %.6f.",
            latitude_axis[-1],
            last_lat,
        )

    return {
        "ni": ni,
        "nj": nj,

        "latitude_axis": latitude_axis,
        "longitude_axis": longitude_axis,

        "di": float(di),
        "dj": float(dj),

        "i_scans_negatively": i_scans_negatively,
        "j_scans_positively": j_scans_positively,

        "j_points_consecutive": j_points_consecutive,
        "alternative_row_scanning": alternative_row_scanning,
    }


def _values_to_matrix(values, grid):
    """
    Converte os valores GRIB para matriz bidimensional.

    Considera:
        - varredura i ou j;
        - pontos consecutivos em i ou j;
        - varredura alternada.

    A matriz resultante mantém a ordem dos eixos reconstruídos
    em _build_grid().
    """

    ni = grid["ni"]
    nj = grid["nj"]

    values = np.asarray(
        values,
        dtype=np.float32,
    )

    if values.size != ni * nj:

        raise ValueError(
            f"Quantidade de valores incompatível: "
            f"{values.size}; esperado {ni * nj}."
        )

    if grid["j_points_consecutive"]:

        # O índice j varia mais rapidamente.
        matrix = values.reshape(ni, nj).T.copy()

        if grid["alternative_row_scanning"]:

            # Em colunas alternadas, a ordem de j é invertida.
            matrix[:, 1::2] = matrix[::-1, 1::2]

    else:

        # O índice i varia mais rapidamente.
        matrix = values.reshape(nj, ni).copy()

        if grid["alternative_row_scanning"]:

            # Em linhas alternadas, a ordem de i é invertida.
            matrix[1::2, :] = matrix[1::2, ::-1]

    return matrix


def _prepare_grid(grid):
    """
    Organiza a grade para o GeoTIFF:

        - norte para sul;
        - oeste para leste;
        - longitude entre -180 e 180.

    Retorna:
        row_order
        col_order
        transform
        dx
        dy
    """

    latitudes = grid["latitude_axis"]

    longitudes = grid["longitude_axis"]

    # Normaliza longitudes para -180 ... 180.

    longitudes = (
        (longitudes + 180.0) % 360.0
    ) - 180.0

    # Ordenação geográfica.

    row_order = np.argsort(latitudes)[::-1]

    col_order = np.argsort(longitudes)

    sorted_lats = latitudes[row_order]

    sorted_lons = longitudes[col_order]

    # Resolução.

    dx_values = np.diff(sorted_lons)

    dy_values = np.diff(sorted_lats)

    dx = float(np.median(dx_values))

    dy = float(abs(np.median(dy_values)))

    if dx <= 0 or dy <= 0:

        raise ValueError(
            "Não foi possível determinar a resolução da grade."
        )

    # Verifica regularidade.

    if not np.allclose(
        dx_values,
        dx,
        atol=1e-4,
    ):

        raise ValueError(
            "A grade não apresenta espaçamento longitudinal regular."
        )

    if not np.allclose(
        np.abs(dy_values),
        dy,
        atol=1e-4,
    ):

        raise ValueError(
            "A grade não apresenta espaçamento latitudinal regular."
        )

    # Coordenadas representam o centro dos pixels.

    west = float(sorted_lons[0] - dx / 2.0)

    north = float(sorted_lats[0] + dy / 2.0)

    transform = (
        Affine.translation(west, north)
        * Affine.scale(dx, -dy)
    )

    return (
        row_order,
        col_order,
        transform,
        dx,
        dy,
    )


# ============================================================
# LEITURA DOS CAMPOS DE VENTO
# ============================================================

def read_wind_messages(grib_path: Path):
    """
    Lê os campos de vento necessários.

    A leitura dos valores é feita exclusivamente com:

        codes_get_values(gid)

    Não são solicitadas latitudes ou longitudes ao ecCodes.
    """

    fields = {}

    grid_info = None

    with grib_path.open("rb") as grib_file:

        message_count = 0

        while True:

            gid = codes_grib_new_from_file(grib_file)

            if gid is None:
                break

            message_count += 1

            try:

                short_name = str(
                    _get_optional(
                        gid,
                        "shortName",
                        "",
                    )
                ).lower()

                type_level = _get_optional(
                    gid,
                    "typeOfLevel",
                )

                level = _get_int(
                    gid,
                    "level",
                )

                # Verifica se o campo é necessário.

                wanted = None

                for (
                    wanted_type,
                    wanted_level,
                ), names in WIND_FIELDS.items():

                    if (
                        type_level == wanted_type
                        and level == wanted_level
                        and short_name in names[:2]
                    ):

                        wanted = (
                            wanted_type,
                            wanted_level,
                            short_name,
                        )

                        break

                if wanted is None:
                    continue

                LOGGER.debug(
                    "Campo encontrado: %s | %s | nível %s",
                    short_name,
                    type_level,
                    level,
                )

                # Valores GRIB.

                values = codes_get_values(gid)

                values = np.asarray(
                    values,
                    dtype=np.float32,
                )

                # Reconstrução da grade.

                current_grid = _build_grid(gid)

                if grid_info is None:

                    grid_info = current_grid

                else:

                    if (
                        current_grid["ni"] != grid_info["ni"]
                        or current_grid["nj"] != grid_info["nj"]
                    ):

                        raise ValueError(
                            "Os campos possuem dimensões de grade diferentes."
                        )

                    if not np.allclose(
                        current_grid["latitude_axis"],
                        grid_info["latitude_axis"],
                        atol=1e-6,
                    ):

                        raise ValueError(
                            "As latitudes diferem entre os campos GRIB."
                        )

                    lon_diff = (
                        current_grid["longitude_axis"]
                        - grid_info["longitude_axis"]
                        + 180.0
                    ) % 360.0 - 180.0

                    if not np.allclose(
                        lon_diff,
                        0.0,
                        atol=1e-6,
                    ):

                        raise ValueError(
                            "As longitudes diferem entre os campos GRIB."
                        )

                # Converte a sequência GRIB para matriz.

                matrix = _values_to_matrix(
                    values,
                    current_grid,
                )

                key = _message_key(gid)

                fields[
                    (
                        wanted[0],
                        wanted[1],
                        short_name,
                        key,
                    )
                ] = {
                    "values": matrix,

                    "datetime": _message_datetime(gid),

                    "units": _get_optional(
                        gid,
                        "units",
                        "",
                    ),
                }

            finally:

                codes_release(gid)

    LOGGER.info(
        "Mensagens GRIB examinadas: %d",
        message_count,
    )

    if not fields:

        raise RuntimeError(
            "Nenhum campo de vento esperado foi encontrado no GRIB.\n"
            "Verifique se o arquivo contém uves/vves e uvel/vvel."
        )

    return fields, grid_info


# ============================================================
# CÁLCULO DE VELOCIDADE E DIREÇÃO
# ============================================================

def wind_speed_direction(u, v):
    """
    Calcula velocidade e direção meteorológica do vento.

    U:
        Componente zonal.
        Positivo para leste.

    V:
        Componente meridional.
        Positivo para norte.

    Direção:
        Direção meteorológica, isto é, de onde o vento vem.

    Exemplos:
        0°   = vento vindo do norte
        90°  = vento vindo do leste
        180° = vento vindo do sul
        270° = vento vindo do oeste
    """

    u = np.asarray(u, dtype=np.float32)

    v = np.asarray(v, dtype=np.float32)

    invalid = (
        ~np.isfinite(u)
        | ~np.isfinite(v)
        | (np.abs(u) > 1.0e10)
        | (np.abs(v) > 1.0e10)
    )

    # Velocidade.

    speed = np.hypot(
        u,
        v,
    ).astype(np.float32)

    # Direção meteorológica.

    direction = (
        270.0 - np.degrees(
            np.arctan2(v, u)
        )
    ) % 360.0

    direction = direction.astype(np.float32)

    speed[invalid] = np.nan

    direction[invalid] = np.nan

    return speed, direction


# ============================================================
# GRAVAÇÃO DOS GEOTIFFS
# ============================================================

def _crop_to_projwin(data: np.ndarray, transform: Affine, projwin):
    """Recorta um array pela extensão WEST NORTH EAST SOUTH."""
    if projwin is None:
        return data, transform

    west, north, east, south = map(float, projwin)
    window = from_bounds(west, south, east, north, transform)
    window = window.round_offsets().round_lengths()

    full_window = Window(
        col_off=0, row_off=0,
        width=data.shape[1], height=data.shape[0],
    )
    try:
        window = window.intersection(full_window)
    except rasterio.errors.WindowError as exc:
        raise ValueError(
            f"O recorte {tuple(projwin)} não intercepta o raster. "
            "Verifique a orientação e a extensão geográfica da grade."
        ) from exc

    col_start = max(0, int(window.col_off))
    row_start = max(0, int(window.row_off))
    col_end = min(data.shape[1], col_start + int(window.width))
    row_end = min(data.shape[0], row_start + int(window.height))

    if col_end <= col_start or row_end <= row_start:
        raise ValueError(f"O recorte {tuple(projwin)} resultou em janela vazia.")

    actual_window = Window(
        col_off=col_start, row_off=row_start,
        width=col_end-col_start, height=row_end-row_start,
    )
    cropped = data[row_start:row_end, col_start:col_end]
    return cropped, window_transform(actual_window, transform)


def write_geotiff(
    output_path: Path,
    data: np.ndarray,
    transform: Affine,
    description: str,
    units: str,
    timestamp: datetime,
    level_label: str,
    projwin=None,
):
    """Grava GeoTIFF float32 em EPSG:4326, aplicando recorte opcional."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    data, transform = _crop_to_projwin(data, transform, projwin)
    output = np.where(np.isfinite(data), data, NODATA).astype(np.float32)

    profile = {
        "driver": "GTiff",
        "height": output.shape[0],
        "width": output.shape[1],
        "count": 1,
        "dtype": "float32",
        "crs": "EPSG:4326",
        "transform": transform,
        "nodata": NODATA,
        "compress": "deflate",
        "predictor": 3,
        "tiled": True,
        "BIGTIFF": "IF_SAFER",
    }

    with rasterio.open(output_path, "w", **profile) as dst:
        dst.write(output, 1)
        dst.set_band_description(1, description)
        dst.update_tags(
            product="BAM",
            variable=description,
            units=units,
            level=level_label,
            valid_datetime=timestamp.strftime("%Y-%m-%d %H:%M:%S") if timestamp else "",
            direction_convention=(
                "Meteorological: direction from which wind blows"
                if "DIRECTION" in description.upper() else ""
            ),
            vector_convention=(
                "U positive eastward; V positive northward"
                if "COMPONENT U" in description.upper()
                or "COMPONENT V" in description.upper() else ""
            ),
            source="CPTEC/INPE BAM",
        )


# ============================================================
# PROCESSAMENTO DO GRIB
# ============================================================

def process_grib(
    grib_path: Path,
    output_root: Path,
    overwrite=False,
    projwin=(-85.0, 15.0, -30.0, -60.0),
):
    """
    Processa os campos U/V e gera os GeoTIFFs.

    Para cada nível:
        - velocidade;
        - direção.

    Saída organizada por ano e data.
    """

    LOGGER.info(
        "Lendo arquivo GRIB: %s",
        grib_path,
    )

    fields, grid_info = read_wind_messages(
        grib_path,
    )

    (
        row_order,
        col_order,
        transform,
        dx,
        dy,
    ) = _prepare_grid(
        grid_info,
    )

    LOGGER.info(
        "Grade reconstruída: %d colunas x %d linhas",
        grid_info["ni"],
        grid_info["nj"],
    )

    LOGGER.info(
        "Resolução aproximada: %.5f° x %.5f°",
        dx,
        dy,
    )

    LOGGER.info(
        "Campos de vento encontrados: %d",
        len(fields),
    )

    generated = []

    # Percorre superfície e níveis de pressão.

    for (
        type_level,
        level,
    ), (
        u_name,
        v_name,
        level_label,
    ) in WIND_FIELDS.items():

        LOGGER.info(
            "Processando nível: %s",
            level_label,
        )

        # Localiza componente U.

        u_candidates = {
            key: value

            for (
                t,
                lev,
                short,
                key,
            ), value in fields.items()

            if (
                t == type_level
                and lev == level
                and short == u_name
            )
        }

        # Localiza componente V.

        v_candidates = {
            key: value

            for (
                t,
                lev,
                short,
                key,
            ), value in fields.items()

            if (
                t == type_level
                and lev == level
                and short == v_name
            )
        }

        # Associação temporal entre U e V.

        common_keys = sorted(
            set(u_candidates) & set(v_candidates)
        )

        if not common_keys:

            LOGGER.warning(
                "Par %s/%s não encontrado para %s.",
                u_name,
                v_name,
                level_label,
            )

            continue

        for key in common_keys:

            u_item = u_candidates[key]

            v_item = v_candidates[key]

            timestamp = (
                u_item["datetime"]
                or v_item["datetime"]
            )

            if timestamp is None:

                LOGGER.warning(
                    "Data/hora não identificada para %s. "
                    "Par ignorado.",
                    level_label,
                )

                continue

            # Organiza os dados geograficamente.

            u = u_item["values"][
                np.ix_(
                    row_order,
                    col_order,
                )
            ]

            v = v_item["values"][
                np.ix_(
                    row_order,
                    col_order,
                )
            ]

            # Calcula velocidade e direção meteorológica.
            speed, direction = wind_speed_direction(u, v)

            # Organização dos diretórios:
            # output_root/
            #   BAM_WIND_SPEED/YYYY/YYYYMMDD/BAM_WIND_SPEED_...
            #   BAM_WIND_DIRECTION/YYYY/YYYYMMDD/BAM_WIND_DIRECTION_...
            #   BAM_WIND_U/YYYY/YYYYMMDD/BAM_WIND_U_...
            #   BAM_WIND_V/YYYY/YYYYMMDD/BAM_WIND_V_...

            year = timestamp.strftime("%Y")
            date = timestamp.strftime("%Y%m%d")
            date_stamp = timestamp.strftime("%Y%m%d%H")

            speed_dir = output_root / "BAM_WIND_SPEED" / year / date
            direction_dir = output_root / "BAM_WIND_DIRECTION" / year / date
            u_dir = output_root / "BAM_WIND_U" / year / date
            v_dir = output_root / "BAM_WIND_V" / year / date

            speed_path = (
                speed_dir
                / f"BAM_WIND_SPEED_{level_label}_{date_stamp}.tif"
            )

            direction_path = (
                direction_dir
                / f"BAM_WIND_DIRECTION_{level_label}_{date_stamp}.tif"
            )

            u_path = (
                u_dir
                / f"BAM_WIND_U_{level_label}_{date_stamp}.tif"
            )

            v_path = (
                v_dir
                / f"BAM_WIND_V_{level_label}_{date_stamp}.tif"
            )

            # Verifica todos os destinos antes de iniciar a gravação.
            output_paths = (u_path, v_path, speed_path, direction_path)
            if not overwrite:
                for path in output_paths:

                    if path.exists():

                        raise FileExistsError(
                            f"Arquivo já existe: {path}\n"
                            "Utilize --overwrite para substituir."
                        )

            # Componentes vetoriais U/V em m/s. São os dados preferenciais
            # para construir as setas no Leaflet (U=leste/oeste; V=norte/sul).
            write_geotiff(
                output_path=u_path, data=u, transform=transform,
                description=f"BAM wind component U {level_label}",
                units="m s-1", timestamp=timestamp, level_label=level_label,
                projwin=projwin,
            )
            write_geotiff(
                output_path=v_path, data=v, transform=transform,
                description=f"BAM wind component V {level_label}",
                units="m s-1", timestamp=timestamp, level_label=level_label,
                projwin=projwin,
            )

            # Grava velocidade.

            write_geotiff(
                output_path=speed_path,

                data=speed,

                transform=transform,

                description=f"BAM wind speed {level_label}",

                units="m s-1",

                timestamp=timestamp,

                level_label=level_label,
                projwin=projwin,
            )

            # Grava direção.

            write_geotiff(
                output_path=direction_path,

                data=direction,

                transform=transform,

                description=f"BAM wind direction {level_label}",

                units="degree",

                timestamp=timestamp,

                level_label=level_label,
                projwin=projwin,
            )

            generated.extend(output_paths)

            for output_path in output_paths:
                LOGGER.info("Gerado: %s", output_path)

    if not generated:

        raise RuntimeError(
            "Nenhum GeoTIFF foi gerado.\n"
            "Confira se os campos U/V e os níveis solicitados "
            "existem no GRIB."
        )

    return generated


# ============================================================
# ARGUMENTOS DE LINHA DE COMANDO
# ============================================================

def parse_args():

    parser = argparse.ArgumentParser(
        description=(
            "Processa vento do modelo BAM/CPTEC-INPE "
            "e gera GeoTIFFs."
        )
    )

    parser.add_argument(
        "grib",
        type=Path,
        help="Arquivo GRIB do BAM.",
    )

    parser.add_argument(
        "--output-dir",
        type=Path,

        default=Path(
            "/home/jurandir/cipc_output/geotiff"
        ),

        help=(
            "Diretório raiz de saída dos quatro produtos BAM. "
            "Padrão: /home/jurandir/cipc_output/geotiff"
        ),
    )

    parser.add_argument(
        "--projwin",
        nargs=4,
        type=float,
        metavar=("WEST", "NORTH", "EAST", "SOUTH"),
        default=(-85.0, 15.0, -30.0, -60.0),
        help=(
            "Recorte geográfico WEST NORTH EAST SOUTH. "
            "Padrão: -85 15 -30 -60 (América do Sul)."
        ),
    )
    parser.add_argument(
        "--no-crop",
        action="store_true",
        help="Desativa o recorte e grava a grade completa do BAM.",
    )

    parser.add_argument(
        "--overwrite",
        action="store_true",

        help="Sobrescreve GeoTIFFs existentes.",
    )

    parser.add_argument(
        "--verbose",
        action="store_true",

        help="Exibe mensagens detalhadas.",
    )

    return parser.parse_args()


# ============================================================
# MAIN
# ============================================================

def main():

    args = parse_args()

    logging.basicConfig(
        level=(
            logging.DEBUG
            if args.verbose
            else logging.INFO
        ),

        format=(
            "%(asctime)s | %(levelname)s | %(message)s"
        ),

        datefmt="%Y-%m-%d %H:%M:%S",
    )

    grib_path = args.grib.expanduser().resolve()

    output_dir = args.output_dir.expanduser().resolve()

    if not grib_path.is_file():

        LOGGER.error(
            "Arquivo GRIB não encontrado: %s",
            grib_path,
        )

        return 1

    west, north, east, south = args.projwin
    if not args.no_crop and not (west < east and south < north):
        LOGGER.error(
            "--projwin inválido. Use WEST NORTH EAST SOUTH, com "
            "WEST < EAST e SOUTH < NORTH."
        )
        return 2

    projwin = None if args.no_crop else tuple(args.projwin)

    try:

        generated = process_grib(
            grib_path=grib_path,
            output_root=output_dir,
            overwrite=args.overwrite,
            projwin=projwin,
        )

    except Exception as exc:

        LOGGER.exception(
            "Falha no processamento: %s",
            exc,
        )

        return 1

    LOGGER.info(
        "Processamento concluído."
    )

    LOGGER.info(
        "Total de GeoTIFFs gerados: %d",
        len(generated),
    )

    LOGGER.info(
        "Diretório de saída: %s",
        output_dir,
    )

    return 0


if __name__ == "__main__":

    sys.exit(main())




# Funciona, salva no diretório BAM/WIND...
# #!/usr/bin/env python3
# """
# Processa vento do modelo BAM/CPTEC-INPE a partir de arquivo GRIB.

# Gera GeoTIFFs de:
#     - componente zonal U (m/s)
#     - componente meridional V (m/s)
#     - velocidade do vento (m/s)
#     - direção meteorológica do vento (graus)

# Níveis:
#     - superfície: uves / vves
#     - 1000 hPa:    uvel / vvel
#     - 850 hPa:     uvel / vvel
#     - 500 hPa:     uvel / vvel
#     - 200 hPa:     uvel / vvel

# IMPORTANTE:
#     A rotina NÃO utiliza geoiterator do ecCodes.
#     Também NÃO solicita arrays de latitudes e longitudes.

#     A grade é reconstruída utilizando:
#         Ni
#         Nj
#         latitudeOfFirstGridPointInDegrees
#         longitudeOfFirstGridPointInDegrees
#         latitudeOfLastGridPointInDegrees
#         longitudeOfLastGridPointInDegrees
#         iDirectionIncrementInDegrees
#         jDirectionIncrementInDegrees
#         iScansNegatively
#         jScansPositively
#         jPointsAreConsecutive
#         alternativeRowScanning

# Dependências:
#     pip install numpy rasterio affine eccodes

# Exemplo:
#     python process_bam_wind.py arquivo.grb

#     python process_bam_wind.py arquivo.grb \
#         --output-dir /home/jurandir/cipc_data/BAM/WIND

#     python process_bam_wind.py arquivo.grb --overwrite --verbose
# """

# from __future__ import annotations

# import argparse
# import logging
# import sys

# from datetime import datetime
# from pathlib import Path

# import numpy as np
# import rasterio
# from rasterio.windows import Window, from_bounds, transform as window_transform

# from affine import Affine

# from eccodes import (
#     codes_get,
#     codes_get_values,
#     codes_grib_new_from_file,
#     codes_release,
# )


# LOGGER = logging.getLogger("process_bam_wind")


# # ============================================================
# # CONFIGURAÇÃO
# # ============================================================

# PRESSURE_LEVELS = (1000, 850, 500, 200)


# WIND_FIELDS = {
#     ("surface", 0): ("uves", "vves", "SURFACE"),

#     **{
#         ("isobaricInhPa", level): (
#             "uvel",
#             "vvel",
#             f"{level}hPa",
#         )
#         for level in PRESSURE_LEVELS
#     },
# }


# NODATA = -9999.0


# # ============================================================
# # LEITURA DE CHAVES GRIB
# # ============================================================

# def _get_optional(gid, key, default=None):
#     """
#     Obtém uma chave GRIB.

#     Retorna default quando a chave não existe.
#     """

#     try:
#         return codes_get(gid, key)

#     except Exception:
#         return default


# def _get_int(gid, key, default=0):
#     """
#     Obtém uma chave GRIB como inteiro.
#     """

#     value = _get_optional(gid, key, default)

#     try:
#         return int(value)

#     except (TypeError, ValueError):
#         return int(default)


# def _get_float(gid, key, default=None):
#     """
#     Obtém uma chave GRIB como float.
#     """

#     value = _get_optional(gid, key, default)

#     try:
#         return float(value)

#     except (TypeError, ValueError):
#         return default


# # ============================================================
# # DATA E HORA
# # ============================================================

# def _message_datetime(gid):
#     """
#     Retorna a data/hora de validade do campo GRIB.
#     """

#     date = _get_optional(gid, "validityDate")
#     time = _get_optional(gid, "validityTime")

#     if date is not None and time is not None:

#         try:
#             return datetime.strptime(
#                 f"{int(date):08d}{int(time):04d}",
#                 "%Y%m%d%H%M",
#             )

#         except ValueError:
#             pass

#     date = _get_optional(gid, "dataDate")
#     time = _get_optional(gid, "dataTime")

#     if date is not None and time is not None:

#         try:
#             return datetime.strptime(
#                 f"{int(date):08d}{int(time):04d}",
#                 "%Y%m%d%H%M",
#             )

#         except ValueError:
#             pass

#     return None


# def _message_key(gid):
#     """
#     Identifica um campo GRIB pelo nível e horário.

#     Permite associar corretamente os componentes U e V.
#     """

#     return (
#         _get_optional(gid, "typeOfLevel"),

#         _get_int(gid, "level"),

#         _get_int(gid, "dataDate"),

#         _get_int(gid, "dataTime"),

#         _get_int(gid, "validityDate"),

#         _get_int(gid, "validityTime"),

#         _get_int(gid, "step"),

#         str(_get_optional(gid, "stepType", "")),
#     )


# # ============================================================
# # RECONSTRUÇÃO DA GRADE
# # ============================================================

# def _longitude_increment(first_lon, last_lon, ni):
#     """
#     Determina o incremento longitudinal.

#     Considera também a possibilidade de cruzamento do meridiano
#     de 180 graus.
#     """

#     if ni < 2:
#         raise ValueError("Ni precisa ser maior ou igual a 2.")

#     difference = last_lon - first_lon

#     if difference > 180:
#         difference -= 360

#     elif difference < -180:
#         difference += 360

#     return abs(difference) / (ni - 1)


# def _build_grid(gid):
#     """
#     Reconstrói a grade regular do GRIB sem utilizar geoiterator.

#     Retorna:
#         ni
#         nj
#         latitudes
#         longitudes
#         flags de varredura
#     """

#     ni = _get_int(gid, "Ni")
#     nj = _get_int(gid, "Nj")

#     if ni <= 1 or nj <= 1:
#         raise ValueError(
#             f"Dimensões de grade inválidas: Ni={ni}, Nj={nj}"
#         )

#     first_lat = _get_float(
#         gid,
#         "latitudeOfFirstGridPointInDegrees",
#     )

#     first_lon = _get_float(
#         gid,
#         "longitudeOfFirstGridPointInDegrees",
#     )

#     last_lat = _get_float(
#         gid,
#         "latitudeOfLastGridPointInDegrees",
#     )

#     last_lon = _get_float(
#         gid,
#         "longitudeOfLastGridPointInDegrees",
#     )

#     if None in (first_lat, first_lon, last_lat, last_lon):
#         raise ValueError(
#             "Não foi possível obter as coordenadas dos extremos da grade."
#         )

#     # Incrementos informados pelo GRIB.

#     di = _get_float(
#         gid,
#         "iDirectionIncrementInDegrees",
#     )

#     dj = _get_float(
#         gid,
#         "jDirectionIncrementInDegrees",
#     )

#     # Caso o GRIB não informe os incrementos, calcula pelos extremos.

#     if di is None or di <= 0:
#         di = _longitude_increment(
#             first_lon,
#             last_lon,
#             ni,
#         )

#     if dj is None or dj <= 0:
#         dj = abs(last_lat - first_lat) / (nj - 1)

#     if di <= 0 or dj <= 0:
#         raise ValueError(
#             f"Incrementos inválidos: di={di}, dj={dj}"
#         )

#     # Flags de varredura.

#     i_scans_negatively = bool(
#         _get_int(gid, "iScansNegatively", 0)
#     )

#     j_scans_positively = bool(
#         _get_int(gid, "jScansPositively", 0)
#     )

#     j_points_consecutive = bool(
#         _get_int(gid, "jPointsAreConsecutive", 0)
#     )

#     alternative_row_scanning = bool(
#         _get_int(gid, "alternativeRowScanning", 0)
#     )

#     # Reconstrução dos eixos.

#     sign_i = -1.0 if i_scans_negatively else 1.0

#     # Para latitude, compara a direção declarada pelo bit de varredura
#     # com a direção efetivamente indicada pelos pontos inicial/final.
#     # No GRIB BAM examinado (GRIB1 regular_ll), jScansPositively=0,
#     # mas a latitude vai de -90 para +90. Nesse caso, os extremos têm
#     # precedência para reconstruir a sequência dos valores.
#     endpoint_delta = last_lat - first_lat
#     if abs(endpoint_delta) > 1e-8:
#         sign_j = 1.0 if endpoint_delta > 0 else -1.0
#         flag_sign_j = 1.0 if j_scans_positively else -1.0
#         if sign_j != flag_sign_j:
#             LOGGER.warning(
#                 "Inconsistência GRIB: jScansPositively=%s, mas latitude "
#                 "inicial/final indicam varredura %s. Usando os extremos "
#                 "para reconstruir a ordem dos pontos (%s -> %s).",
#                 int(j_scans_positively),
#                 "sul-norte" if sign_j > 0 else "norte-sul",
#                 first_lat,
#                 last_lat,
#             )
#     else:
#         sign_j = 1.0 if j_scans_positively else -1.0

#     longitude_axis = (
#         first_lon
#         + sign_i * np.arange(ni, dtype=np.float64) * di
#     )

#     latitude_axis = (
#         first_lat
#         + sign_j * np.arange(nj, dtype=np.float64) * dj
#     )

#     # Verificação dos extremos.
#     # A longitude é comparada considerando a periodicidade de 360 graus.

#     calculated_last_lon = longitude_axis[-1]

#     longitude_difference = (
#         calculated_last_lon - last_lon + 180.0
#     ) % 360.0 - 180.0

#     if abs(longitude_difference) > max(0.01, di * 0.05):

#         LOGGER.warning(
#             "Longitude final reconstruída difere da informada: "
#             "%.6f versus %.6f.",
#             calculated_last_lon,
#             last_lon,
#         )

#     if not np.isclose(
#         latitude_axis[-1],
#         last_lat,
#         atol=max(0.01, dj * 0.05),
#     ):

#         LOGGER.warning(
#             "Latitude final reconstruída difere da informada: "
#             "%.6f versus %.6f.",
#             latitude_axis[-1],
#             last_lat,
#         )

#     return {
#         "ni": ni,
#         "nj": nj,

#         "latitude_axis": latitude_axis,
#         "longitude_axis": longitude_axis,

#         "di": float(di),
#         "dj": float(dj),

#         "i_scans_negatively": i_scans_negatively,
#         "j_scans_positively": j_scans_positively,

#         "j_points_consecutive": j_points_consecutive,
#         "alternative_row_scanning": alternative_row_scanning,
#     }


# def _values_to_matrix(values, grid):
#     """
#     Converte os valores GRIB para matriz bidimensional.

#     Considera:
#         - varredura i ou j;
#         - pontos consecutivos em i ou j;
#         - varredura alternada.

#     A matriz resultante mantém a ordem dos eixos reconstruídos
#     em _build_grid().
#     """

#     ni = grid["ni"]
#     nj = grid["nj"]

#     values = np.asarray(
#         values,
#         dtype=np.float32,
#     )

#     if values.size != ni * nj:

#         raise ValueError(
#             f"Quantidade de valores incompatível: "
#             f"{values.size}; esperado {ni * nj}."
#         )

#     if grid["j_points_consecutive"]:

#         # O índice j varia mais rapidamente.
#         matrix = values.reshape(ni, nj).T.copy()

#         if grid["alternative_row_scanning"]:

#             # Em colunas alternadas, a ordem de j é invertida.
#             matrix[:, 1::2] = matrix[::-1, 1::2]

#     else:

#         # O índice i varia mais rapidamente.
#         matrix = values.reshape(nj, ni).copy()

#         if grid["alternative_row_scanning"]:

#             # Em linhas alternadas, a ordem de i é invertida.
#             matrix[1::2, :] = matrix[1::2, ::-1]

#     return matrix


# def _prepare_grid(grid):
#     """
#     Organiza a grade para o GeoTIFF:

#         - norte para sul;
#         - oeste para leste;
#         - longitude entre -180 e 180.

#     Retorna:
#         row_order
#         col_order
#         transform
#         dx
#         dy
#     """

#     latitudes = grid["latitude_axis"]

#     longitudes = grid["longitude_axis"]

#     # Normaliza longitudes para -180 ... 180.

#     longitudes = (
#         (longitudes + 180.0) % 360.0
#     ) - 180.0

#     # Ordenação geográfica.

#     row_order = np.argsort(latitudes)[::-1]

#     col_order = np.argsort(longitudes)

#     sorted_lats = latitudes[row_order]

#     sorted_lons = longitudes[col_order]

#     # Resolução.

#     dx_values = np.diff(sorted_lons)

#     dy_values = np.diff(sorted_lats)

#     dx = float(np.median(dx_values))

#     dy = float(abs(np.median(dy_values)))

#     if dx <= 0 or dy <= 0:

#         raise ValueError(
#             "Não foi possível determinar a resolução da grade."
#         )

#     # Verifica regularidade.

#     if not np.allclose(
#         dx_values,
#         dx,
#         atol=1e-4,
#     ):

#         raise ValueError(
#             "A grade não apresenta espaçamento longitudinal regular."
#         )

#     if not np.allclose(
#         np.abs(dy_values),
#         dy,
#         atol=1e-4,
#     ):

#         raise ValueError(
#             "A grade não apresenta espaçamento latitudinal regular."
#         )

#     # Coordenadas representam o centro dos pixels.

#     west = float(sorted_lons[0] - dx / 2.0)

#     north = float(sorted_lats[0] + dy / 2.0)

#     transform = (
#         Affine.translation(west, north)
#         * Affine.scale(dx, -dy)
#     )

#     return (
#         row_order,
#         col_order,
#         transform,
#         dx,
#         dy,
#     )


# # ============================================================
# # LEITURA DOS CAMPOS DE VENTO
# # ============================================================

# def read_wind_messages(grib_path: Path):
#     """
#     Lê os campos de vento necessários.

#     A leitura dos valores é feita exclusivamente com:

#         codes_get_values(gid)

#     Não são solicitadas latitudes ou longitudes ao ecCodes.
#     """

#     fields = {}

#     grid_info = None

#     with grib_path.open("rb") as grib_file:

#         message_count = 0

#         while True:

#             gid = codes_grib_new_from_file(grib_file)

#             if gid is None:
#                 break

#             message_count += 1

#             try:

#                 short_name = str(
#                     _get_optional(
#                         gid,
#                         "shortName",
#                         "",
#                     )
#                 ).lower()

#                 type_level = _get_optional(
#                     gid,
#                     "typeOfLevel",
#                 )

#                 level = _get_int(
#                     gid,
#                     "level",
#                 )

#                 # Verifica se o campo é necessário.

#                 wanted = None

#                 for (
#                     wanted_type,
#                     wanted_level,
#                 ), names in WIND_FIELDS.items():

#                     if (
#                         type_level == wanted_type
#                         and level == wanted_level
#                         and short_name in names[:2]
#                     ):

#                         wanted = (
#                             wanted_type,
#                             wanted_level,
#                             short_name,
#                         )

#                         break

#                 if wanted is None:
#                     continue

#                 LOGGER.debug(
#                     "Campo encontrado: %s | %s | nível %s",
#                     short_name,
#                     type_level,
#                     level,
#                 )

#                 # Valores GRIB.

#                 values = codes_get_values(gid)

#                 values = np.asarray(
#                     values,
#                     dtype=np.float32,
#                 )

#                 # Reconstrução da grade.

#                 current_grid = _build_grid(gid)

#                 if grid_info is None:

#                     grid_info = current_grid

#                 else:

#                     if (
#                         current_grid["ni"] != grid_info["ni"]
#                         or current_grid["nj"] != grid_info["nj"]
#                     ):

#                         raise ValueError(
#                             "Os campos possuem dimensões de grade diferentes."
#                         )

#                     if not np.allclose(
#                         current_grid["latitude_axis"],
#                         grid_info["latitude_axis"],
#                         atol=1e-6,
#                     ):

#                         raise ValueError(
#                             "As latitudes diferem entre os campos GRIB."
#                         )

#                     lon_diff = (
#                         current_grid["longitude_axis"]
#                         - grid_info["longitude_axis"]
#                         + 180.0
#                     ) % 360.0 - 180.0

#                     if not np.allclose(
#                         lon_diff,
#                         0.0,
#                         atol=1e-6,
#                     ):

#                         raise ValueError(
#                             "As longitudes diferem entre os campos GRIB."
#                         )

#                 # Converte a sequência GRIB para matriz.

#                 matrix = _values_to_matrix(
#                     values,
#                     current_grid,
#                 )

#                 key = _message_key(gid)

#                 fields[
#                     (
#                         wanted[0],
#                         wanted[1],
#                         short_name,
#                         key,
#                     )
#                 ] = {
#                     "values": matrix,

#                     "datetime": _message_datetime(gid),

#                     "units": _get_optional(
#                         gid,
#                         "units",
#                         "",
#                     ),
#                 }

#             finally:

#                 codes_release(gid)

#     LOGGER.info(
#         "Mensagens GRIB examinadas: %d",
#         message_count,
#     )

#     if not fields:

#         raise RuntimeError(
#             "Nenhum campo de vento esperado foi encontrado no GRIB.\n"
#             "Verifique se o arquivo contém uves/vves e uvel/vvel."
#         )

#     return fields, grid_info


# # ============================================================
# # CÁLCULO DE VELOCIDADE E DIREÇÃO
# # ============================================================

# def wind_speed_direction(u, v):
#     """
#     Calcula velocidade e direção meteorológica do vento.

#     U:
#         Componente zonal.
#         Positivo para leste.

#     V:
#         Componente meridional.
#         Positivo para norte.

#     Direção:
#         Direção meteorológica, isto é, de onde o vento vem.

#     Exemplos:
#         0°   = vento vindo do norte
#         90°  = vento vindo do leste
#         180° = vento vindo do sul
#         270° = vento vindo do oeste
#     """

#     u = np.asarray(u, dtype=np.float32)

#     v = np.asarray(v, dtype=np.float32)

#     invalid = (
#         ~np.isfinite(u)
#         | ~np.isfinite(v)
#         | (np.abs(u) > 1.0e10)
#         | (np.abs(v) > 1.0e10)
#     )

#     # Velocidade.

#     speed = np.hypot(
#         u,
#         v,
#     ).astype(np.float32)

#     # Direção meteorológica.

#     direction = (
#         270.0 - np.degrees(
#             np.arctan2(v, u)
#         )
#     ) % 360.0

#     direction = direction.astype(np.float32)

#     speed[invalid] = np.nan

#     direction[invalid] = np.nan

#     return speed, direction


# # ============================================================
# # GRAVAÇÃO DOS GEOTIFFS
# # ============================================================

# def _crop_to_projwin(data: np.ndarray, transform: Affine, projwin):
#     """Recorta um array pela extensão WEST NORTH EAST SOUTH."""
#     if projwin is None:
#         return data, transform

#     west, north, east, south = map(float, projwin)
#     window = from_bounds(west, south, east, north, transform)
#     window = window.round_offsets().round_lengths()

#     full_window = Window(
#         col_off=0, row_off=0,
#         width=data.shape[1], height=data.shape[0],
#     )
#     try:
#         window = window.intersection(full_window)
#     except rasterio.errors.WindowError as exc:
#         raise ValueError(
#             f"O recorte {tuple(projwin)} não intercepta o raster. "
#             "Verifique a orientação e a extensão geográfica da grade."
#         ) from exc

#     col_start = max(0, int(window.col_off))
#     row_start = max(0, int(window.row_off))
#     col_end = min(data.shape[1], col_start + int(window.width))
#     row_end = min(data.shape[0], row_start + int(window.height))

#     if col_end <= col_start or row_end <= row_start:
#         raise ValueError(f"O recorte {tuple(projwin)} resultou em janela vazia.")

#     actual_window = Window(
#         col_off=col_start, row_off=row_start,
#         width=col_end-col_start, height=row_end-row_start,
#     )
#     cropped = data[row_start:row_end, col_start:col_end]
#     return cropped, window_transform(actual_window, transform)


# def write_geotiff(
#     output_path: Path,
#     data: np.ndarray,
#     transform: Affine,
#     description: str,
#     units: str,
#     timestamp: datetime,
#     level_label: str,
#     projwin=None,
# ):
#     """Grava GeoTIFF float32 em EPSG:4326, aplicando recorte opcional."""
#     output_path.parent.mkdir(parents=True, exist_ok=True)

#     data, transform = _crop_to_projwin(data, transform, projwin)
#     output = np.where(np.isfinite(data), data, NODATA).astype(np.float32)

#     profile = {
#         "driver": "GTiff",
#         "height": output.shape[0],
#         "width": output.shape[1],
#         "count": 1,
#         "dtype": "float32",
#         "crs": "EPSG:4326",
#         "transform": transform,
#         "nodata": NODATA,
#         "compress": "deflate",
#         "predictor": 3,
#         "tiled": True,
#         "BIGTIFF": "IF_SAFER",
#     }

#     with rasterio.open(output_path, "w", **profile) as dst:
#         dst.write(output, 1)
#         dst.set_band_description(1, description)
#         dst.update_tags(
#             product="BAM",
#             variable=description,
#             units=units,
#             level=level_label,
#             valid_datetime=timestamp.strftime("%Y-%m-%d %H:%M:%S") if timestamp else "",
#             direction_convention=(
#                 "Meteorological: direction from which wind blows"
#                 if "DIRECTION" in description.upper() else ""
#             ),
#             vector_convention=(
#                 "U positive eastward; V positive northward"
#                 if "COMPONENT U" in description.upper()
#                 or "COMPONENT V" in description.upper() else ""
#             ),
#             source="CPTEC/INPE BAM",
#         )


# # ============================================================
# # PROCESSAMENTO DO GRIB
# # ============================================================

# def process_grib(
#     grib_path: Path,
#     output_root: Path,
#     overwrite=False,
#     projwin=(-85.0, 15.0, -30.0, -60.0),
# ):
#     """
#     Processa os campos U/V e gera os GeoTIFFs.

#     Para cada nível:
#         - velocidade;
#         - direção.

#     Saída organizada por ano e data.
#     """

#     LOGGER.info(
#         "Lendo arquivo GRIB: %s",
#         grib_path,
#     )

#     fields, grid_info = read_wind_messages(
#         grib_path,
#     )

#     (
#         row_order,
#         col_order,
#         transform,
#         dx,
#         dy,
#     ) = _prepare_grid(
#         grid_info,
#     )

#     LOGGER.info(
#         "Grade reconstruída: %d colunas x %d linhas",
#         grid_info["ni"],
#         grid_info["nj"],
#     )

#     LOGGER.info(
#         "Resolução aproximada: %.5f° x %.5f°",
#         dx,
#         dy,
#     )

#     LOGGER.info(
#         "Campos de vento encontrados: %d",
#         len(fields),
#     )

#     generated = []

#     # Percorre superfície e níveis de pressão.

#     for (
#         type_level,
#         level,
#     ), (
#         u_name,
#         v_name,
#         level_label,
#     ) in WIND_FIELDS.items():

#         LOGGER.info(
#             "Processando nível: %s",
#             level_label,
#         )

#         # Localiza componente U.

#         u_candidates = {
#             key: value

#             for (
#                 t,
#                 lev,
#                 short,
#                 key,
#             ), value in fields.items()

#             if (
#                 t == type_level
#                 and lev == level
#                 and short == u_name
#             )
#         }

#         # Localiza componente V.

#         v_candidates = {
#             key: value

#             for (
#                 t,
#                 lev,
#                 short,
#                 key,
#             ), value in fields.items()

#             if (
#                 t == type_level
#                 and lev == level
#                 and short == v_name
#             )
#         }

#         # Associação temporal entre U e V.

#         common_keys = sorted(
#             set(u_candidates) & set(v_candidates)
#         )

#         if not common_keys:

#             LOGGER.warning(
#                 "Par %s/%s não encontrado para %s.",
#                 u_name,
#                 v_name,
#                 level_label,
#             )

#             continue

#         for key in common_keys:

#             u_item = u_candidates[key]

#             v_item = v_candidates[key]

#             timestamp = (
#                 u_item["datetime"]
#                 or v_item["datetime"]
#             )

#             if timestamp is None:

#                 LOGGER.warning(
#                     "Data/hora não identificada para %s. "
#                     "Par ignorado.",
#                     level_label,
#                 )

#                 continue

#             # Organiza os dados geograficamente.

#             u = u_item["values"][
#                 np.ix_(
#                     row_order,
#                     col_order,
#                 )
#             ]

#             v = v_item["values"][
#                 np.ix_(
#                     row_order,
#                     col_order,
#                 )
#             ]

#             # Calcula velocidade e direção meteorológica.
#             speed, direction = wind_speed_direction(u, v)

#             # Organização dos diretórios.

#             date_dir = (
#                 output_root
#                 / timestamp.strftime("%Y")
#                 / timestamp.strftime("%Y%m%d")
#             )

#             date_stamp = timestamp.strftime(
#                 "%Y%m%d%H"
#             )

#             prefix = "BAM_WIND"

#             speed_path = (
#                 date_dir
#                 / f"{prefix}_SPEED_{level_label}_{date_stamp}.tif"
#             )

#             direction_path = (
#                 date_dir
#                 / f"{prefix}_DIRECTION_{level_label}_{date_stamp}.tif"
#             )
#             u_path = date_dir / f"{prefix}_U_{level_label}_{date_stamp}.tif"
#             v_path = date_dir / f"{prefix}_V_{level_label}_{date_stamp}.tif"

#             # Verifica todos os destinos antes de iniciar a gravação.
#             output_paths = (u_path, v_path, speed_path, direction_path)
#             if not overwrite:
#                 for path in output_paths:

#                     if path.exists():

#                         raise FileExistsError(
#                             f"Arquivo já existe: {path}\n"
#                             "Utilize --overwrite para substituir."
#                         )

#             # Componentes vetoriais U/V em m/s. São os dados preferenciais
#             # para construir as setas no Leaflet (U=leste/oeste; V=norte/sul).
#             write_geotiff(
#                 output_path=u_path, data=u, transform=transform,
#                 description=f"BAM wind component U {level_label}",
#                 units="m s-1", timestamp=timestamp, level_label=level_label,
#                 projwin=projwin,
#             )
#             write_geotiff(
#                 output_path=v_path, data=v, transform=transform,
#                 description=f"BAM wind component V {level_label}",
#                 units="m s-1", timestamp=timestamp, level_label=level_label,
#                 projwin=projwin,
#             )

#             # Grava velocidade.

#             write_geotiff(
#                 output_path=speed_path,

#                 data=speed,

#                 transform=transform,

#                 description=f"BAM wind speed {level_label}",

#                 units="m s-1",

#                 timestamp=timestamp,

#                 level_label=level_label,
#                 projwin=projwin,
#             )

#             # Grava direção.

#             write_geotiff(
#                 output_path=direction_path,

#                 data=direction,

#                 transform=transform,

#                 description=f"BAM wind direction {level_label}",

#                 units="degree",

#                 timestamp=timestamp,

#                 level_label=level_label,
#                 projwin=projwin,
#             )

#             generated.extend(output_paths)

#             for output_path in output_paths:
#                 LOGGER.info("Gerado: %s", output_path)

#     if not generated:

#         raise RuntimeError(
#             "Nenhum GeoTIFF foi gerado.\n"
#             "Confira se os campos U/V e os níveis solicitados "
#             "existem no GRIB."
#         )

#     return generated


# # ============================================================
# # ARGUMENTOS DE LINHA DE COMANDO
# # ============================================================

# def parse_args():

#     parser = argparse.ArgumentParser(
#         description=(
#             "Processa vento do modelo BAM/CPTEC-INPE "
#             "e gera GeoTIFFs."
#         )
#     )

#     parser.add_argument(
#         "grib",
#         type=Path,
#         help="Arquivo GRIB do BAM.",
#     )

#     parser.add_argument(
#         "--output-dir",
#         type=Path,

#         default=Path(
#             "/home/jurandir/cipc_data/BAM/WIND"
#         ),

#         help=(
#             "Diretório raiz de saída. "
#             "Padrão: /home/jurandir/cipc_data/BAM/WIND"
#         ),
#     )

#     parser.add_argument(
#         "--projwin",
#         nargs=4,
#         type=float,
#         metavar=("WEST", "NORTH", "EAST", "SOUTH"),
#         default=(-85.0, 15.0, -30.0, -60.0),
#         help=(
#             "Recorte geográfico WEST NORTH EAST SOUTH. "
#             "Padrão: -85 15 -30 -60 (América do Sul)."
#         ),
#     )
#     parser.add_argument(
#         "--no-crop",
#         action="store_true",
#         help="Desativa o recorte e grava a grade completa do BAM.",
#     )

#     parser.add_argument(
#         "--overwrite",
#         action="store_true",

#         help="Sobrescreve GeoTIFFs existentes.",
#     )

#     parser.add_argument(
#         "--verbose",
#         action="store_true",

#         help="Exibe mensagens detalhadas.",
#     )

#     return parser.parse_args()


# # ============================================================
# # MAIN
# # ============================================================

# def main():

#     args = parse_args()

#     logging.basicConfig(
#         level=(
#             logging.DEBUG
#             if args.verbose
#             else logging.INFO
#         ),

#         format=(
#             "%(asctime)s | %(levelname)s | %(message)s"
#         ),

#         datefmt="%Y-%m-%d %H:%M:%S",
#     )

#     grib_path = args.grib.expanduser().resolve()

#     output_dir = args.output_dir.expanduser().resolve()

#     if not grib_path.is_file():

#         LOGGER.error(
#             "Arquivo GRIB não encontrado: %s",
#             grib_path,
#         )

#         return 1

#     west, north, east, south = args.projwin
#     if not args.no_crop and not (west < east and south < north):
#         LOGGER.error(
#             "--projwin inválido. Use WEST NORTH EAST SOUTH, com "
#             "WEST < EAST e SOUTH < NORTH."
#         )
#         return 2

#     projwin = None if args.no_crop else tuple(args.projwin)

#     try:

#         generated = process_grib(
#             grib_path=grib_path,
#             output_root=output_dir,
#             overwrite=args.overwrite,
#             projwin=projwin,
#         )

#     except Exception as exc:

#         LOGGER.exception(
#             "Falha no processamento: %s",
#             exc,
#         )

#         return 1

#     LOGGER.info(
#         "Processamento concluído."
#     )

#     LOGGER.info(
#         "Total de GeoTIFFs gerados: %d",
#         len(generated),
#     )

#     LOGGER.info(
#         "Diretório de saída: %s",
#         output_dir,
#     )

#     return 0


# if __name__ == "__main__":

#     sys.exit(main())













# ## VERSÃO COM RECORTE

# #!/usr/bin/env python3
# """
# Processa vento do modelo BAM/CPTEC-INPE a partir de arquivo GRIB.

# Gera GeoTIFFs de:
#     - velocidade do vento (m/s)
#     - direção meteorológica do vento (graus)

# Níveis:
#     - superfície: uves / vves
#     - 1000 hPa:    uvel / vvel
#     - 850 hPa:     uvel / vvel
#     - 500 hPa:     uvel / vvel
#     - 200 hPa:     uvel / vvel

# IMPORTANTE:
#     A rotina NÃO utiliza geoiterator do ecCodes.
#     Também NÃO solicita arrays de latitudes e longitudes.

#     A grade é reconstruída utilizando:
#         Ni
#         Nj
#         latitudeOfFirstGridPointInDegrees
#         longitudeOfFirstGridPointInDegrees
#         latitudeOfLastGridPointInDegrees
#         longitudeOfLastGridPointInDegrees
#         iDirectionIncrementInDegrees
#         jDirectionIncrementInDegrees
#         iScansNegatively
#         jScansPositively
#         jPointsAreConsecutive
#         alternativeRowScanning

# Dependências:
#     pip install numpy rasterio affine eccodes

# Exemplo:
#     python process_bam_wind.py arquivo.grb

#     python process_bam_wind.py arquivo.grb \
#         --output-dir /home/jurandir/cipc_data/BAM/WIND

#     python process_bam_wind.py arquivo.grb --overwrite --verbose
# """

# from __future__ import annotations

# import argparse
# import logging
# import sys

# from datetime import datetime
# from pathlib import Path

# import numpy as np
# import rasterio

# from rasterio.windows import (
#     from_bounds,
#     Window,
#     transform as window_transform,
# )

# from affine import Affine

# from eccodes import (
#     codes_get,
#     codes_get_values,
#     codes_grib_new_from_file,
#     codes_release,
# )


# LOGGER = logging.getLogger("process_bam_wind")


# # ============================================================
# # CONFIGURAÇÃO
# # ============================================================

# PRESSURE_LEVELS = (1000, 850, 500, 200)


# WIND_FIELDS = {
#     ("surface", 0): ("uves", "vves", "SURFACE"),

#     **{
#         ("isobaricInhPa", level): (
#             "uvel",
#             "vvel",
#             f"{level}hPa",
#         )
#         for level in PRESSURE_LEVELS
#     },
# }


# NODATA = -9999.0


# # ============================================================
# # LEITURA DE CHAVES GRIB
# # ============================================================

# def _get_optional(gid, key, default=None):
#     """
#     Obtém uma chave GRIB.

#     Retorna default quando a chave não existe.
#     """

#     try:
#         return codes_get(gid, key)

#     except Exception:
#         return default


# def _get_int(gid, key, default=0):
#     """
#     Obtém uma chave GRIB como inteiro.
#     """

#     value = _get_optional(gid, key, default)

#     try:
#         return int(value)

#     except (TypeError, ValueError):
#         return int(default)


# def _get_float(gid, key, default=None):
#     """
#     Obtém uma chave GRIB como float.
#     """

#     value = _get_optional(gid, key, default)

#     try:
#         return float(value)

#     except (TypeError, ValueError):
#         return default


# # ============================================================
# # DATA E HORA
# # ============================================================

# def _message_datetime(gid):
#     """
#     Retorna a data/hora de validade do campo GRIB.
#     """

#     date = _get_optional(gid, "validityDate")
#     time = _get_optional(gid, "validityTime")

#     if date is not None and time is not None:

#         try:
#             return datetime.strptime(
#                 f"{int(date):08d}{int(time):04d}",
#                 "%Y%m%d%H%M",
#             )

#         except ValueError:
#             pass

#     date = _get_optional(gid, "dataDate")
#     time = _get_optional(gid, "dataTime")

#     if date is not None and time is not None:

#         try:
#             return datetime.strptime(
#                 f"{int(date):08d}{int(time):04d}",
#                 "%Y%m%d%H%M",
#             )

#         except ValueError:
#             pass

#     return None


# def _message_key(gid):
#     """
#     Identifica um campo GRIB pelo nível e horário.

#     Permite associar corretamente os componentes U e V.
#     """

#     return (
#         _get_optional(gid, "typeOfLevel"),

#         _get_int(gid, "level"),

#         _get_int(gid, "dataDate"),

#         _get_int(gid, "dataTime"),

#         _get_int(gid, "validityDate"),

#         _get_int(gid, "validityTime"),

#         _get_int(gid, "step"),

#         str(_get_optional(gid, "stepType", "")),
#     )


# # ============================================================
# # RECONSTRUÇÃO DA GRADE
# # ============================================================

# def _longitude_increment(first_lon, last_lon, ni):
#     """
#     Determina o incremento longitudinal.

#     Considera também a possibilidade de cruzamento do meridiano
#     de 180 graus.
#     """

#     if ni < 2:
#         raise ValueError("Ni precisa ser maior ou igual a 2.")

#     difference = last_lon - first_lon

#     if difference > 180:
#         difference -= 360

#     elif difference < -180:
#         difference += 360

#     return abs(difference) / (ni - 1)


# def _build_grid(gid):
#     """
#     Reconstrói a grade regular do GRIB sem utilizar geoiterator.

#     Retorna:
#         ni
#         nj
#         latitudes
#         longitudes
#         flags de varredura
#     """

#     ni = _get_int(gid, "Ni")
#     nj = _get_int(gid, "Nj")

#     if ni <= 1 or nj <= 1:
#         raise ValueError(
#             f"Dimensões de grade inválidas: Ni={ni}, Nj={nj}"
#         )

#     first_lat = _get_float(
#         gid,
#         "latitudeOfFirstGridPointInDegrees",
#     )

#     first_lon = _get_float(
#         gid,
#         "longitudeOfFirstGridPointInDegrees",
#     )

#     last_lat = _get_float(
#         gid,
#         "latitudeOfLastGridPointInDegrees",
#     )

#     last_lon = _get_float(
#         gid,
#         "longitudeOfLastGridPointInDegrees",
#     )

#     if None in (first_lat, first_lon, last_lat, last_lon):
#         raise ValueError(
#             "Não foi possível obter as coordenadas dos extremos da grade."
#         )

#     # Incrementos informados pelo GRIB.

#     di = _get_float(
#         gid,
#         "iDirectionIncrementInDegrees",
#     )

#     dj = _get_float(
#         gid,
#         "jDirectionIncrementInDegrees",
#     )

#     # Caso o GRIB não informe os incrementos, calcula pelos extremos.

#     if di is None or di <= 0:
#         di = _longitude_increment(
#             first_lon,
#             last_lon,
#             ni,
#         )

#     if dj is None or dj <= 0:
#         dj = abs(last_lat - first_lat) / (nj - 1)

#     if di <= 0 or dj <= 0:
#         raise ValueError(
#             f"Incrementos inválidos: di={di}, dj={dj}"
#         )

#     # Flags de varredura.

#     i_scans_negatively = bool(
#         _get_int(gid, "iScansNegatively", 0)
#     )

#     j_scans_positively = bool(
#         _get_int(gid, "jScansPositively", 0)
#     )

#     j_points_consecutive = bool(
#         _get_int(gid, "jPointsAreConsecutive", 0)
#     )

#     alternative_row_scanning = bool(
#         _get_int(gid, "alternativeRowScanning", 0)
#     )

#     # Reconstrução dos eixos.

#     sign_i = -1.0 if i_scans_negatively else 1.0

#     sign_j = 1.0 if j_scans_positively else -1.0

#     longitude_axis = (
#         first_lon
#         + sign_i * np.arange(ni) * di
#     )

#     # latitude_axis = (
#     #     first_lat
#     #     + sign_j * np.arange(nj) * dj
#     # )

#     latitude_axis = (
#         first_lat
#         + np.arange(nj, dtype=np.float64) * dj
#     )    

#     # Verificação dos extremos.
#     # A longitude é comparada considerando a periodicidade de 360 graus.

#     calculated_last_lon = longitude_axis[-1]

#     longitude_difference = (
#         calculated_last_lon - last_lon + 180.0
#     ) % 360.0 - 180.0

#     if abs(longitude_difference) > max(0.01, di * 0.05):

#         LOGGER.warning(
#             "Longitude final reconstruída difere da informada: "
#             "%.6f versus %.6f.",
#             calculated_last_lon,
#             last_lon,
#         )

#     if not np.isclose(
#         latitude_axis[-1],
#         last_lat,
#         atol=max(0.01, dj * 0.05),
#     ):

#         LOGGER.warning(
#             "Latitude final reconstruída difere da informada: "
#             "%.6f versus %.6f.",
#             latitude_axis[-1],
#             last_lat,
#         )

#     return {
#         "ni": ni,
#         "nj": nj,

#         "latitude_axis": latitude_axis,
#         "longitude_axis": longitude_axis,

#         "di": float(di),
#         "dj": float(dj),

#         "i_scans_negatively": i_scans_negatively,
#         "j_scans_positively": j_scans_positively,

#         "j_points_consecutive": j_points_consecutive,
#         "alternative_row_scanning": alternative_row_scanning,
#     }


# def _values_to_matrix(values, grid):
#     """
#     Converte os valores GRIB para matriz bidimensional.

#     Considera:
#         - varredura i ou j;
#         - pontos consecutivos em i ou j;
#         - varredura alternada.

#     A matriz resultante mantém a ordem dos eixos reconstruídos
#     em _build_grid().
#     """

#     ni = grid["ni"]
#     nj = grid["nj"]

#     values = np.asarray(
#         values,
#         dtype=np.float32,
#     )

#     if values.size != ni * nj:

#         raise ValueError(
#             f"Quantidade de valores incompatível: "
#             f"{values.size}; esperado {ni * nj}."
#         )

#     if grid["j_points_consecutive"]:

#         # O índice j varia mais rapidamente.
#         matrix = values.reshape(ni, nj).T.copy()

#         if grid["alternative_row_scanning"]:

#             # Em colunas alternadas, a ordem de j é invertida.
#             matrix[:, 1::2] = matrix[::-1, 1::2]

#     else:

#         # O índice i varia mais rapidamente.
#         matrix = values.reshape(nj, ni).copy()

#         if grid["alternative_row_scanning"]:

#             # Em linhas alternadas, a ordem de i é invertida.
#             matrix[1::2, :] = matrix[1::2, ::-1]

#     return matrix


# def _prepare_grid(grid):
#     """
#     Organiza a grade para o GeoTIFF:

#         - norte para sul;
#         - oeste para leste;
#         - longitude entre -180 e 180.

#     Retorna:
#         row_order
#         col_order
#         transform
#         dx
#         dy
#     """

#     latitudes = grid["latitude_axis"]

#     longitudes = grid["longitude_axis"]

#     # Normaliza longitudes para -180 ... 180.

#     longitudes = (
#         (longitudes + 180.0) % 360.0
#     ) - 180.0

#     # Ordenação geográfica.

#     row_order = np.argsort(latitudes)[::-1]

#     col_order = np.argsort(longitudes)

#     sorted_lats = latitudes[row_order]

#     sorted_lons = longitudes[col_order]

#     # Resolução.

#     dx_values = np.diff(sorted_lons)

#     dy_values = np.diff(sorted_lats)

#     dx = float(np.median(dx_values))

#     dy = float(abs(np.median(dy_values)))

#     if dx <= 0 or dy <= 0:

#         raise ValueError(
#             "Não foi possível determinar a resolução da grade."
#         )

#     # Verifica regularidade.

#     if not np.allclose(
#         dx_values,
#         dx,
#         atol=1e-4,
#     ):

#         raise ValueError(
#             "A grade não apresenta espaçamento longitudinal regular."
#         )

#     if not np.allclose(
#         np.abs(dy_values),
#         dy,
#         atol=1e-4,
#     ):

#         raise ValueError(
#             "A grade não apresenta espaçamento latitudinal regular."
#         )

#     # Coordenadas representam o centro dos pixels.

#     west = float(sorted_lons[0] - dx / 2.0)

#     north = float(sorted_lats[0] + dy / 2.0)

#     transform = (
#         Affine.translation(west, north)
#         * Affine.scale(dx, -dy)
#     )

#     return (
#         row_order,
#         col_order,
#         transform,
#         dx,
#         dy,
#     )


# # ============================================================
# # LEITURA DOS CAMPOS DE VENTO
# # ============================================================

# def read_wind_messages(grib_path: Path):
#     """
#     Lê os campos de vento necessários.

#     A leitura dos valores é feita exclusivamente com:

#         codes_get_values(gid)

#     Não são solicitadas latitudes ou longitudes ao ecCodes.
#     """

#     fields = {}

#     grid_info = None

#     with grib_path.open("rb") as grib_file:

#         message_count = 0

#         while True:

#             gid = codes_grib_new_from_file(grib_file)

#             if gid is None:
#                 break

#             message_count += 1

#             try:

#                 short_name = str(
#                     _get_optional(
#                         gid,
#                         "shortName",
#                         "",
#                     )
#                 ).lower()

#                 type_level = _get_optional(
#                     gid,
#                     "typeOfLevel",
#                 )

#                 level = _get_int(
#                     gid,
#                     "level",
#                 )

#                 # Verifica se o campo é necessário.

#                 wanted = None

#                 for (
#                     wanted_type,
#                     wanted_level,
#                 ), names in WIND_FIELDS.items():

#                     if (
#                         type_level == wanted_type
#                         and level == wanted_level
#                         and short_name in names[:2]
#                     ):

#                         wanted = (
#                             wanted_type,
#                             wanted_level,
#                             short_name,
#                         )

#                         break

#                 if wanted is None:
#                     continue

#                 LOGGER.debug(
#                     "Campo encontrado: %s | %s | nível %s",
#                     short_name,
#                     type_level,
#                     level,
#                 )

#                 # Valores GRIB.

#                 values = codes_get_values(gid)

#                 values = np.asarray(
#                     values,
#                     dtype=np.float32,
#                 )

#                 # Reconstrução da grade.

#                 current_grid = _build_grid(gid)

#                 if grid_info is None:

#                     grid_info = current_grid

#                 else:

#                     if (
#                         current_grid["ni"] != grid_info["ni"]
#                         or current_grid["nj"] != grid_info["nj"]
#                     ):

#                         raise ValueError(
#                             "Os campos possuem dimensões de grade diferentes."
#                         )

#                     if not np.allclose(
#                         current_grid["latitude_axis"],
#                         grid_info["latitude_axis"],
#                         atol=1e-6,
#                     ):

#                         raise ValueError(
#                             "As latitudes diferem entre os campos GRIB."
#                         )

#                     lon_diff = (
#                         current_grid["longitude_axis"]
#                         - grid_info["longitude_axis"]
#                         + 180.0
#                     ) % 360.0 - 180.0

#                     if not np.allclose(
#                         lon_diff,
#                         0.0,
#                         atol=1e-6,
#                     ):

#                         raise ValueError(
#                             "As longitudes diferem entre os campos GRIB."
#                         )

#                 # Converte a sequência GRIB para matriz.

#                 matrix = _values_to_matrix(
#                     values,
#                     current_grid,
#                 )

#                 key = _message_key(gid)

#                 fields[
#                     (
#                         wanted[0],
#                         wanted[1],
#                         short_name,
#                         key,
#                     )
#                 ] = {
#                     "values": matrix,

#                     "datetime": _message_datetime(gid),

#                     "units": _get_optional(
#                         gid,
#                         "units",
#                         "",
#                     ),
#                 }

#             finally:

#                 codes_release(gid)

#     LOGGER.info(
#         "Mensagens GRIB examinadas: %d",
#         message_count,
#     )

#     if not fields:

#         raise RuntimeError(
#             "Nenhum campo de vento esperado foi encontrado no GRIB.\n"
#             "Verifique se o arquivo contém uves/vves e uvel/vvel."
#         )

#     return fields, grid_info


# # ============================================================
# # CÁLCULO DE VELOCIDADE E DIREÇÃO
# # ============================================================

# def wind_speed_direction(u, v):
#     """
#     Calcula velocidade e direção meteorológica do vento.

#     U:
#         Componente zonal.
#         Positivo para leste.

#     V:
#         Componente meridional.
#         Positivo para norte.

#     Direção:
#         Direção meteorológica, isto é, de onde o vento vem.

#     Exemplos:
#         0°   = vento vindo do norte
#         90°  = vento vindo do leste
#         180° = vento vindo do sul
#         270° = vento vindo do oeste
#     """

#     u = np.asarray(u, dtype=np.float32)

#     v = np.asarray(v, dtype=np.float32)

#     invalid = (
#         ~np.isfinite(u)
#         | ~np.isfinite(v)
#         | (np.abs(u) > 1.0e10)
#         | (np.abs(v) > 1.0e10)
#     )

#     # Velocidade.

#     speed = np.hypot(
#         u,
#         v,
#     ).astype(np.float32)

#     # Direção meteorológica.

#     direction = (
#         270.0 - np.degrees(
#             np.arctan2(v, u)
#         )
#     ) % 360.0

#     direction = direction.astype(np.float32)

#     speed[invalid] = np.nan

#     direction[invalid] = np.nan

#     return speed, direction


# # ============================================================
# # GRAVAÇÃO DOS GEOTIFFS
# # ============================================================

# def write_geotiff(
#     output_path: Path,
#     data: np.ndarray,
#     transform: Affine,
#     description: str,
#     units: str,
#     timestamp: datetime,
#     level_label: str,
#     projwin: tuple,
# ):    
#     """
#     Grava GeoTIFF float32 em EPSG:4326.
#     """

#     output_path.parent.mkdir(
#         parents=True,
#         exist_ok=True,
#     )

#     """
#     Grava GeoTIFF float32 em EPSG:4326,
#     aplicando o recorte geográfico informado.
#     """

#     west, north, east, south = projwin

#     # Calcula a janela correspondente ao recorte.

#     window = from_bounds(
#         west,
#         south,
#         east,
#         north,
#         transform,
#     )    

#     window = window.round_offsets().round_lengths()

#     # Limita a janela à extensão original do raster.
#     full_window = Window(
#         col_off=0,
#         row_off=0,
#         width=data.shape[1],
#         height=data.shape[0],
#     )

#     try:
#         window = window.intersection(full_window)

#     except Exception as exc:
#         raise ValueError(
#             f"O recorte {projwin} não intercepta o raster."
#         ) from exc

#     if window.width <= 0 or window.height <= 0:
#         raise ValueError(
#             f"Recorte sem pixels válidos: {projwin}"
#         )

#     # Índices da janela.
#     row_start = int(window.row_off)
#     col_start = int(window.col_off)

#     row_end = row_start + int(window.height)
#     col_end = col_start + int(window.width)

#     # Aplica o recorte aos dados.
#     data = data[
#         row_start:row_end,
#         col_start:col_end,
#     ]

#     # Atualiza a transformação geográfica.
#     transform = window_transform(
#         window,
#         transform,
#     )

#     LOGGER.info(
#         "Recorte aplicado: W=%.4f N=%.4f E=%.4f S=%.4f",
#         west,
#         north,
#         east,
#         south,
#     )

#     LOGGER.info(
#         "Dimensões após recorte: %d colunas x %d linhas",
#         data.shape[1],
#         data.shape[0],
#     )

#     output = np.where(
#         np.isfinite(data),
#         data,
#         NODATA,
#     ).astype(np.float32)

#     profile = {
#         "driver": "GTiff",

#         "height": output.shape[0],

#         "width": output.shape[1],

#         "count": 1,

#         "dtype": "float32",

#         "crs": "EPSG:4326",

#         "transform": transform,

#         "nodata": NODATA,

#         "compress": "deflate",

#         "predictor": 3,

#         "tiled": True,

#         "BIGTIFF": "IF_SAFER",
#     }

#     with rasterio.open(
#         output_path,
#         "w",
#         **profile,
#     ) as dst:

#         dst.write(
#             output,
#             1,
#         )

#         dst.set_band_description(
#             1,
#             description,
#         )

#         dst.update_tags(
#             product="BAM",

#             variable=description,

#             units=units,

#             level=level_label,

#             valid_datetime=timestamp.strftime(
#                 "%Y-%m-%d %H:%M:%S"
#             ),

#             direction_convention=(
#                 "Meteorological: direction from which wind blows"
#                 if "DIRECTION" in description.upper()
#                 else ""
#             ),

#             source="CPTEC/INPE BAM",
#         )


# # ============================================================
# # PROCESSAMENTO DO GRIB
# # ============================================================

# def process_grib(
#     grib_path: Path,
#     output_root: Path,
#     overwrite=False,
#     projwin=(-85.0, 15.0, -30.0, -60.0),
# ):
    
#     """
#     Processa os campos U/V e gera os GeoTIFFs.

#     Para cada nível:
#         - velocidade;
#         - direção.

#     Saída organizada por ano e data.
#     """

#     LOGGER.info(
#         "Lendo arquivo GRIB: %s",
#         grib_path,
#     )

#     fields, grid_info = read_wind_messages(
#         grib_path,
#     )

#     (
#         row_order,
#         col_order,
#         transform,
#         dx,
#         dy,
#     ) = _prepare_grid(
#         grid_info,
#     )

#     LOGGER.info(
#         "Grade reconstruída: %d colunas x %d linhas",
#         grid_info["ni"],
#         grid_info["nj"],
#     )

#     LOGGER.info(
#         "Resolução aproximada: %.5f° x %.5f°",
#         dx,
#         dy,
#     )

#     LOGGER.info(
#         "Campos de vento encontrados: %d",
#         len(fields),
#     )

#     generated = []

#     # Percorre superfície e níveis de pressão.

#     for (
#         type_level,
#         level,
#     ), (
#         u_name,
#         v_name,
#         level_label,
#     ) in WIND_FIELDS.items():

#         LOGGER.info(
#             "Processando nível: %s",
#             level_label,
#         )

#         # Localiza componente U.

#         u_candidates = {
#             key: value

#             for (
#                 t,
#                 lev,
#                 short,
#                 key,
#             ), value in fields.items()

#             if (
#                 t == type_level
#                 and lev == level
#                 and short == u_name
#             )
#         }

#         # Localiza componente V.

#         v_candidates = {
#             key: value

#             for (
#                 t,
#                 lev,
#                 short,
#                 key,
#             ), value in fields.items()

#             if (
#                 t == type_level
#                 and lev == level
#                 and short == v_name
#             )
#         }

#         # Associação temporal entre U e V.

#         common_keys = sorted(
#             set(u_candidates) & set(v_candidates)
#         )

#         if not common_keys:

#             LOGGER.warning(
#                 "Par %s/%s não encontrado para %s.",
#                 u_name,
#                 v_name,
#                 level_label,
#             )

#             continue

#         for key in common_keys:

#             u_item = u_candidates[key]

#             v_item = v_candidates[key]

#             timestamp = (
#                 u_item["datetime"]
#                 or v_item["datetime"]
#             )

#             if timestamp is None:

#                 LOGGER.warning(
#                     "Data/hora não identificada para %s. "
#                     "Par ignorado.",
#                     level_label,
#                 )

#                 continue

#             # Organiza os dados geograficamente.

#             u = u_item["values"][
#                 np.ix_(
#                     row_order,
#                     col_order,
#                 )
#             ]

#             v = v_item["values"][
#                 np.ix_(
#                     row_order,
#                     col_order,
#                 )
#             ]

#             # Calcula velocidade e direção.

#             speed, direction = wind_speed_direction(
#                 u,
#                 v,
#             )

#             # Organização dos diretórios.

#             date_dir = (
#                 output_root
#                 / timestamp.strftime("%Y")
#                 / timestamp.strftime("%Y%m%d")
#             )

#             date_stamp = timestamp.strftime(
#                 "%Y%m%d%H"
#             )

#             prefix = "BAM_WIND"

#             speed_path = (
#                 date_dir
#                 / f"{prefix}_SPEED_{level_label}_{date_stamp}.tif"
#             )

#             direction_path = (
#                 date_dir
#                 / f"{prefix}_DIRECTION_{level_label}_{date_stamp}.tif"
#             )

#             # Verifica arquivos existentes antes de gravar.

#             if not overwrite:

#                 for path in (
#                     speed_path,
#                     direction_path,
#                 ):

#                     if path.exists():

#                         raise FileExistsError(
#                             f"Arquivo já existe: {path}\n"
#                             "Utilize --overwrite para substituir."
#                         )

#             # Grava velocidade.
#             write_geotiff(
#                 output_path=speed_path,
#                 data=speed,
#                 transform=transform,
#                 description=f"BAM wind speed {level_label}",
#                 units="m s-1",
#                 timestamp=timestamp,
#                 level_label=level_label,
#                 projwin=projwin,
#             )            

#             # Grava direção.
#             write_geotiff(
#                 output_path=direction_path,
#                 data=direction,
#                 transform=transform,
#                 description=f"BAM wind direction {level_label}",
#                 units="degree",
#                 timestamp=timestamp,
#                 level_label=level_label,
#                 projwin=projwin,
#             )

#             generated.extend(
#                 [
#                     speed_path,
#                     direction_path,
#                 ]
#             )

#             LOGGER.info(
#                 "Gerado: %s",
#                 speed_path,
#             )

#             LOGGER.info(
#                 "Gerado: %s",
#                 direction_path,
#             )

#     if not generated:

#         raise RuntimeError(
#             "Nenhum GeoTIFF foi gerado.\n"
#             "Confira se os campos U/V e os níveis solicitados "
#             "existem no GRIB."
#         )

#     return generated


# # ============================================================
# # ARGUMENTOS DE LINHA DE COMANDO
# # ============================================================

# def parse_args():

#     parser = argparse.ArgumentParser(
#         description=(
#             "Processa vento do modelo BAM/CPTEC-INPE "
#             "e gera GeoTIFFs."
#         )
#     )

#     parser.add_argument(
#         "grib",
#         type=Path,
#         help="Arquivo GRIB do BAM.",
#     )

#     parser.add_argument(
#         "--output-dir",
#         type=Path,

#         default=Path(
#             "/home/jurandir/cipc_data/BAM/WIND"
#         ),

#         help=(
#             "Diretório raiz de saída. "
#             "Padrão: /home/jurandir/cipc_data/BAM/WIND"
#         ),
#     )

#     parser.add_argument(
#         "--overwrite",
#         action="store_true",

#         help="Sobrescreve GeoTIFFs existentes.",
#     )

#     parser.add_argument(
#         "--verbose",
#         action="store_true",

#         help="Exibe mensagens detalhadas.",
#     )

#     parser.add_argument(
#         "--projwin",
#         nargs=4,
#         type=float,
#         metavar=("WEST", "NORTH", "EAST", "SOUTH"),
#         default=(-85.0, 15.0, -30.0, -60.0),
#         help=(
#             "Extensão geográfica do recorte: "
#             "WEST NORTH EAST SOUTH. "
#             "Padrão: -85 15 -30 -60 (América do Sul)."
#         ),
#     )   

#     args = parser.parse_args()

#     west, north, east, south = args.projwin

#     if west >= east:
#         parser.error("WEST deve ser menor que EAST.")

#     if south >= north:
#         parser.error("SOUTH deve ser menor que NORTH.")

#     return args 

#     return parser.parse_args()


# # ============================================================
# # MAIN
# # ============================================================

# def main():

#     args = parse_args()

#     logging.basicConfig(
#         level=(
#             logging.DEBUG
#             if args.verbose
#             else logging.INFO
#         ),

#         format=(
#             "%(asctime)s | %(levelname)s | %(message)s"
#         ),

#         datefmt="%Y-%m-%d %H:%M:%S",
#     )

#     grib_path = args.grib.expanduser().resolve()

#     output_dir = args.output_dir.expanduser().resolve()

#     if not grib_path.is_file():

#         LOGGER.error(
#             "Arquivo GRIB não encontrado: %s",
#             grib_path,
#         )

#         return 1

#     try:

#         generated = process_grib(
#             grib_path=grib_path,
#             output_root=output_dir,
#             overwrite=args.overwrite,
#             projwin=tuple(args.projwin),
#         )


#     except Exception as exc:

#         LOGGER.exception(
#             "Falha no processamento: %s",
#             exc,
#         )

#         return 1

#     LOGGER.info(
#         "Processamento concluído."
#     )

#     LOGGER.info(
#         "Total de GeoTIFFs gerados: %d",
#         len(generated),
#     )

#     LOGGER.info(
#         "Diretório de saída: %s",
#         output_dir,
#     )

#     return 0


# if __name__ == "__main__":

#     sys.exit(main())


