#!/usr/bin/env python3
"""
Monitor diario de Subastas Judiciales Electrónicas (SCBA)
https://subastas.scba.gov.ar/

Extrae las subastas publicadas y en curso, detecta artículos nuevos usando SQLite,
entra a cada ficha para obtener:
- Título, Código, Rubro y Descripción
- Hasta 2 imágenes del bien
- Resumen de la Parte Judicial (Carátula/Autos, Expediente, Juzgado, Depto. Judicial, Martillero)
- Resumen de Fechas y Montos (Valor Base, Tramo, Depósito en garantía, Seña, Comisión, Inscripción, Inicio, Cierre, Exhibición)
Y envía un reporte HTML por Gmail (o un aviso corto si no hubo novedades).
"""

import argparse
import html as html_lib
import json
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_URL = "https://subastas.scba.gov.ar"
PROJECT_DIR = Path(__file__).resolve().parent
DB_PATH = PROJECT_DIR / "subastas_scba.db"
ENV_PATH = PROJECT_DIR / ".env"
LOG_PATH = PROJECT_DIR / "subastas_monitor.log"

# Zonas prioritarias solicitadas:
# Nivel 1: Chivilcoy, Chacabuco, Las Flores, Bolívar (y localidades de esos partidos)
PRIORITY_ZONES_DIRECT = [
    "chivilcoy",
    "chacabuco",
    "las flores",
    "bolivar",
    "san carlos de bolivar",
    "moquehua",
    "gorostiaga",
    "rawson",
    "o'higgins",
    "ohiggins",
    "castilla",
    "pirovano",
    "urdampilleta",
    "pardo",
    "rosas",
]

# Nivel 2: Ciudades y partidos cercanos a Chivilcoy, Chacabuco, Las Flores y Bolívar
PRIORITY_ZONES_NEARBY = [
    "alberti",
    "bragado",
    "suipacha",
    "mercedes",
    "25 de mayo",
    "veinticinco de mayo",
    "saladillo",
    "roque perez",
    "9 de julio",
    "nueve de julio",
    "junin",
    "salto",
    "carmen de areco",
    "rojas",
    "rauch",
    "azul",
    "tapalque",
    "general alvear",
    "general belgrano",
    "monte",
    "san miguel del monte",
    "cachari",
    "olavarria",
    "daireaux",
    "henderson",
    "hipolito yrigoyen",
    "pehuajo",
    "carlos casares",
    "lobos",
    "navarro",
    "lujan",
    "san andres de giles",
]


def normalize_for_match(text: str) -> str:
    """Quita tildes y pasa a minúsculas para comparar localidades sin errores."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", without_accents).lower().strip()


def evaluate_zone_priority(item: Dict[str, Any]) -> Tuple[int, str, str]:
    """
    Evalúa si el artículo pertenece o está cerca de las zonas prioritarias
    (Chivilcoy, Chacabuco, Las Flores, Bolívar).
    Retorna: (nivel_prioridad, etiqueta_badge, ciudad_detectada)
      - 1: Zona prioritaria directa
      - 2: Zona cercana
      - 3: Resto de la provincia
    """
    jud = item.get("judicial") or {}
    searchable_parts = [
        item.get("title", ""),
        item.get("short_title", ""),
        item.get("long_description", ""),
        jud.get("localidad", ""),
        jud.get("domicilio", ""),
        jud.get("departamento_judicial", ""),
        jud.get("juzgado", ""),
        jud.get("edicto_resumen", ""),
    ]
    haystack = normalize_for_match(" ".join(searchable_parts))
    # Evitar falsos positivos por nombres de calles/avenidas (ej. "calle Bolívar 2470" en Mar del Plata)
    haystack_clean = re.sub(
        r"\b(?:calle|av\.?|avenida|bv\.?|boulevard|diag\.?|diagonal|pje\.?|pasaje|esq\.?)\s+(?:de\s+)?(?:bolivar|chacabuco|chivilcoy|las flores|mercedes|azul|junin|salto|rojas|navarro|lobos|olavarria|rauch|alberti|bragado|suipacha|saladillo|pehuajo|lujan)\b",
        " ",
        haystack,
    )

    for zone in PRIORITY_ZONES_DIRECT:
        if re.search(rf"\b{re.escape(zone)}\b", haystack_clean):
            return (1, "ZONA PRIORITARIA", zone.title())

    for zone in PRIORITY_ZONES_NEARBY:
        if re.search(rf"\b{re.escape(zone)}\b", haystack_clean):
            return (2, "ZONA CERCANA", zone.title())

    return (3, "", "")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("subastas_scba")


def load_env(env_file: Path) -> Dict[str, str]:
    """Carga variables de entorno desde un archivo .env sin dependencias externas."""
    config: Dict[str, str] = {}
    if env_file.exists():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            config[key] = val
    for k, v in os.environ.items():
        if k not in config:
            config[k] = v
    return config


def http_get(url: str, timeout: int = 30) -> str:
    """Realiza un GET HTTP con headers de navegador estándar."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
            "Referer": BASE_URL + "/",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read()
        return raw.decode("utf-8", errors="replace")


def normalize_image_url(raw_path: str) -> str:
    """Normaliza barras invertidas de Windows en las URLs de imágenes de SCBA."""
    if not raw_path:
        return ""
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return cleaned
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    # Codificar espacios o caracteres especiales en el path manteniendo '/'
    parts = cleaned.split("/")
    encoded_parts = [urllib.parse.quote(p, safe="._-~!$&'()*+,;=:@") for p in parts]
    return BASE_URL + "/".join(encoded_parts)


def clean_text(text: str) -> str:
    """Limpia tags HTML, entidades y espacios múltiples."""
    if not text:
        return ""
    # Reemplazar <br> y cierres de bloque por saltos de línea temporales
    t = re.sub(r"(?i)<br\s*/?>", "\n", text)
    t = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html_lib.unescape(t)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in t.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)


def clean_single_line(text: str) -> str:
    return re.sub(r"\s+", " ", clean_text(text)).strip()


def parse_homepage_cards(homepage_html: str) -> List[Dict[str, Any]]:
    """
    Extrae todas las tarjetas de subastas publicadas (#tab1) y en curso (#tab2)
    de la página principal de subastas.scba.gov.ar.
    """
    auctions_by_id: Dict[int, Dict[str, Any]] = {}

    # Buscar bloques <li ... auction_card ...>...</li>
    li_pattern = re.compile(
        r'<li\b[^>]*\bdata-auction-id=["\'](\d+)["\'][^>]*>(.*?)</li>',
        re.DOTALL | re.IGNORECASE,
    )
    for match in li_pattern.finditer(homepage_html):
        auction_id = int(match.group(1))
        full_li = match.group(0)
        inner_html = match.group(2)

        status_m = re.search(r'data-auction-status=["\']([^"\']+)["\']', full_li, re.I)
        status_raw = status_m.group(1).strip() if status_m else "Published"

        # Solo nos interesan las Publicadas ("Published") y En Curso ("InProgress")
        if status_raw not in ("Published", "InProgress"):
            continue

        # Categoría / Rubro
        cat_m = re.search(
            r'b-thumbnail__content__data__title["\'][^>]*>(.*?)</h[34]>',
            inner_html,
            re.DOTALL | re.I,
        )
        category = clean_single_line(cat_m.group(1)) if cat_m else "Subasta"
        category = re.sub(r"\bR$", "(Registrable)", category).strip()

        # Título corto
        desc_m = re.search(
            r'thumbnail-description["\'][^>]*>(.*?)</div>',
            inner_html,
            re.DOTALL | re.I,
        )
        short_title = clean_single_line(desc_m.group(1)) if desc_m else ""

        # Código
        cod_m = re.search(r'hCod["\'][^>]*>(.*?)</small>', inner_html, re.DOTALL | re.I)
        code = clean_single_line(cod_m.group(1)) if cod_m else ""

        # Imagen miniatura
        img_m = re.search(
            r'b-thumbnail__content__image[^>]*\b(?:data-src|src)=["\']([^"\']+)["\']',
            inner_html,
            re.I,
        )
        thumb_url = normalize_image_url(img_m.group(1)) if img_m else ""

        # Indicador de precio base
        price_ind_m = re.search(
            r'b-thumbnail__content__data__withoutprice["\'][^>]*>(.*?)</p>',
            inner_html,
            re.DOTALL | re.I,
        )
        price_indicator = (
            clean_single_line(price_ind_m.group(1)) if price_ind_m else ""
        )

        if auction_id not in auctions_by_id:
            auctions_by_id[auction_id] = {
                "id": auction_id,
                "status": "Publicada" if status_raw == "Published" else "En curso",
                "status_raw": status_raw,
                "category": category,
                "short_title": short_title,
                "code": code,
                "thumb_url": thumb_url,
                "price_indicator": price_indicator,
                "url": f"{BASE_URL}/Auctions/Details/{auction_id}",
            }

    return sorted(auctions_by_id.values(), key=lambda x: x["id"], reverse=True)


def extract_regex_field(pattern: str, text: str, default: str = "") -> str:
    m = re.search(pattern, text, re.DOTALL | re.IGNORECASE)
    return clean_single_line(m.group(1)) if m else default


def parse_edict_details(edict_text: str, full_description: str = "") -> Dict[str, str]:
    """
    Analiza el texto del edicto y descripción para extraer datos judiciales,
    fechas de exhibición/audiencia y montos clave (base, depósito, seña, comisión).
    """
    combined = f"{edict_text}\n{full_description}"
    info: Dict[str, str] = {}

    # 1. Carátula / Autos
    autos_m = re.search(
        r"(?:en\s+los\s+autos\s+caratulados|AUTOS\s*:|caratulados\s*:?)\s*[\"“«']?([^\"”»'\n\r]{5,200})[\"”»']?",
        combined,
        re.IGNORECASE,
    )
    if autos_m:
        caratula = clean_single_line(autos_m.group(1))
        caratula = re.split(
            r"\s*(?:Exp(?:te)?\.?\s*(?:N[°ºro\.]*)?|en\s+tr[áa]mite\s+ante|por\s+ante\s+el)",
            caratula,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        info["caratula"] = caratula.rstrip(".,;- ")

    # 2. Expediente N° (requiere al menos un dígito)
    expte_m = re.search(
        r"(?:Expte\.?|Expediente|Exp\.?|Causa)\s*(?:Nro\.?|N[°º]\.?|N\.?)?\s*:?\s*([A-Z0-9\-]*\d[A-Z0-9\-\/\.]*)",
        combined,
        re.IGNORECASE,
    )
    if expte_m:
        info["expediente"] = clean_single_line(expte_m.group(1)).rstrip(".,;")

    # 3. Base (del edicto si existe)
    base_m = re.search(
        r"(?:VALOR\s+BASE|BASE)\s*:?\s*(\$?\s*[0-9][0-9\.\,]*(?:\s*\([^)]+\))?|SIN\s+BASE(?:\s+CON\s+PRECIO\s+DE\s+RESERVA\s*:?\s*\$?\s*[0-9\.\,]+)?)",
        combined,
        re.IGNORECASE,
    )
    if base_m:
        info["base_edicto"] = clean_single_line(base_m.group(1)).rstrip(".,;")

    # 4. Depósito en garantía (soporta puntos de miles como $ 750.000,00)
    dep_m = re.search(
        r"DEP[ÓO]SITO\s+EN\s+GARANT[ÍI]A\s*:?\s*(.+?)(?=\.\s+[A-ZÁÉÍÓÚ]|\n|\r|;\s|AUDIENCIA|SE[ÑN]A|COMISI[ÓO]N|SALDO|$)",
        combined,
        re.IGNORECASE,
    )
    if dep_m:
        dep_val = clean_single_line(dep_m.group(1)).rstrip(".,;- ")
        info["deposito_garantia"] = dep_val[:160] + ("..." if len(dep_val) > 160 else "")

    # 5. Exhibición
    exhib_m = re.search(
        r"EXHIBICI[ÓO]N(?:\s+DEL\s+BIEN)?\s*:?\s*(.+?)(?=\n|\r|SIN\s+BASE|VALOR\s+BASE|\bBASE\s*:|DEP[ÓO]SITO\s+EN|AUDIENCIA|SE[ÑN]A\s*:|COMISI[ÓO]N|$)",
        combined,
        re.IGNORECASE,
    )
    if exhib_m:
        ex_val = clean_single_line(exhib_m.group(1)).rstrip(".,;- ")
        info["exhibicion"] = ex_val[:200] + ("..." if len(ex_val) > 200 else "")

    # 6. Comisión del martillero
    com_m = re.search(
        r"COMISI[ÓO]N(?:\s+(?:DEL\s+)?MARTILLERO)?\s*:?\s*(.+?)(?=\.\s+[A-ZÁÉÍÓÚ]|\n|\r|SALDO|SE[ÑN]A|AUDIENCIA|DEP[ÓO]SITO|$)",
        combined,
        re.IGNORECASE,
    )
    if com_m:
        com_val = clean_single_line(com_m.group(1)).rstrip(".,;- ")
        info["comision"] = com_val[:160] + ("..." if len(com_val) > 160 else "")

    # 7. Seña / Adelanto
    sena_m = re.search(
        r"(?:SE[ÑN]A|ADELANTO)\s*:?\s*(.+?)(?=\.\s+[A-ZÁÉÍÓÚ]|\n|\r|SALDO|COMISI[ÓO]N|AUDIENCIA|$)",
        combined,
        re.IGNORECASE,
    )
    if sena_m:
        sena_val = clean_single_line(sena_m.group(1)).rstrip(".,;- ")
        info["sena"] = sena_val[:160] + ("..." if len(sena_val) > 160 else "")

    return info


def format_ars(value_str: str) -> str:
    """Formatea un número o string numérico en formato moneda ARS si corresponde."""
    if not value_str:
        return ""
    s = value_str.strip()
    if "$" in s:
        return s
    try:
        val = float(s.replace(",", "."))
        if val <= 0:
            return "Sin valor base"
        formatted = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"$ {formatted}"
    except ValueError:
        return s


def fetch_auction_details(card: Dict[str, Any]) -> Dict[str, Any]:
    """
    Descarga la ficha completa (/Auctions/Details/{id}) y extrae:
    - Título completo y descripción
    - Hasta 2 imágenes (o todas las disponibles y selecciona 2 principales)
    - Parte Judicial
    - Fechas y Montos
    """
    detail = dict(card)
    url = card["url"]
    try:
        page_html = http_get(url)
    except Exception as exc:
        logger.warning("No se pudo obtener detalle de %s: %s", url, exc)
        detail["images"] = [card["thumb_url"]] if card.get("thumb_url") else []
        detail["judicial"] = {}
        detail["dates_amounts"] = {}
        return detail

    # 1. Título y Descripción
    head_title = extract_regex_field(
        r'<h2[^>]*class=["\'][^"\']*auctionDetailTitle[^"\']*["\'][^>]*>(.*?)</h2>',
        page_html,
    )
    short_desc = extract_regex_field(
        r'<p[^>]*class=["\'][^"\']*auctionShortDescription[^"\']*["\'][^>]*>(.*?)</p>',
        page_html,
    )
    long_desc_block = extract_regex_field(
        r'<div[^>]*class=["\'][^"\']*auctionLongDescription[^"\']*["\'][^>]*>(.*?)</div>',
        page_html,
    )
    long_desc = re.sub(r"^Descripci[óo]n del bien\s*", "", long_desc_block, flags=re.I).strip()

    if short_desc:
        detail["title"] = short_desc
    elif detail.get("short_title"):
        detail["title"] = detail["short_title"]
    else:
        detail["title"] = head_title or f"Subasta #{card['id']}"

    detail["header_title"] = head_title or f"{card.get('category', 'Subasta')} - {card.get('code', '')}"
    detail["long_description"] = long_desc

    # 2. Imágenes (buscamos en #galleria y thumbnails de lotes)
    images: List[str] = []
    seen_imgs = set()

    for img_match in re.finditer(
        r'<img\b[^>]*\b(?:src|data-src)=["\']([^"\']*AuctionImages[^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    ):
        norm_url = normalize_image_url(img_match.group(1))
        if norm_url and norm_url not in seen_imgs:
            seen_imgs.add(norm_url)
            images.append(norm_url)

    if not images and card.get("thumb_url"):
        images.append(card["thumb_url"])

    detail["images"] = images[:2]
    detail["total_images_count"] = len(images)

    # 3. Datos del lote (Departamento Judicial, Localidad, Domicilio, Descripción de mueble)
    dt_dd_pairs: Dict[str, str] = {}
    for dt_m in re.finditer(
        r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>",
        page_html,
        re.DOTALL | re.IGNORECASE,
    ):
        k = clean_single_line(dt_m.group(1)).rstrip(":")
        v = clean_single_line(dt_m.group(2))
        if k and v and k not in dt_dd_pairs:
            dt_dd_pairs[k] = v

    # 4. Parte Judicial (.datosJudiciales)
    juzgado = extract_regex_field(
        r'for=["\']Jurisdiction_Description["\'][^>]*>.*?</label>\s*<b>(.*?)</b>',
        page_html,
    )
    martillero = extract_regex_field(
        r'for=["\']Auctioneer["\'][^>]*>.*?</label>\s*<b>(.*?)</b>',
        page_html,
    )

    edict_block_m = re.search(
        r'for=["\']EdictPublicationData["\'][^>]*>.*?</label>(.*?)</div>',
        page_html,
        re.DOTALL | re.IGNORECASE,
    )
    edict_text = clean_text(edict_block_m.group(1)) if edict_block_m else ""

    supp_block_m = re.search(
        r'for=["\']SupplementaryData["\'][^>]*>.*?</label>(.*?)</div>',
        page_html,
        re.DOTALL | re.IGNORECASE,
    )
    supp_text = clean_single_line(supp_block_m.group(1)) if supp_block_m else ""

    lot_desc = dt_dd_pairs.get("Descripción", "")
    parsed_edict = parse_edict_details(edict_text, f"{long_desc}\n{lot_desc}")

    # Determinar Departamento Judicial
    depto_judicial = dt_dd_pairs.get("Departamento judicial", "")
    if not depto_judicial and juzgado and " - " in juzgado:
        depto_judicial = juzgado.rsplit(" - ", 1)[-1].strip()

    localidad = dt_dd_pairs.get("Localidad", "")
    domicilio = dt_dd_pairs.get("Domicilio", "")

    detail["judicial"] = {
        "juzgado": juzgado or "No especificado",
        "departamento_judicial": depto_judicial,
        "martillero": martillero or "No especificado",
        "caratula": parsed_edict.get("caratula", ""),
        "expediente": parsed_edict.get("expediente", ""),
        "localidad": localidad,
        "domicilio": domicilio,
        "datos_complementarios": supp_text[:180] + ("..." if len(supp_text) > 180 else "") if supp_text else "",
        "edicto_url": f"{BASE_URL}/Auctions/Edict/{card['id']}",
        "auto_url": f"{BASE_URL}/Auctions/AutoAuctionData/{card['id']}",
        "edicto_resumen": (edict_text[:320] + "...") if len(edict_text) > 320 else edict_text,
    }

    # 5. Fechas y Montos
    inicio_inscripcion = extract_regex_field(
        r'for=["\']Inicio_de_inscripcion["\'][^>]*>.*?</label>\s*</dt>\s*<dd[^>]*>(.*?)</dd>',
        page_html,
    )
    inicio_subasta = extract_regex_field(
        r'for=["\']StartDate["\'][^>]*>.*?</label>\s*</dt>\s*<dd[^>]*>(.*?)</dd>',
        page_html,
    )
    cierre_subasta = extract_regex_field(
        r'<dl[^>]*class=["\'][^"\']*auctionTime\s+endTime[^"\']*["\'][^>]*>.*?<dd[^>]*>(.*?)</dd>',
        page_html,
    )

    # Montos del panel lateral y inputs ocultos
    base_input = extract_regex_field(
        r'id=["\']AuctionBaseValue["\'][^>]*value=["\']([^"\']*)["\']',
        page_html,
    )
    tramo_label = extract_regex_field(
        r'<div[^>]*class=["\'][^"\']*b-auctionTranche__next["\'][^>]*>\s*([^<]+)',
        page_html,
    )
    tramo_valor = extract_regex_field(
        r'<span[^>]*class=["\'][^"\']*b-auctionTranche__next__value["\'][^>]*>(.*?)</span>',
        page_html,
    )

    # Condiciones (ej. Requiere depósito en garantía, Permite compra en comisión)
    cond_block_m = re.search(
        r'<div[^>]*class=["\'][^"\']*auctionCondition[^"\']*["\'][^>]*>(.*?)</div>\s*</div>',
        page_html,
        re.DOTALL | re.IGNORECASE,
    )
    condiciones: List[str] = []
    if cond_block_m:
        for div_m in re.finditer(r"<div[^>]*>(.*?)</div>", cond_block_m.group(1), re.DOTALL | re.I):
            c_txt = clean_single_line(div_m.group(1))
            if c_txt and c_txt not in condiciones:
                condiciones.append(c_txt)

    valor_base_display = format_ars(base_input)
    if (not valor_base_display or valor_base_display == "Sin valor base") and parsed_edict.get("base_edicto"):
        valor_base_display = parsed_edict["base_edicto"]
    if not valor_base_display:
        valor_base_display = card.get("price_indicator") or "Consultar ficha"

    detail["dates_amounts"] = {
        "valor_base": valor_base_display,
        "primer_tramo": f"{tramo_label}: {tramo_valor}".strip(": ") if tramo_valor else "",
        "deposito_garantia": parsed_edict.get("deposito_garantia", ""),
        "sena": parsed_edict.get("sena", ""),
        "comision": parsed_edict.get("comision", ""),
        "condiciones": " • ".join(condiciones),
        "inicio_inscripcion": inicio_inscripcion or "Ver ficha",
        "inicio_subasta": inicio_subasta or "Ver ficha",
        "cierre_subasta": cierre_subasta or "Ver ficha",
        "exhibicion": parsed_edict.get("exhibicion", ""),
    }

    return detail


class AuctionDatabase:
    """Maneja el almacenamiento local en SQLite de las subastas ya notificadas."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = sqlite3.connect(str(self.db_path))
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_auctions (
                auction_id INTEGER PRIMARY KEY,
                code TEXT,
                category TEXT,
                title TEXT,
                url TEXT,
                first_seen_at TEXT,
                notified INTEGER DEFAULT 1
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_csjn_auctions (
                auction_id INTEGER PRIMARY KEY,
                code TEXT,
                category TEXT,
                title TEXT,
                url TEXT,
                first_seen_at TEXT,
                notified INTEGER DEFAULT 1
            )
            """
        )
        self.conn.commit()

    def is_empty(self) -> bool:
        cur = self.conn.execute("SELECT COUNT(*) FROM seen_auctions")
        count = cur.fetchone()[0]
        return count == 0

    def is_csjn_empty(self) -> bool:
        cur = self.conn.execute("SELECT COUNT(*) FROM seen_csjn_auctions")
        count = cur.fetchone()[0]
        return count == 0

    def get_seen_ids(self) -> set:
        cur = self.conn.execute("SELECT auction_id FROM seen_auctions")
        return {row[0] for row in cur.fetchall()}

    def get_seen_csjn_ids(self) -> set:
        cur = self.conn.execute("SELECT auction_id FROM seen_csjn_auctions")
        return {row[0] for row in cur.fetchall()}

    def mark_seen(self, auctions: List[Dict[str, Any]], notified: bool = True) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        for a in auctions:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO seen_auctions
                (auction_id, code, category, title, url, first_seen_at, notified)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a["id"],
                    a.get("code", ""),
                    a.get("category", ""),
                    a.get("title") or a.get("short_title", ""),
                    a.get("url", ""),
                    now,
                    1 if notified else 0,
                ),
            )
        self.conn.commit()

    def mark_csjn_seen(self, auctions: List[Dict[str, Any]], notified: bool = True) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        for a in auctions:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO seen_csjn_auctions
                (auction_id, code, category, title, url, first_seen_at, notified)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a["id"],
                    a.get("code", ""),
                    a.get("category", ""),
                    a.get("title") or a.get("short_title", ""),
                    a.get("url", ""),
                    now,
                    1 if notified else 0,
                ),
            )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


CSJN_PORTAL_URL = "https://subastaselectronicasjudiciales.csjn.gov.ar"
DASHBOARD_PUBLIC_URL = "https://braianverges-bit.github.io/subastas-scba-monitor/"


def _render_email_card(idx: int, item: Dict[str, Any], is_csjn: bool = False) -> str:
    """Renderiza una tarjeta individual de subasta (SCBA o CSJN) para el correo HTML."""
    title = html_lib.escape(item.get("title") or item.get("short_title") or f"Subasta #{item['id']}")
    category = html_lib.escape(item.get("category") or "Subasta")
    code = html_lib.escape(item.get("code") or f"ID {item['id']}")
    status = html_lib.escape(item.get("status_label") or str(item.get("status") or "Publicada"))
    url = html_lib.escape(item.get("url") or (CSJN_PORTAL_URL if is_csjn else BASE_URL))
    prio_level = item.get("priority_level", 3)
    prio_city = html_lib.escape(item.get("priority_city") or "")

    source_badge = (
        '<span style="display: inline-block; background: #6d28d9; color: #ffffff; font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px; margin-right: 6px;">⚖️ CSJN FEDERAL</span>'
        if is_csjn
        else '<span style="display: inline-block; background: #1e3a8a; color: #ffffff; font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px; margin-right: 6px;">🏛️ SCBA</span>'
    )

    if prio_level == 1:
        card_border = "2px solid #f59e0b"
        prio_badge = f'<span style="display: inline-block; background: #fef3c7; color: #92400e; border: 1px solid #f59e0b; font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px; margin-left: 6px;">⭐ ZONA PRIORITARIA ({prio_city})</span>'
    elif prio_level == 2:
        card_border = "2px solid #0ea5e9"
        prio_badge = f'<span style="display: inline-block; background: #e0f2fe; color: #075985; border: 1px solid #38bdf8; font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px; margin-left: 6px;">📍 ZONA CERCANA ({prio_city})</span>'
    else:
        card_border = "1px solid #cbd5e1"
        prio_badge = ""

    imgs = item.get("images") or []
    if len(imgs) >= 2:
        img_section = f"""
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 14px 0;">
          <tr>
            <td width="49%" valign="top" style="padding-right: 1%;">
              <a href="{url}" target="_blank">
                <img src="{html_lib.escape(imgs[0])}" alt="Imagen 1" style="width: 100%; height: 210px; object-fit: cover; border-radius: 8px; border: 1px solid #cbd5e1; display: block;" />
              </a>
            </td>
            <td width="49%" valign="top" style="padding-left: 1%;">
              <a href="{url}" target="_blank">
                <img src="{html_lib.escape(imgs[1])}" alt="Imagen 2" style="width: 100%; height: 210px; object-fit: cover; border-radius: 8px; border: 1px solid #cbd5e1; display: block;" />
              </a>
            </td>
          </tr>
        </table>
        """
    elif len(imgs) == 1:
        img_section = f"""
        <div style="margin: 14px 0;">
          <a href="{url}" target="_blank">
            <img src="{html_lib.escape(imgs[0])}" alt="Imagen del bien" style="width: 100%; max-height: 260px; object-fit: cover; border-radius: 8px; border: 1px solid #cbd5e1; display: block;" />
          </a>
        </div>
        """
    else:
        img_section = ""

    jud = item.get("judicial") or {}
    jud_rows: List[str] = []
    if jud.get("juzgado"):
        jud_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; width:34%; font-weight:600;'>Juzgado / Órgano:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(jud['juzgado'])}</td></tr>")
    if jud.get("departamento_judicial"):
        jud_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Jurisdicción / Depto.:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(jud['departamento_judicial'])}</td></tr>")
    if jud.get("caratula"):
        jud_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Carátula / Autos:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(jud['caratula'])}</td></tr>")
    if jud.get("expediente"):
        jud_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Expediente:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(jud['expediente'])}</td></tr>")
    if jud.get("martillero"):
        jud_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Martillero:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(jud['martillero'])}</td></tr>")
    if jud.get("localidad") or jud.get("domicilio") or jud.get("partido"):
        ubic = " - ".join([x for x in [jud.get("domicilio"), jud.get("localidad"), jud.get("partido")] if x])
        jud_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Ubicación del bien:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(ubic)}</td></tr>")

    da = item.get("dates_amounts") or {}
    da_rows: List[str] = []
    if da.get("valor_base"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; width:34%; font-weight:600;'>Valor Base:</td><td style='padding:4px 8px; color:#15803d; font-weight:700; font-size:15px;'>{html_lib.escape(da['valor_base'])}</td></tr>")
    if da.get("primer_tramo"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Tramo inicial / actual:</td><td style='padding:4px 8px; color:#0f172a; font-weight:600;'>{html_lib.escape(da['primer_tramo'])}</td></tr>")
    if da.get("deposito_garantia"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Depósito en garantía:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(da['deposito_garantia'])}</td></tr>")
    if da.get("sena"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Seña:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(da['sena'])}</td></tr>")
    if da.get("comision"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Comisión martillero:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(da['comision'])}</td></tr>")
    if da.get("condiciones"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Condiciones:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(da['condiciones'])}</td></tr>")
    if da.get("inicio_inscripcion"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Inicio inscripción:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(da['inicio_inscripcion'])}</td></tr>")
    if da.get("inicio_subasta"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Inicio de subasta:</td><td style='padding:4px 8px; color:#1d4ed8; font-weight:600;'>{html_lib.escape(da['inicio_subasta'])}</td></tr>")
    if da.get("cierre_subasta"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Cierre de subasta:</td><td style='padding:4px 8px; color:#b91c1c; font-weight:600;'>{html_lib.escape(da['cierre_subasta'])}</td></tr>")
    if da.get("exhibicion"):
        da_rows.append(f"<tr><td style='padding:4px 8px; color:#64748b; font-weight:600;'>Exhibición:</td><td style='padding:4px 8px; color:#0f172a;'>{html_lib.escape(da['exhibicion'])}</td></tr>")

    long_desc = item.get("long_description") or ""
    desc_snippet = ""
    if long_desc and long_desc.lower() != (item.get("title") or "").lower():
        trimmed = long_desc[:350] + ("..." if len(long_desc) > 350 else "")
        desc_snippet = f"<p style='margin: 8px 0 12px 0; color: #334155; font-size: 13.5px; line-height: 1.5;'>{html_lib.escape(trimmed)}</p>"

    edicto_url = html_lib.escape(jud.get("edicto_url") or url)
    btn_color = "#6d28d9" if is_csjn else "#2563eb"

    return f"""
    <div style="background: #ffffff; border: {card_border}; border-radius: 12px; padding: 20px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
      <div style="margin-bottom: 8px; line-height: 1.9;">
        {source_badge}
        <span style="display: inline-block; background: #334155; color: #ffffff; font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px; text-transform: uppercase;">{category}</span>
        <span style="display: inline-block; background: #e2e8f0; color: #1e293b; font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px; margin-left: 6px;">{code}</span>
        <span style="display: inline-block; background: #dcfce7; color: #166534; font-size: 12px; font-weight: 600; padding: 3px 10px; border-radius: 999px; margin-left: 6px;">{status}</span>
        {prio_badge}
      </div>

      <h3 style="margin: 8px 0 6px 0; font-size: 18px; color: #0f172a; line-height: 1.35;">
        <a href="{url}" target="_blank" style="color: #0f172a; text-decoration: none;">{idx}. {title}</a>
      </h3>
      {desc_snippet}
      {img_section}

      <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px; margin-top: 12px;">
        <div style="font-size: 13px; font-weight: 700; color: #1e3a8a; text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 6px; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px;">
          ⚖️ Resumen de la Parte Judicial
        </div>
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size: 13.5px; line-height: 1.45;">
          {''.join(jud_rows)}
        </table>
      </div>

      <div style="background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 8px; padding: 12px; margin-top: 12px;">
        <div style="font-size: 13px; font-weight: 700; color: #166534; text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 6px; border-bottom: 1px solid #bbf7d0; padding-bottom: 4px;">
          📅 Resumen de Fechas y Montos
        </div>
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size: 13.5px; line-height: 1.45;">
          {''.join(da_rows)}
        </table>
      </div>

      <div style="margin-top: 16px; text-align: right;">
        <a href="{edicto_url}" target="_blank" style="display: inline-block; background: #f1f5f9; color: #334155; text-decoration: none; padding: 8px 14px; border-radius: 6px; font-size: 13px; font-weight: 600; margin-right: 8px; border: 1px solid #cbd5e1;">Ver Edicto</a>
        <a href="{url}" target="_blank" style="display: inline-block; background: {btn_color}; color: #ffffff; text-decoration: none; padding: 8px 16px; border-radius: 6px; font-size: 13px; font-weight: 600;">Ver Subasta Completa →</a>
      </div>
    </div>
    """


def build_email_html(
    new_auctions: List[Dict[str, Any]],
    check_time: str,
    is_test_banner: bool = False,
    csjn_auctions: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Construye el correo HTML dividido en dos secciones: SCBA (PBA) y CSJN (Federales CABA/PBA)."""
    scba_list = new_auctions or []
    csjn_list = csjn_auctions or []
    total_new = len(scba_list) + len(csjn_list)

    test_banner_html = ""
    if is_test_banner:
        test_banner_html = """
    <div style="background: #fffbeb; border: 2px solid #f59e0b; border-radius: 10px; padding: 14px 18px; margin-bottom: 20px; color: #78350f; font-size: 14px; line-height: 1.55;">
      <strong>ℹ️ Correo de prueba:</strong> Este es un envío de prueba del monitor automático unificado (<strong>SCBA + CSJN Federales CABA/PBA</strong>).
    </div>
        """

    if total_new == 0:
        return f"""<!DOCTYPE html>
<html lang="es">
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f4f6f9; margin: 0; padding: 24px;">
  <div style="max-width: 640px; margin: 0 auto; background: #ffffff; border-radius: 12px; padding: 28px; border: 1px solid #e2e8f0;">
    {test_banner_html}
    <h2 style="margin-top: 0; color: #1e293b;">Subastas SCBA + CSJN — Sin novedades hoy</h2>
    <p style="color: #475569; font-size: 15px; line-height: 1.6;">
      El monitor diario revisó <a href="{BASE_URL}" style="color: #2563eb; text-decoration: none; font-weight: 600;">subastas.scba.gov.ar</a> y <a href="{CSJN_PORTAL_URL}" style="color: #6d28d9; text-decoration: none; font-weight: 600;">subastaselectronicasjudiciales.csjn.gov.ar</a> (CABA y PBA) el <strong>{html_lib.escape(check_time)}</strong> y no se detectaron artículos publicados nuevos respecto al último chequeo.
    </p>
    <p style="margin-top: 20px;">
      <a href="{DASHBOARD_PUBLIC_URL}" style="display: inline-block; background-color: #1e3a8a; color: #ffffff; text-decoration: none; padding: 10px 18px; border-radius: 6px; font-size: 14px; font-weight: 600; margin-right: 8px;">Abrir Monitor Web →</a>
    </p>
  </div>
</body>
</html>"""

    # Sección 1: SCBA
    if scba_list:
        scba_cards = "".join(_render_email_card(i, a, is_csjn=False) for i, a in enumerate(scba_list, start=1))
    else:
        scba_cards = """
        <div style="background: #ffffff; border: 1px dashed #cbd5e1; border-radius: 10px; padding: 16px; margin-bottom: 22px; color: #64748b; font-size: 14px;">
          Sin novedades nuevas hoy en SCBA (Provincia de Buenos Aires).
        </div>
        """

    scba_section = f"""
    <div style="margin: 18px 0 12px 0; padding: 10px 16px; background: #dbeafe; border-left: 5px solid #1e3a8a; border-radius: 8px;">
      <h3 style="margin: 0; font-size: 17px; color: #1e3a8a;">🏛️ Subastas SCBA — Provincia de Buenos Aires ({len(scba_list)} nueva/s)</h3>
    </div>
    {scba_cards}
    """

    # Sección 2: CSJN Federales (CABA y PBA)
    if csjn_list:
        csjn_cards = "".join(_render_email_card(i, a, is_csjn=True) for i, a in enumerate(csjn_list, start=1))
    else:
        csjn_cards = """
        <div style="background: #ffffff; border: 1px dashed #cbd5e1; border-radius: 10px; padding: 16px; margin-bottom: 22px; color: #64748b; font-size: 14px;">
          Sin novedades nuevas hoy en CSJN Federales (CABA y PBA).
        </div>
        """

    csjn_section = f"""
    <div style="margin: 26px 0 12px 0; padding: 10px 16px; background: #ede9fe; border-left: 5px solid #6d28d9; border-radius: 8px;">
      <h3 style="margin: 0; font-size: 17px; color: #5b21b6;">⚖️ Subastas CSJN — Federales CABA y PBA ({len(csjn_list)} nueva/s)</h3>
    </div>
    {csjn_cards}
    """

    priority_count = sum(1 for a in (scba_list + csjn_list) if a.get("priority_level", 3) <= 2)
    prio_summary = ""
    if priority_count > 0:
        prio_summary = f"<p style='margin: 6px 0 0 0; font-size: 13.5px; color: #fde68a; font-weight: 600;'>⭐ {priority_count} artículo(s) destacado(s) primero en zonas prioritarias (Chivilcoy / Chacabuco / Las Flores / Bolívar y CABA/GBA en federales).</p>"

    return f"""<!DOCTYPE html>
<html lang="es">
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f1f5f9; margin: 0; padding: 20px;">
  <div style="max-width: 720px; margin: 0 auto;">
    <div style="background: #1e3a8a; color: #ffffff; border-radius: 12px; padding: 22px 24px; margin-bottom: 20px;">
      <h2 style="margin: 0 0 6px 0; font-size: 22px;">🔔 Monitor de Subastas — {total_new} novedad(es) ({len(scba_list)} SCBA · {len(csjn_list)} Federales)</h2>
      <p style="margin: 0; font-size: 14px; color: #dbeafe;">
        Reporte diario generado el {html_lib.escape(check_time)} · <a href="{DASHBOARD_PUBLIC_URL}" style="color: #fde68a; text-decoration: underline; font-weight: 700;">Ver Monitor Web de Análisis →</a>
      </p>
      {prio_summary}
    </div>

    {test_banner_html}
    {scba_section}
    {csjn_section}

    <div style="text-align: center; color: #64748b; font-size: 12px; padding: 12px;">
      Monitor automático SCBA + CSJN (CABA y PBA) • <a href="{DASHBOARD_PUBLIC_URL}" style="color: #2563eb;">Monitor Web</a>
    </div>
  </div>
</body>
</html>"""


def send_gmail(
    subject: str,
    html_body: str,
    gmail_user: str,
    gmail_app_password: str,
    recipient_email: str,
) -> None:
    """Envía el correo HTML a través de smtp.gmail.com (puerto 465 SSL)."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Monitor Subastas SCBA <{gmail_user}>"
    msg["To"] = recipient_email

    plain_fallback = (
        f"{subject}\n\n"
        f"Revisá el correo con un cliente compatible con HTML o ingresá a {BASE_URL}"
    )
    msg.attach(MIMEText(plain_fallback, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    context = ssl.create_default_context()
    clean_password = gmail_app_password.replace(" ", "")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context) as server:
        server.login(gmail_user, clean_password)
        server.sendmail(gmail_user, [r.strip() for r in recipient_email.split(",")], msg.as_string())


def send_brevo(
    subject: str,
    html_body: str,
    api_key: str,
    sender_email: str,
    recipient_email: str,
) -> None:
    """Envía el correo HTML usando la API gratuita de Brevo (sin contraseñas de Google)."""
    recipients = [{"email": r.strip()} for r in recipient_email.split(",") if r.strip()]
    payload = {
        "sender": {"name": "Monitor Subastas SCBA", "email": sender_email},
        "to": recipients,
        "subject": subject,
        "htmlContent": html_body,
    }
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            logger.info("Brevo respondió %s: %s", resp.status, resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"Brevo devolvió error {exc.code}: {body}") from exc


def _update_dashboard_safely() -> None:
    """Actualiza data/subastas_data.json y data/subastas_data.js para el dashboard web."""
    try:
        from build_dashboard_data import generate_dashboard_data

        logger.info("Actualizando dataset del Monitor Web (data/subastas_data.json y .js)...")
        generate_dashboard_data(enrich_active=True)
    except Exception as exc:
        logger.warning("No se pudo actualizar el dataset del dashboard web: %s", exc)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Monitor diario de Subastas Judiciales SCBA (subastas.scba.gov.ar)"
    )
    parser.add_argument(
        "--preview-html",
        type=str,
        default="",
        help="Guarda una vista previa del correo HTML en la ruta indicada (sin enviar email si no hay credenciales).",
    )
    parser.add_argument(
        "--prepare-report",
        action="store_true",
        help="Genera latest_report.html y latest_meta.json para envío mediante el plugin de Gmail de Antigravity (sin marcar como vistas todavía).",
    )
    parser.add_argument(
        "--mark-pending-seen",
        action="store_true",
        help="Marca como vistas en SQLite las subastas guardadas en latest_meta.json tras enviar el correo.",
    )
    parser.add_argument(
        "--limit-first-run",
        type=int,
        default=10,
        help="En la primera ejecución (base de datos vacía), cantidad máxima de artículos a detallar en el primer correo (default: 10).",
    )
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="Marca todas las subastas actuales como vistas sin enviar correo (útil para empezar a recibir solo las nuevas desde mañana).",
    )
    parser.add_argument(
        "--test-banner",
        action="store_true",
        help="Incluye un aviso destacado en la parte superior del correo indicando que es un correo de prueba.",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="Ejecuta el scraper y genera el reporte sin conectarse a Gmail.",
    )
    parser.add_argument(
        "--skip-dashboard",
        action="store_true",
        help="Omite la actualización de data/subastas_data.json y data/subastas_data.js.",
    )
    args = parser.parse_args()

    meta_path = PROJECT_DIR / "latest_meta.json"
    report_html_path = PROJECT_DIR / "latest_report.html"

    if args.mark_pending_seen:
        if not meta_path.exists():
            logger.info("No hay archivo %s pendiente para marcar.", meta_path)
            return 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        pending = meta.get("pending_auctions") or []
        pending_csjn = meta.get("pending_csjn_auctions") or []
        db = AuctionDatabase(DB_PATH)
        try:
            if pending:
                db.mark_seen(pending, notified=True)
                logger.info("Se marcaron %d subastas SCBA como vistas en %s.", len(pending), DB_PATH)
            if pending_csjn:
                db.mark_csjn_seen(pending_csjn, notified=True)
                logger.info("Se marcaron %d subastas CSJN como vistas en %s.", len(pending_csjn), DB_PATH)
            if not pending and not pending_csjn:
                logger.info("No había subastas nuevas pendientes de marcar.")
        finally:
            db.close()
        return 0

    config = load_env(ENV_PATH)
    gmail_user = config.get("GMAIL_USER", "").strip()
    gmail_pass = config.get("GMAIL_APP_PASSWORD", "").strip()
    recipient = config.get("RECIPIENT_EMAIL", "").strip() or gmail_user
    send_empty = config.get("SEND_EMPTY_REPORT", "true").lower() in ("true", "1", "yes", "si", "sí")

    logger.info("Consultando %s ...", BASE_URL)
    cards: List[Dict[str, Any]] = []
    try:
        homepage_html = http_get(BASE_URL + "/")
        cards = parse_homepage_cards(homepage_html)
        logger.info("SCBA: se encontraron %d subastas activas (Publicadas / En curso).", len(cards))
    except Exception as exc:
        logger.error("Error al conectar con %s: %s", BASE_URL, exc)

    # Consultar también CSJN (Subastas Federales - solo PBA y CABA)
    csjn_active_cards: List[Dict[str, Any]] = []
    try:
        from csjn_scraper import (
            evaluate_csjn_priority,
            fetch_csjn_details_batch,
            fetch_csjn_homepage_cards,
            is_pba_or_caba,
        )

        all_csjn_hp = fetch_csjn_homepage_cards()
        csjn_active_cards = [c for c in all_csjn_hp if c.get("status") in (2, 3)]
        logger.info("CSJN: se encontraron %d subastas activas en portada (Publicadas / En curso).", len(csjn_active_cards))
    except Exception as exc:
        logger.warning("No se pudo consultar CSJN (%s): %s", CSJN_PORTAL_URL, exc)
        evaluate_csjn_priority = None
        fetch_csjn_details_batch = None
        is_pba_or_caba = None

    db = AuctionDatabase(DB_PATH)
    try:
        if args.seed_only:
            if cards:
                db.mark_seen(cards, notified=False)
            if csjn_active_cards:
                db.mark_csjn_seen(csjn_active_cards, notified=False)
            logger.info(
                "Base inicializada con %d subastas SCBA y %d CSJN (--seed-only).",
                len(cards),
                len(csjn_active_cards),
            )
            return 0

        # 1) Procesar novedades SCBA
        is_first_run = db.is_empty()
        seen_ids = db.get_seen_ids()
        unseen_cards = [c for c in cards if c["id"] not in seen_ids]

        if is_first_run and unseen_cards:
            def _homepage_hint(card: Dict[str, Any]) -> Tuple[int, int]:
                lvl, _, _ = evaluate_zone_priority(card)
                if lvl < 3:
                    return (lvl, -card["id"])
                code_upper = (card.get("code") or "").upper()
                if re.search(r"\b(ME|JU|AZ)\d+", code_upper):
                    return (2, -card["id"])
                return (3, -card["id"])

            unseen_sorted_first = sorted(unseen_cards, key=_homepage_hint)
            cards_to_detail = unseen_sorted_first[: args.limit_first_run]
        else:
            cards_to_detail = unseen_cards

        detailed_auctions: List[Dict[str, Any]] = []
        for idx, card in enumerate(cards_to_detail, start=1):
            logger.info(
                "[SCBA %d/%d] Extrayendo ficha completa de subasta #%d (%s)...",
                idx,
                len(cards_to_detail),
                card["id"],
                card.get("code", ""),
            )
            detailed = fetch_auction_details(card)
            prio_level, prio_label, prio_city = evaluate_zone_priority(detailed)
            detailed["priority_level"] = prio_level
            detailed["priority_label"] = prio_label
            detailed["priority_city"] = prio_city
            detailed_auctions.append(detailed)

        detailed_auctions.sort(key=lambda a: (a.get("priority_level", 3), -a["id"]))

        # 2) Procesar novedades CSJN (Federales, filtradas a PBA y CABA)
        is_csjn_first = db.is_csjn_empty()
        seen_csjn_ids = db.get_seen_csjn_ids()
        unseen_csjn_cards = [c for c in csjn_active_cards if c["id"] not in seen_csjn_ids]
        detailed_csjn: List[Dict[str, Any]] = []

        if unseen_csjn_cards and fetch_csjn_details_batch and is_pba_or_caba and evaluate_csjn_priority:
            pairs = [(c["id"], c["status"], c) for c in unseen_csjn_cards]
            fetched_csjn = fetch_csjn_details_batch(pairs, max_workers=4)
            pba_caba_csjn = [d for d in fetched_csjn if is_pba_or_caba(d)]
            for d in pba_caba_csjn:
                pl, plab, pcity = evaluate_csjn_priority(d)
                d["priority_level"] = pl
                d["priority_label"] = plab
                d["priority_city"] = pcity
            pba_caba_csjn.sort(key=lambda a: (a.get("priority_level", 3), -a["id"]))
            if is_csjn_first:
                logger.info(
                    "Primera ejecución CSJN (%d activas en CABA/PBA). Se detallarán las %d más relevantes y se marcarán todas las actuales.",
                    len(pba_caba_csjn),
                    min(args.limit_first_run, len(pba_caba_csjn)),
                )
                detailed_csjn = pba_caba_csjn[: args.limit_first_run]
            else:
                detailed_csjn = pba_caba_csjn

        now_str = datetime.now().strftime("%d/%m/%Y %H:%M")
        html_report = build_email_html(
            detailed_auctions,
            now_str,
            is_test_banner=args.test_banner,
            csjn_auctions=detailed_csjn,
        )

        total_new = len(detailed_auctions) + len(detailed_csjn)
        prefix = "PRUEBA - " if args.test_banner else ""
        if total_new > 0:
            parts = []
            if detailed_auctions:
                parts.append(f"{len(detailed_auctions)} SCBA")
            if detailed_csjn:
                parts.append(f"{len(detailed_csjn)} CSJN Federales")
            prio_cnt = sum(1 for a in (detailed_auctions + detailed_csjn) if a.get("priority_level", 3) <= 2)
            prio_tag = f" ({prio_cnt} en zona prioritaria)" if prio_cnt > 0 else ""
            subject = f"{prefix}Subastas SCBA + CSJN: {' y '.join(parts)}{prio_tag} ({datetime.now().strftime('%d/%m/%Y')})"
        else:
            subject = f"{prefix}Subastas SCBA + CSJN: Sin novedades hoy ({datetime.now().strftime('%d/%m/%Y')})"

        if args.prepare_report:
            report_html_path.write_text(html_report, encoding="utf-8")
            meta_payload = {
                "generated_at": now_str,
                "recipient": recipient,
                "subject": subject,
                "new_count": total_new,
                "new_scba": len(detailed_auctions),
                "new_csjn": len(detailed_csjn),
                "total_active": len(cards) + len(csjn_active_cards),
                "should_send": (total_new > 0) or send_empty,
                "html_path": str(report_html_path),
                "pending_auctions": [
                    {
                        "id": c["id"],
                        "code": c.get("code", ""),
                        "category": c.get("category", ""),
                        "title": c.get("short_title", ""),
                        "url": c.get("url", ""),
                    }
                    for c in unseen_cards
                ],
                "pending_csjn_auctions": [
                    {
                        "id": c["id"],
                        "code": c.get("code", ""),
                        "category": c.get("category", ""),
                        "title": c.get("short_title", ""),
                        "url": c.get("url", ""),
                    }
                    for c in unseen_csjn_cards
                ],
            }
            meta_path.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info("Reporte preparado en %s (%d SCBA, %d CSJN).", report_html_path, len(detailed_auctions), len(detailed_csjn))
            print(
                json.dumps(
                    {
                        "recipient": recipient,
                        "subject": subject,
                        "new_count": total_new,
                        "should_send": meta_payload["should_send"],
                        "html_path": str(report_html_path),
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        if args.preview_html:
            preview_path = Path(args.preview_html).expanduser().resolve()
            preview_path.write_text(html_report, encoding="utf-8")
            logger.info("Vista previa HTML guardada en: %s", preview_path)

        if total_new == 0 and not send_empty:
            logger.info("Sin artículos nuevos hoy y SEND_EMPTY_REPORT=false. No se envía correo.")
            if not args.skip_dashboard:
                _update_dashboard_safely()
            return 0

        if args.no_email:
            logger.info("Modo --no-email activado. No se envió correo ni se modificó la base de datos.")
            return 0

        brevo_key = config.get("BREVO_API_KEY", "").strip()
        brevo_sender = config.get("BREVO_SENDER_EMAIL", "").strip()
        if brevo_key and brevo_sender:
            logger.info("Enviando correo vía Brevo a %s ...", recipient)
            send_brevo(subject, html_report, brevo_key, brevo_sender, recipient)
            logger.info("Correo enviado con éxito (Brevo).")
            if unseen_cards:
                db.mark_seen(unseen_cards, notified=True)
                logger.info("Se registraron %d subastas SCBA en la base local.", len(unseen_cards))
            if unseen_csjn_cards:
                db.mark_csjn_seen(unseen_csjn_cards, notified=True)
                logger.info("Se registraron %d subastas CSJN en la base local.", len(unseen_csjn_cards))
            if not args.skip_dashboard:
                _update_dashboard_safely()
            return 0

        if not gmail_user or not gmail_pass or "tu_correo" in gmail_user:
            logger.warning(
                "Faltan configurar GMAIL_USER y GMAIL_APP_PASSWORD en %s. "
                "Completá tus datos en el archivo .env para activar el envío por email.",
                ENV_PATH,
            )
            return 2

        logger.info("Enviando correo a %s ...", recipient)
        send_gmail(subject, html_report, gmail_user, gmail_pass, recipient)
        logger.info("Correo enviado con éxito.")

        if unseen_cards:
            db.mark_seen(unseen_cards, notified=True)
            logger.info("Se registraron %d subastas SCBA en la base local.", len(unseen_cards))
        if unseen_csjn_cards:
            db.mark_csjn_seen(unseen_csjn_cards, notified=True)
            logger.info("Se registraron %d subastas CSJN en la base local.", len(unseen_csjn_cards))

        if not args.skip_dashboard:
            _update_dashboard_safely()

        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
