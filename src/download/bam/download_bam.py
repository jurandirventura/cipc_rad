#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Download de arquivos BAM/CPTEC (TQ0666L064).

Uso:
    python src/download/bam/download_bam.py 2026-11-17 2026-11-18

O servidor distribui campos globais em arquivos GRIB. A seleção de campos/níveis
nesta rotina é usada para conferir o inventário e gerar um relatório; ela NÃO
reduz o tamanho do GRIB baixado. O recorte espacial deve ser feito depois,
durante o processamento (por exemplo, com ecCodes/cfgrib/wgrib).
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, unquote

import requests

try:
    from src.config.settings import DATA_DIR
except ImportError:
    # Permite executar o script diretamente a partir da raiz do repositório.
    ROOT = Path(__file__).resolve().parents[3]
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from src.config.settings import DATA_DIR


BASE_URL_DEFAULT = (
    "https://dataserver.cptec.inpe.br/"
    "dataserver_modelos/bam/TQ0666L064/brutos/"
)
MODEL = "TQ0666L064"
DEFAULT_CYCLES = ("00", "06", "12", "18")
DEFAULT_FIELDS = ("U10M", "V10M", "UVES", "VVES", "UVEL", "VVEL")
DEFAULT_LEVELS = (925, 850, 700, 500, 300)

CONNECT_TIMEOUT = 30
READ_TIMEOUT = 180
CHUNK_SIZE = 1024 * 1024
MAX_RETRIES = 4
RETRY_WAIT = 8

# Arquivos que interessam para leitura do GRIB e identificação dos campos.
DATA_SUFFIXES = (".grb", ".grib", ".grb1", ".grb2")
AUX_SUFFIXES = (".inv", ".ctl")


class LinkParser(HTMLParser):
    """Extrai links de uma listagem HTML simples (Apache/nginx)."""

    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key.lower() == "href" and value:
                self.links.append(value)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Baixa arquivos GRIB do modelo BAM/CPTEC por intervalo de datas."
    )
    parser.add_argument("start_date", help="Data inicial (YYYY-MM-DD)")
    parser.add_argument("end_date", help="Data final (YYYY-MM-DD)")
    parser.add_argument(
        "--cycles",
        default="auto",
        help=(
            "Ciclos UTC separados por vírgula (ex.: 00,12). "
            "Padrão: auto, detecta os ciclos publicados no servidor."
        ),
    )
    parser.add_argument(
        "--base-url",
        default=BASE_URL_DEFAULT,
        help="URL-base da distribuição BAM (permite ajustar o endpoint).",
    )
    parser.add_argument(
        "--dest",
        default=None,
        help="Diretório-base de destino. Padrão: DATA_DIR/BAM.",
    )
    parser.add_argument(
        "--fields",
        default=",".join(DEFAULT_FIELDS),
        help="Campos a conferir no inventário, separados por vírgula.",
    )
    parser.add_argument(
        "--levels",
        default=",".join(map(str, DEFAULT_LEVELS)),
        help="Níveis de pressão (hPa) a conferir para UVEL/VVEL.",
    )
    parser.add_argument(
        "--no-aux",
        action="store_true",
        help="Não baixar arquivos .inv e .ctl.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Lista o que seria baixado, sem transferir arquivos.",
    )
    parser.add_argument(
        "--list-only",
        action="store_true",
        help="Apenas lista os arquivos encontrados no servidor.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=READ_TIMEOUT,
        help=f"Timeout de leitura em segundos (padrão: {READ_TIMEOUT}).",
    )
    return parser.parse_args()


def parse_date(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Data inválida: {value!r}. Use YYYY-MM-DD."
        ) from exc


def date_range(start: datetime, end: datetime):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def normalize_base_url(url: str) -> str:
    return url.rstrip("/") + "/"


def get_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "CIPC-RAD-BAM-downloader/1.0",
            "Accept": "*/*",
        }
    )
    return session


def list_directory(session: requests.Session, url: str, timeout: int):
    """Retorna (links, erro). A listagem precisa expor hrefs no HTML."""
    try:
        response = session.get(
            url, timeout=(CONNECT_TIMEOUT, timeout)
        )
        if response.status_code == 404:
            return [], "diretório não encontrado (HTTP 404)"
        response.raise_for_status()

        parser = LinkParser()
        parser.feed(response.text)
        links = []
        for href in parser.links:
            if href in ("../", "./", "/", ""):
                continue
            absolute = urljoin(url, href)
            # Não seguir links para outro domínio.
            if absolute.startswith(url):
                links.append(absolute)
        return links, None
    except requests.RequestException as exc:
        return [], str(exc)


def discover_cycles(session, day_url: str, requested_cycles: str, timeout: int):
    if requested_cycles.lower() != "auto":
        cycles = [item.strip() for item in requested_cycles.split(",") if item.strip()]
        invalid = [c for c in cycles if not re.fullmatch(r"\d{2}", c)]
        if invalid:
            raise ValueError(
                "Ciclos inválidos: " + ", ".join(invalid) + ". Use, por exemplo, 00,06,12,18."
            )
        return cycles, None

    links, error = list_directory(session, day_url, timeout)
    if error:
        return [], error

    found = []
    for link in links:
        name = unquote(link.rstrip("/").split("/")[-1])
        if re.fullmatch(r"\d{2}", name):
            found.append(name)

    # Mantém a ordem cronológica e remove duplicatas.
    found = sorted(set(found))
    return found, None


def is_relevant_file(url: str, include_aux: bool) -> bool:
    name = unquote(url.split("/")[-1]).lower()
    if not name or name.endswith("/"):
        return False
    if not name.startswith("gposnmc"):
        return False
    suffixes = DATA_SUFFIXES + (AUX_SUFFIXES if include_aux else ())
    return name.endswith(suffixes)


def discover_files(session, cycle_url: str, include_aux: bool, timeout: int):
    links, error = list_directory(session, cycle_url, timeout)
    if error:
        return [], error

    files = sorted(
        {url for url in links if is_relevant_file(url, include_aux)},
        key=lambda item: (
            0 if unquote(item).lower().endswith(DATA_SUFFIXES) else 1,
            item.lower(),
        ),
    )
    return files, None


def destination_for(root: Path, date: datetime, cycle: str) -> Path:
    return root / date.strftime("%Y") / date.strftime("%m") / date.strftime("%d") / cycle


def download_file(
    session: requests.Session,
    url: str,
    destination: Path,
    timeout: int,
    dry_run: bool = False,
):
    """Download com arquivo .part e retomada HTTP Range quando suportada."""
    filename = unquote(url.split("/")[-1])
    destination.mkdir(parents=True, exist_ok=True)
    final_path = destination / filename
    part_path = destination / (filename + ".part")

    if final_path.exists() and final_path.stat().st_size > 0:
        return "exists", final_path

    if dry_run:
        return "dry-run", final_path

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            offset = part_path.stat().st_size if part_path.exists() else 0
            headers = {}
            if offset:
                headers["Range"] = f"bytes={offset}-"

            with session.get(
                url,
                headers=headers,
                stream=True,
                timeout=(CONNECT_TIMEOUT, timeout),
            ) as response:
                # Se o servidor ignorar Range e responder 200, recomeça do zero.
                if offset and response.status_code == 206:
                    mode = "ab"
                elif response.status_code == 200:
                    mode = "wb"
                    offset = 0
                else:
                    response.raise_for_status()
                    raise requests.RequestException(
                        f"Resposta inesperada ao retomar: HTTP {response.status_code}"
                    )

                response.raise_for_status()
                expected_remaining = response.headers.get("Content-Length")
                expected_remaining = (
                    int(expected_remaining) if expected_remaining and expected_remaining.isdigit()
                    else None
                )
                received = 0

                with part_path.open(mode) as output:
                    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                        if chunk:
                            output.write(chunk)
                            received += len(chunk)

                if expected_remaining is not None and received != expected_remaining:
                    raise IOError(
                        f"Download incompleto: recebidos {received} de "
                        f"{expected_remaining} bytes nesta tentativa."
                    )

            if not part_path.exists() or part_path.stat().st_size == 0:
                raise IOError("O servidor retornou um arquivo vazio.")

            part_path.replace(final_path)
            return "downloaded", final_path

        except Exception as exc:
            last_error = exc
            print(f"      [ERRO] tentativa {attempt}/{MAX_RETRIES}: {exc}")
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_WAIT * attempt)

    print(f"      [FALHA] {filename}: {last_error}")
    return "failed", part_path if part_path.exists() else final_path


def make_inventory_report(inv_path: Path, report_path: Path, fields, levels):
    """Filtra inventário wgrib por campos e níveis de interesse."""
    if not inv_path.exists():
        return False, "inventário não encontrado"

    wanted = {field.lower() for field in fields}
    level_set = {int(level) for level in levels}
    matches = []

    try:
        lines = inv_path.read_text(errors="replace").splitlines()
    except OSError as exc:
        return False, str(exc)

    for line in lines:
        lower = line.lower()
        field_match = any(f":{field}:" in lower for field in wanted)
        if not field_match:
            continue

        # Campos de superfície (U10M/V10M/UVES/VVES) não têm nível de pressão.
        if any(f":{field}:" in lower for field in ("uvel", "vvel")):
            level_match = re.search(r":(\d+(?:\.\d+)?)\s*mb:", lower)
            if level_match and int(float(level_match.group(1))) not in level_set:
                continue
        matches.append(line)

    report_path.write_text(
        "# Inventário BAM: campos/níveis selecionados\n"
        f"# Campos solicitados: {', '.join(fields)}\n"
        f"# Níveis solicitados (hPa): {', '.join(map(str, levels))}\n"
        f"# Registros encontrados: {len(matches)}\n\n"
        + ("\n".join(matches) if matches else "Nenhum registro correspondente encontrado.")
        + "\n",
        encoding="utf-8",
    )
    return bool(matches), f"{len(matches)} registro(s) correspondente(s)"


def main():
    args = parse_args()

    start = parse_date(args.start_date)
    end = parse_date(args.end_date)
    if end < start:
        raise SystemExit("ERRO: a data final deve ser igual ou posterior à data inicial.")

    root = Path(args.dest).expanduser() if args.dest else Path(DATA_DIR) / "BAM"
    root.mkdir(parents=True, exist_ok=True)

    fields = [item.strip().upper() for item in args.fields.split(",") if item.strip()]
    try:
        levels = [int(item.strip()) for item in args.levels.split(",") if item.strip()]
    except ValueError:
        raise SystemExit("ERRO: --levels deve conter pressões em hPa, por exemplo 925,850,700.")

    base_url = normalize_base_url(args.base_url)
    session = get_session()

    totals = {"downloaded": 0, "exists": 0, "failed": 0, "dry-run": 0, "cycles": 0}
    print("\n========== DOWNLOAD BAM / CPTEC ==========")
    print(f"Modelo:       {MODEL}")
    print(f"Período:      {start:%Y-%m-%d} a {end:%Y-%m-%d}")
    print(f"Ciclos:       {args.cycles}")
    print(f"Campos:       {', '.join(fields)}")
    print(f"Níveis:       {', '.join(map(str, levels))} hPa")
    print(f"Destino:      {root}")
    print(f"Servidor:     {base_url}")
    print("===========================================\n")

    for day in date_range(start, end):
        day_path = day.strftime("%Y/%m/%d") + "/"
        day_url = urljoin(base_url, day_path)
        print(f"[DATA] {day:%Y-%m-%d}")

        cycles, cycle_error = discover_cycles(
            session, day_url, args.cycles, args.timeout
        )
        if cycle_error:
            print(f"   [AVISO] Não foi possível consultar ciclos: {cycle_error}")
            continue
        if not cycles:
            print("   [AVISO] Nenhum ciclo encontrado para esta data.")
            continue

        for cycle in cycles:
            cycle_url = urljoin(day_url, cycle + "/")
            print(f"   [CICLO {cycle}Z]")
            totals["cycles"] += 1

            files, file_error = discover_files(
                session, cycle_url, not args.no_aux, args.timeout
            )
            if file_error:
                print(f"      [AVISO] Não foi possível listar arquivos: {file_error}")
                continue
            if not files:
                print("      [AVISO] Nenhum arquivo GPOSNMC GRIB/auxiliar encontrado.")
                continue

            print(f"      {len(files)} arquivo(s) encontrado(s).")
            if args.list_only:
                for url in files:
                    print("      " + unquote(url.split("/")[-1]))
                continue

            target_dir = destination_for(root, day, cycle)
            downloaded_inv = []

            for url in files:
                name = unquote(url.split("/")[-1])
                print(f"      [ARQ] {name}")
                status, local_path = download_file(
                    session,
                    url,
                    target_dir,
                    args.timeout,
                    dry_run=args.dry_run,
                )
                totals[status] += 1
                if status == "downloaded":
                    print(f"         [OK] salvo em {local_path}")
                elif status == "exists":
                    print(f"         [OK] já existe: {local_path}")
                elif status == "dry-run":
                    print(f"         [SIMULAÇÃO] {url}")
                elif status == "failed":
                    print(f"         [ERRO] arquivo não concluído: {local_path}")

                if name.lower().endswith(".inv") and status in ("downloaded", "exists"):
                    downloaded_inv.append(local_path)

            # Gera relatório após o inventário estar disponível.
            if not args.dry_run and not args.no_aux:
                inv_candidates = list(target_dir.glob("*.inv"))
                for inv_path in inv_candidates:
                    report_path = target_dir / (inv_path.stem + "_vento_selecionado.txt")
                    ok, message = make_inventory_report(
                        inv_path, report_path, fields, levels
                    )
                    print(f"      [INV] {inv_path.name}: {message}")
                    print(f"      [INV] relatório: {report_path.name}")

    print("\n=============== RESUMO ===================")
    print(f"Ciclos examinados: {totals['cycles']}")
    print(f"Baixados:          {totals['downloaded']}")
    print(f"Já existentes:     {totals['exists']}")
    print(f"Falhas:            {totals['failed']}")
    if args.dry_run:
        print(f"Simulados:         {totals['dry-run']}")
    print("===========================================\n")

    if totals["failed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
