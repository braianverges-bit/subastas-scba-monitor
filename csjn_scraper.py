#!/usr/bin/env python3
"""
Scraper para Subastas Electrónicas Judiciales de la CSJN (Subastas Federales):
https://subastaselectronicasjudiciales.csjn.gov.ar/

Extrae listados (Publicadas, En curso y Finalizadas), descarga fichas completas,
filtra estrictamente por Provincia de Buenos Aires + CABA (descartando interior del país),
y aplica la prioridad geográfica (Chivilcoy, Chacabuco, Las Flores, Bolívar + CABA y GBA/AMBA).
"""

import html as html_lib
import json
import logging
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from monitor_subastas import (
    PRIORITY_ZONES_DIRECT,
    PRIORITY_ZONES_NEARBY,
    clean_single_line,
    clean_text,
    extract_regex_field,
    format_ars,
    normalize_for_match,
    parse_edict_details,
)

CSJN_BASE_URL = "https://subastaselectronicasjudiciales.csjn.gov.ar"
logger = logging.getLogger("subastas_csjn")

# Prefijos de fueros nacionales / federales de CABA y PBA
CSJN_CABA_PBA_CODES = {
    "CIV", "COM", "CNT", "CAF", "CCF", "CFP", "CCC", "CPE", "CSS", "CNE",
    "CPF", "CPN", "CSJ", "PJN", "FLP", "FMP", "FBB", "FSM",
}

# Prefijos de fueros federales del interior del país (descartar salvo que el bien esté en PBA/CABA)
CSJN_INTERIOR_CODES = {
    "FCB", "FRO", "FMZ", "FTU", "FSA", "FCR", "FGR", "FPA", "FPO", "FRE", "FCT", "FMP_NO",
}

# Provincias del interior a excluir
INTERIOR_PROVINCES = [
    "cordoba",
    "santa fe",
    "rosario",
    "mendoza",
    "tucuman",
    "salta",
    "jujuy",
    "misiones",
    "posadas",
    "corrientes",
    "entre rios",
    "parana",
    "chaco",
    "resistencia",
    "formosa",
    "neuquen",
    "rio negro",
    "bariloche",
    "general roca",
    "chubut",
    "comodoro rivadavia",
    "trelew",
    "puerto madryn",
    "santa cruz",
    "rio gallegos",
    "tierra del fuego",
    "ushuaia",
    "rio grande",
    "san juan",
    "san luis",
    "la rioja",
    "catamarca",
    "santiago del estero",
    "la pampa",
    "santa rosa",
]

# Zonas prioritarias adicionales para subastas federales: CABA + GBA / AMBA
CSJN_CABA_GBA_ZONES = [
    "ciudad autonoma de buenos aires",
    "ciudad de buenos aires",
    "capital federal",
    "c.a.b.a",
    "caba",
    # Barrios frecuentes CABA
    "palermo",
    "caballito",
    "belgrano",
    "recoleta",
    "almagro",
    "balvanera",
    "villa urquiza",
    "nunez",
    "colegiales",
    "san telmo",
    "puerto madero",
    "barracas",
    "villa crespo",
    "boedo",
    "villa devoto",
    "liniers",
    "mataderos",
    "flores",
    "floresta",
    "parque patricios",
    "parque chacabuco",
    "san nicolas",
    "monserrat",
    "retiro",
    "constitucion",
    "la boca",
    "saavedra",
    "coghlan",
    "villa del parque",
    "villa pueyrredon",
    "monte castro",
    "velez sarsfield",
    "villa luro",
    "paternal",
    "chacarita",
    # Partidos y localidades del GBA / AMBA
    "vicente lopez",
    "olivos",
    "florida",
    "munro",
    "san isidro",
    "martinez",
    "acassuso",
    "boulogne",
    "beccar",
    "san fernando",
    "tigre",
    "nordelta",
    "don torcuato",
    "general pacheco",
    "san martin",
    "villa ballester",
    "tres de febrero",
    "caseros",
    "ciudadela",
    "santos lugares",
    "moron",
    "castelar",
    "haedo",
    "ituzaingo",
    "hurlingham",
    "la matanza",
    "lomas del mirador",
    "ramos mejia",
    "san justo",
    "tapiales",
    "aldo bonzi",
    "gonzalez catan",
    "laferrere",
    "isidro casanova",
    "merlo",
    "moreno",
    "avellaneda",
    "lanus",
    "lomas de zamora",
    "banfield",
    "temperley",
    "adrogu",
    "almirante brown",
    "quilmes",
    "bernal",
    "berazategui",
    "florencio varela",
    "esteban echeverria",
    "monte grande",
    "ezeiza",
    "canning",
    "jose c. paz",
    "malvinas argentinas",
    "san miguel",
    "bella vista",
    "pilar",
    "escobar",
    "la plata",
    "city bell",
    "gonnet",
    "berisso",
    "ensenada",
    "gba",
    "amba",
]

# Términos de búsqueda en CSJN QuickSearch para recolectar histórico PBA + CABA
CSJN_QUICKSEARCH_TERMS: List[str] = [
    "buenos aires",
    "c.a.b.a",
    "caba",
    "capital federal",
    "automotor",
    "vehiculo",
    "camioneta",
    "inmueble",
    "departamento",
    "casa",
    "cochera",
    "local",
    "terreno",
    "lote",
    "dolares",
    "matanza",
    "san isidro",
    "lomas",
    "moron",
    "quilmes",
    "avellaneda",
    "vicente lopez",
    "tigre",
    "san martin",
    "la plata",
    "bahia blanca",
    "mar del plata",
    "pilar",
    "mercedes",
    "chivilcoy",
    "chacabuco",
    "bolivar",
    "las flores",
    "ford",
    "volkswagen",
    "renault",
    "chevrolet",
    "toyota",
    "peugeot",
    "fiat",
]


def _csjn_ssl_context() -> ssl.SSLContext:
    """
    El balanceador IIS de csjn.gov.ar suele entregar una cadena de certificados incompleta
    en algunos nodos. Usamos un contexto SSL tolerante específicamente para este portal público.
    """
    return ssl._create_unverified_context()


def csjn_http_get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
            "Referer": CSJN_BASE_URL + "/",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_csjn_ssl_context()) as resp:
        return resp.read().decode("utf-8", errors="replace")


def csjn_quick_search(term: str, timeout: int = 20) -> List[Dict[str, Any]]:
    """Consulta POST /Auctions/QuickSearch en CSJN -> [{'Id': int, 'Status': int}, ...]."""
    req = urllib.request.Request(
        f"{CSJN_BASE_URL}/Auctions/QuickSearch",
        data=urllib.parse.urlencode({"filter": term}).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
            ),
            "Referer": CSJN_BASE_URL + "/",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_csjn_ssl_context()) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, list) else []


def normalize_csjn_image_url(raw_path: str) -> str:
    if not raw_path:
        return ""
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return cleaned
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    parts = cleaned.split("/")
    encoded_parts = [urllib.parse.quote(p, safe="._-~!$&'()*+,;=:@") for p in parts]
    return CSJN_BASE_URL + "/".join(encoded_parts)


def parse_ar_money_to_float(raw_str: str) -> float:
    """Convierte '$ 94.250,00' o '65000,00' en float 94250.0 / 65000.0."""
    if not raw_str:
        return 0.0
    m = re.search(r"([0-9][0-9\.\,]*)", raw_str)
    if not m:
        return 0.0
    num = m.group(1).strip()
    if "," in num and "." in num:
        # Formato argentino: 1.234.567,89
        num = num.replace(".", "").replace(",", ".")
    elif "," in num:
        # Puede ser 65000,00
        parts = num.split(",")
        if len(parts[-1]) <= 2:
            num = num.replace(",", ".")
        else:
            num = num.replace(",", "")
    elif num.count(".") >= 2:
        num = num.replace(".", "")
    elif "." in num:
        parts = num.split(".")
        if len(parts[-1]) == 3:
            num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return 0.0


def fetch_csjn_homepage_cards() -> List[Dict[str, Any]]:
    """Extrae todas las tarjetas de la portada de CSJN (Publicadas, En curso, Finalizadas, Canceladas)."""
    homepage_html = csjn_http_get(CSJN_BASE_URL + "/")
    status_to_code = {
        "Published": 2,
        "InProgress": 3,
        "Canceled": 4,
        "Finalized": 5,
    }
    found: Dict[int, Dict[str, Any]] = {}
    li_pattern = re.compile(
        r'<li\b[^>]*\bdata-auction-id=["\'](\d+)["\'][^>]*>(.*?)</li>',
        re.DOTALL | re.IGNORECASE,
    )
    for match in li_pattern.finditer(homepage_html):
        aid = int(match.group(1))
        full_li = match.group(0)
        inner_html = match.group(2)

        st_m = re.search(r'data-auction-status=["\']([^"\']+)["\']', full_li, re.I)
        st_raw = st_m.group(1).strip() if st_m else "Published"
        if st_raw not in status_to_code:
            continue

        cat_m = re.search(
            r'b-thumbnail__content__data__title["\'][^>]*>(.*?)</h[34]>',
            inner_html,
            re.DOTALL | re.I,
        )
        category = clean_single_line(cat_m.group(1)) if cat_m else "Subasta"
        category = re.sub(r"\bR$", "(Registrable)", category).strip()

        desc_m = re.search(
            r'thumbnail-description["\'][^>]*>(.*?)</div>',
            inner_html,
            re.DOTALL | re.I,
        )
        short_title = clean_single_line(desc_m.group(1)) if desc_m else ""

        cod_m = re.search(r'hCod["\'][^>]*>(.*?)</small>', inner_html, re.DOTALL | re.I)
        code = clean_single_line(cod_m.group(1)) if cod_m else ""
        raw_code = re.sub(r"^COD\.?\s*", "", code, flags=re.I).strip()

        img_m = re.search(
            r'b-thumbnail__content__image[^>]*\b(?:data-src|src)=["\']([^"\']+)["\']',
            inner_html,
            re.I,
        )
        thumb_url = normalize_csjn_image_url(img_m.group(1)) if img_m else ""

        price_ind_m = re.search(
            r'b-thumbnail__content__data__withoutprice["\'][^>]*>(.*?)</p>',
            inner_html,
            re.DOTALL | re.I,
        )
        price_indicator = clean_single_line(price_ind_m.group(1)) if price_ind_m else ""

        found[aid] = {
            "id": aid,
            "source": "CSJN",
            "uid": f"CSJN-{aid}",
            "status": status_to_code[st_raw],
            "status_raw": st_raw,
            "status_label": {
                2: "Publicada",
                3: "En curso",
                4: "Cancelada",
                5: "Finalizada",
            }[status_to_code[st_raw]],
            "category": category,
            "short_title": short_title,
            "code": code,
            "raw_code": raw_code,
            "thumb_url": thumb_url,
            "price_indicator": price_indicator,
            "url": f"{CSJN_BASE_URL}/Auctions/Details/{aid}",
        }
    return sorted(found.values(), key=lambda x: x["id"], reverse=True)


def extract_csjn_court_prefix(code: str) -> str:
    cleaned = re.sub(r"^COD\.?\s*", "", (code or "").strip().upper())
    m = re.match(r"^([A-Z]{2,4})\d+", cleaned)
    return m.group(1) if m else ""


def is_pba_or_caba(detail: Dict[str, Any]) -> bool:
    """
    Determina si una subasta federal de CSJN corresponde a Provincia de Buenos Aires o CABA.
    Descarta cualquier bien claramente ubicado en provincias del interior.
    """
    jud = detail.get("judicial") or {}
    partido = normalize_for_match(jud.get("partido", ""))
    localidad = normalize_for_match(jud.get("localidad", ""))
    domicilio = normalize_for_match(jud.get("domicilio", ""))
    juzgado = normalize_for_match(jud.get("juzgado", ""))
    title = normalize_for_match(detail.get("title") or detail.get("short_title") or "")
    long_desc = normalize_for_match(detail.get("long_description") or "")
    edicto = normalize_for_match(jud.get("edicto_resumen") or "")

    loc_block = f"{partido} {localidad} {domicilio}".strip()
    full_block = f"{title} {loc_block} {juzgado} {long_desc[:500]}"

    # 1. Verificación directa por Partido / Localidad estructurada (más confiable)
    if partido:
        if "buenos aires" in partido or "capital federal" in partido or "caba" in partido:
            return True
        for prov in INTERIOR_PROVINCES:
            if re.search(rf"\b{re.escape(prov)}\b", partido):
                return False

    if localidad:
        if "buenos aires" in localidad or "capital federal" in localidad or "caba" in localidad:
            return True
        for prov in INTERIOR_PROVINCES:
            if re.search(rf"\b{re.escape(prov)}\b", localidad):
                return False

    # 2. Verificación por mención explícita de CABA / PBA en título o descripción
    if re.search(
        r"\b(c\.?a\.?b\.?a\.?|ciudad autonoma de buenos aires|ciudad de buenos aires|capital federal|pcia\.?\s*(?:de\s*)?bs\.?\s*as\.?|provincia de buenos aires|buenos aires)\b",
        f"{title} {loc_block}",
    ):
        return True

    # 3. Descartar si el título o juzgado menciona explícitamente una provincia del interior
    for prov in INTERIOR_PROVINCES:
        if re.search(rf"\b{re.escape(prov)}\b", f"{title} {juzgado}"):
            return False

    # 4. Revisar zonas conocidas de CABA / GBA / PBA en título o ubicación
    for zone in CSJN_CABA_GBA_ZONES + PRIORITY_ZONES_DIRECT + PRIORITY_ZONES_NEARBY:
        if re.search(rf"\b{re.escape(zone)}\b", f"{title} {loc_block}"):
            return True

    # 5. Fallback por prefijo de fuero federal (ej. CIV, COM, CNT, FLP, FMP, FBB, FSM)
    prefix = extract_csjn_court_prefix(detail.get("code", ""))
    if prefix in CSJN_INTERIOR_CODES:
        return False
    if prefix in CSJN_CABA_PBA_CODES:
        # Verificar que el edicto tampoco mencione otra provincia
        for prov in INTERIOR_PROVINCES:
            if re.search(rf"\b(?:provincia de|pcia\.?\s*de)\s+{re.escape(prov)}\b", f"{long_desc} {edicto}"):
                return False
        return True

    return False


def evaluate_csjn_priority(detail: Dict[str, Any]) -> Tuple[int, str, str]:
    """
    Prioridad para subastas federales CSJN:
      - Nivel 1 (⭐ ZONA PRIORITARIA): Chivilcoy, Chacabuco, Las Flores, Bolívar Y CABA / GBA / AMBA
      - Nivel 2 (📍 ZONA CERCANA): Ciudades cercanas de PBA (Mercedes, Junín, Azul, Saladillo, etc.)
      - Nivel 3: Resto de PBA
    """
    jud = detail.get("judicial") or {}
    searchable = normalize_for_match(
        " ".join(
            [
                detail.get("title", ""),
                detail.get("short_title", ""),
                detail.get("long_description", "")[:600],
                jud.get("partido", ""),
                jud.get("localidad", ""),
                jud.get("domicilio", ""),
                jud.get("juzgado", ""),
            ]
        )
    )
    # Limpiar nombres de calles que coincidan con nombres de ciudades
    searchable_clean = re.sub(
        r"\b(?:calle|av\.?|avenida|bv\.?|boulevard|diag\.?|pje\.?|pasaje)\s+(?:de\s+)?(?:bolivar|chacabuco|chivilcoy|las flores|mercedes|azul|junin|salto|rojas|navarro|lobos|olavarria|rauch|alberti|bragado|suipacha|saladillo|pehuajo|lujan)\b",
        " ",
        searchable,
    )

    for zone in PRIORITY_ZONES_DIRECT:
        if re.search(rf"\b{re.escape(zone)}\b", searchable_clean):
            return (1, "ZONA PRIORITARIA", zone.title())

    # CABA / GBA / AMBA como prioridad 1 en federales
    if re.search(r"\b(ciudad autonoma de buenos aires|ciudad de buenos aires|capital federal|c\.?a\.?b\.?a\.?)\b", searchable):
        return (1, "ZONA PRIORITARIA", "CABA")

    for zone in CSJN_CABA_GBA_ZONES:
        if re.search(rf"\b{re.escape(zone)}\b", searchable_clean):
            label = "CABA" if zone in ("caba", "c.a.b.a", "capital federal", "ciudad de buenos aires", "ciudad autonoma de buenos aires") else zone.title()
            return (1, "ZONA PRIORITARIA", label)

    for zone in PRIORITY_ZONES_NEARBY:
        if re.search(rf"\b{re.escape(zone)}\b", searchable_clean):
            return (2, "ZONA CERCANA", zone.title())

    return (3, "", "")


def _clean_csjn_jurisdiction(partido: str, localidad: str, code: str) -> str:
    """Devuelve una jurisdicción legible para filtros del monitor (ej. 'CABA', 'PBA - La Matanza', 'Federal (CIV)')."""
    p_norm = normalize_for_match(partido)
    l_norm = normalize_for_match(localidad)
    if "ciudad de buenos aires" in p_norm or "ciudad de buenos aires" in l_norm or "capital federal" in p_norm:
        return "CABA (Federal)"
    if partido and "buenos aires" in p_norm:
        part_name = re.sub(r"\s*-\s*Buenos Aires.*$", "", partido, flags=re.I).strip()
        if part_name:
            return f"PBA - {part_name} (Federal)"
    if localidad:
        return f"{localidad} (Federal)"
    prefix = extract_csjn_court_prefix(code)
    return f"Federal ({prefix})" if prefix else "Federal (CSJN)"


def fetch_csjn_detail(aid: int, status_hint: Optional[int] = None, card_hint: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Descarga y parsea la ficha completa /Auctions/Details/{id} de CSJN."""
    url = f"{CSJN_BASE_URL}/Auctions/Details/{aid}"
    page_html = csjn_http_get(url)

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

    # Código y tipo
    code_m = re.search(r"C[óo]d\.?\s*([A-Z]{2,5}\d+)", head_title, re.I)
    raw_code = code_m.group(1).upper() if code_m else ((card_hint or {}).get("raw_code") or f"CSJN{aid}")
    code = f"COD. {raw_code}"

    head_norm = normalize_for_match(head_title)
    if "inmueble" in head_norm:
        type_id = 1
        type_name = "Inmueble"
        category = "Subasta Inmueble"
    elif "registrable" in head_norm:
        type_id = 3
        type_name = "Mueble (Registrable)"
        category = "Subasta Mueble (Registrable)"
    else:
        type_id = 2
        type_name = "Mueble"
        category = "Subasta Mueble"

    # Imágenes (hasta 2 principales de #galleria / AuctionImages)
    images: List[str] = []
    seen_imgs = set()
    for img_m in re.finditer(
        r'<img\b[^>]*\b(?:src|data-src)=["\']([^"\']*AuctionImages[^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    ):
        norm_url = normalize_csjn_image_url(img_m.group(1))
        if norm_url and norm_url not in seen_imgs:
            seen_imgs.add(norm_url)
            images.append(norm_url)
    if not images and card_hint and card_hint.get("thumb_url"):
        images.append(card_hint["thumb_url"])

    # Pares <dt>/<dd> (fechas + ubicación del inmueble/bien)
    dt_dd: Dict[str, str] = {}
    for dt_m in re.finditer(r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", page_html, re.DOTALL | re.I):
        k = clean_single_line(dt_m.group(1)).rstrip(":")
        v = clean_single_line(dt_m.group(2))
        if k and v and k not in dt_dd:
            dt_dd[k] = v

    # Datos judiciales
    juzgado = extract_regex_field(
        r'for=["\']Jurisdiction_Description["\'][^>]*>.*?</label>\s*<b>(.*?)</b>',
        page_html,
    )
    martillero = extract_regex_field(
        r'for=["\']Auctioneer["\'][^>]*>.*?</label>\s*<b>(.*?)</b>',
        page_html,
    )
    edict_m = re.search(
        r'for=["\']EdictPublicationData["\'][^>]*>.*?</label>(.*?)</div>',
        page_html,
        re.DOTALL | re.I,
    )
    edict_text = clean_text(edict_m.group(1)) if edict_m else ""
    parsed_edict = parse_edict_details(edict_text, long_desc)

    partido = dt_dd.get("Partido", "")
    localidad = dt_dd.get("Localidad", "")
    domicilio = dt_dd.get("Domicilio", "")
    depto_judicial = _clean_csjn_jurisdiction(partido, localidad, raw_code)

    # Fechas
    inicio_insc = dt_dd.get("Inicio de inscripcion") or dt_dd.get("Inicio de inscripción") or ""
    inicio_sub = dt_dd.get("Fecha de inicio") or ""
    cierre_sub = dt_dd.get("Fecha de fin") or ""

    # Montos y Pujas
    base_input = extract_regex_field(
        r'id=["\']AuctionBaseValue["\'][^>]*value=["\']([^"\']*)["\']',
        page_html,
    )
    next_val_str = extract_regex_field(
        r'b-auctionTranche__next__value[^>]*>(.*?)</(?:span|strong|div)>',
        page_html,
    )
    cur_val_str = extract_regex_field(
        r'b-auctionTranche__current__value[^>]*>(.*?)</(?:strong|span|div)>',
        page_html,
    )
    no_bids_msg = bool(re.search(r"No se realizaron ofertas", page_html, re.I))

    bids_ul_m = re.search(r'<ul[^>]*b-bidHistory__list[^>]*>(.*?)</ul>', page_html, re.DOTALL | re.I)
    bids_count = len(re.findall(r"<li\b", bids_ul_m.group(1), re.I)) if bids_ul_m else 0

    base_val = parse_ar_money_to_float(base_input)
    if base_val <= 0 and next_val_str and bids_count == 0:
        base_val = parse_ar_money_to_float(next_val_str)

    actual_bid_val = 0.0
    if not no_bids_msg and cur_val_str:
        actual_bid_val = parse_ar_money_to_float(cur_val_str)
    if actual_bid_val > 0 and bids_count == 0:
        bids_count = 1

    # Inferir estado si no vino status_hint
    status = int(status_hint or 0)
    if status not in (2, 3, 4, 5):
        if no_bids_msg or bids_ul_m:
            status = 5
        else:
            status = 2
    status_map = {
        2: ("Published", "Publicada"),
        3: ("InProgress", "En curso"),
        4: ("Canceled", "Cancelada"),
        5: ("Finalized", "Finalizada"),
    }
    status_raw, status_label = status_map[status]

    # Detectar moneda (CSJN siempre muestra "$" en el panel, así que revisamos texto)
    currency_probe = normalize_for_match(f"{short_desc} {long_desc[:500]} {edict_text[:500]}")
    is_usd = bool(re.search(r"\b(dolares|dolar|u\$s|usd)\b", currency_probe))
    curr_sym = "U$S" if is_usd else "$"

    # Condiciones
    cond_block_m = re.search(
        r'<div[^>]*class=["\'][^"\']*auctionCondition[^"\']*["\'][^>]*>(.*?)</div>\s*</div>',
        page_html,
        re.DOTALL | re.I,
    )
    condiciones: List[str] = []
    if cond_block_m:
        for div_m in re.finditer(r"<div[^>]*>(.*?)</div>", cond_block_m.group(1), re.DOTALL | re.I):
            c_txt = clean_single_line(div_m.group(1))
            if c_txt and c_txt not in condiciones:
                condiciones.append(c_txt)

    if base_val > 0:
        base_display = f"{curr_sym} {base_val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    else:
        base_display = parsed_edict.get("base_edicto") or "Consultar ficha"

    tramo_str = ""
    if actual_bid_val > 0:
        tramo_str = f"Tramo actual ({bids_count} ofertas): {curr_sym} " + f"{actual_bid_val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    elif next_val_str:
        tramo_str = f"Próximo tramo Nº 1: {curr_sym} {re.sub(r'^[^0-9]+', '', next_val_str)}"

    detail: Dict[str, Any] = {
        "id": aid,
        "source": "CSJN",
        "uid": f"CSJN-{aid}",
        "code": code,
        "raw_code": raw_code,
        "status": status,
        "status_raw": status_raw,
        "status_label": status_label,
        "category": category,
        "type_id": type_id,
        "type_name": type_name,
        "title": short_desc or (card_hint or {}).get("short_title") or head_title or f"Subasta Federal #{aid}",
        "short_title": short_desc or (card_hint or {}).get("short_title") or head_title or f"Subasta Federal #{aid}",
        "long_description": long_desc,
        "thumb_url": images[0] if images else "",
        "images": images[:2],
        "total_images_count": len(images),
        "url": url,
        "base_value": base_val if base_val > 0 else None,
        "reserve_price": None,
        "has_initial_value": base_val > 0,
        "actual_bid_amount": actual_bid_val if actual_bid_val > 0 else None,
        "bids_count": bids_count,
        "lot_currency_symbol": curr_sym,
        "lot_currency_text": "Dólares" if is_usd else "Pesos",
        "start_date_disp": inicio_sub,
        "end_date_disp": cierre_sub,
        "insc_start_disp": inicio_insc,
        "detail_enriched": True,
        "detail_enriched_status": status,
        "judicial": {
            "juzgado": juzgado or "Justicia Federal / Nacional",
            "departamento_judicial": depto_judicial,
            "martillero": martillero or "No especificado",
            "caratula": parsed_edict.get("caratula", ""),
            "expediente": parsed_edict.get("expediente", ""),
            "partido": partido,
            "localidad": localidad,
            "domicilio": domicilio,
            "edicto_url": f"{CSJN_BASE_URL}/Auctions/Edict/{aid}",
            "auto_url": f"{CSJN_BASE_URL}/Auctions/AutoAuctionData/{aid}",
            "edicto_resumen": (edict_text[:320] + "...") if len(edict_text) > 320 else edict_text,
        },
        "dates_amounts": {
            "valor_base": base_display,
            "primer_tramo": tramo_str,
            "deposito_garantia": parsed_edict.get("deposito_garantia", ""),
            "sena": parsed_edict.get("sena", ""),
            "comision": parsed_edict.get("comision", ""),
            "condiciones": " • ".join(condiciones),
            "inicio_inscripcion": inicio_insc or "Ver ficha",
            "inicio_subasta": inicio_sub or "Ver ficha",
            "cierre_subasta": cierre_sub or "Ver ficha",
            "exhibicion": parsed_edict.get("exhibicion", ""),
        },
    }
    return detail


def fetch_csjn_details_batch(
    id_status_pairs: List[Tuple[int, int, Optional[Dict[str, Any]]]],
    max_workers: int = 6,
) -> List[Dict[str, Any]]:
    """Descarga múltiples fichas de CSJN en paralelo con manejo tolerante de errores."""
    results: List[Dict[str, Any]] = []
    if not id_status_pairs:
        return results

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_map = {
            pool.submit(fetch_csjn_detail, aid, st, hint): aid
            for aid, st, hint in id_status_pairs
        }
        for fut in as_completed(fut_map):
            aid = fut_map[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                logger.warning("CSJN detalle #%d falló: %s", aid, exc)
    return results


def discover_csjn_all_ids() -> Tuple[Dict[int, int], Dict[int, Dict[str, Any]]]:
    """
    Combina portada CSJN + QuickSearch multi-término para recolectar subastas
    activas e históricas (finalizadas).
    Retorna: (id -> status, id -> homepage_card_hint)
    """
    id_status: Dict[int, int] = {}
    hints: Dict[int, Dict[str, Any]] = {}

    try:
        hp_cards = fetch_csjn_homepage_cards()
        for c in hp_cards:
            id_status[c["id"]] = c["status"]
            hints[c["id"]] = c
        logger.info("CSJN portada: %d tarjetas visibles.", len(hp_cards))
    except Exception as exc:
        logger.warning("No se pudo leer portada CSJN: %s", exc)

    for term in CSJN_QUICKSEARCH_TERMS:
        try:
            arr = csjn_quick_search(term)
            for x in arr:
                aid = int(x["Id"])
                st = int(x.get("Status") or 0)
                if st in (2, 3, 4, 5):
                    id_status[aid] = st
        except Exception as exc:
            logger.warning("CSJN QuickSearch '%s' falló: %s", term, exc)

    logger.info("CSJN descubrimiento total: %d IDs únicos.", len(id_status))
    return id_status, hints
