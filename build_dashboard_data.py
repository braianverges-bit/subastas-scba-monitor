#!/usr/bin/env python3
"""
Generador de datos históricos y en vivo para el Monitor Web de Subastas SCBA.

Consulta https://subastas.scba.gov.ar/ (portada + buscador QuickSearch en múltiples
términos y departamentos judiciales), acumula el histórico en data/subastas_data.json,
clasifica cada bien en rubros jerárquicos (Vehículos / Inmuebles / Otros Muebles)
con atributos específicos (marca, año, ocupación, dominio, zona prioritaria),
calcula métricas de evolución Precio Base -> Valor Final y exporta:
  - data/subastas_data.json
  - data/subastas_data.js (para carga directa incluso sin servidor HTTP)
"""

import json
import logging
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from monitor_subastas import (
    BASE_URL,
    evaluate_zone_priority,
    fetch_auction_details,
    http_get,
    normalize_for_match,
    normalize_image_url,
    parse_homepage_cards,
)

PROJECT_DIR = Path(__file__).resolve().parent
DATA_DIR = PROJECT_DIR / "data"
DATA_JSON_PATH = DATA_DIR / "subastas_data.json"
DATA_JS_PATH = DATA_DIR / "subastas_data.js"

logger = logging.getLogger("subastas_dashboard")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

AR_TZ = timezone(timedelta(hours=-3))

# Mapeo de prefijos de código de subasta -> Departamento Judicial
DEPT_CODE_MAP: Dict[str, str] = {
    "LP": "La Plata",
    "MP": "Mar del Plata",
    "BB": "Bahía Blanca",
    "SI": "San Isidro",
    "MO": "Morón",
    "LZ": "Lomas de Zamora",
    "QU": "Quilmes",
    "SM": "San Martín",
    "LM": "La Matanza",
    "ME": "Mercedes",
    "AZ": "Azul",
    "JU": "Junín",
    "DL": "Dolores",
    "SN": "San Nicolás",
    "TL": "Trenque Lauquen",
    "ZC": "Zárate-Campana",
    "NE": "Necochea",
    "PE": "Pergamino",
    "MR": "Moreno-Gral. Rodríguez",
    "AV": "Avellaneda-Lanús",
}

# Términos amplios para recolectar la mayor cantidad de subastas históricas y activas
QUICKSEARCH_TERMS: List[str] = [
    # Rubros e inmuebles
    "inmueble",
    "automotor",
    "lote",
    "terreno",
    "departamento",
    "casa",
    "vivienda",
    "cochera",
    "local",
    "galpon",
    "campo",
    "rural",
    "derechos",
    "desocupado",
    "ocupado",
    "subasta",
    "dominio",
    "calle",
    "partido",
    # Vehículos y marcas
    "camioneta",
    "vehiculo",
    "pickup",
    "furgon",
    "ford",
    "renault",
    "volkswagen",
    "chevrolet",
    "toyota",
    "fiat",
    "peugeot",
    "citroen",
    "honda",
    "nissan",
    "moto",
    "camion",
    "acoplado",
    "maquina",
    "modelo",
    # Ciudades prioritarias y cercanas
    "chivilcoy",
    "chacabuco",
    "bolivar",
    "flores",
    "mercedes",
    "azul",
    "junin",
    "saladillo",
    "olavarria",
    "bragado",
    "pehuajo",
    "9 de julio",
    # Otros departamentos judiciales
    "plata",
    "dolores",
    "bahia",
    "isidro",
    "moron",
    "lomas",
    "quilmes",
    "matanza",
    "tandil",
    "necochea",
    "pergamino",
    "san nicolas",
    "campana",
    "avellaneda",
    "san martin",
    "trenque",
]


def quick_search(term: str, timeout: int = 20) -> List[Dict[str, Any]]:
    """Consulta POST /Auctions/QuickSearch y devuelve la lista JSON de subastas."""
    req = urllib.request.Request(
        f"{BASE_URL}/Auctions/QuickSearch",
        data=urllib.parse.urlencode({"filter": term}).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
            ),
            "Referer": BASE_URL + "/",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, list) else []


def parse_dotnet_date(raw_val: Any) -> Tuple[str, str]:
    """Convierte '/Date(1795791600000)/' en (iso_str, display_str DD/MM/YYYY HH:MM)."""
    if not raw_val or not isinstance(raw_val, str):
        return ("", "")
    m = re.search(r"/Date\((-?\d+)\)/", raw_val)
    if not m:
        return ("", "")
    try:
        ms = int(m.group(1))
        dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(AR_TZ)
        return (dt.isoformat(timespec="seconds"), dt.strftime("%d/%m/%Y %H:%M"))
    except (ValueError, OSError, OverflowError):
        return ("", "")


def extract_dept_from_code(code: str) -> Tuple[str, str]:
    """Obtiene el código departamental (ej. 'ME') y nombre legible (ej. 'Mercedes')."""
    if not code:
        return ("", "Sin especificar")
    cleaned = re.sub(r"^COD\.?\s*", "", code.strip().upper())
    m = re.match(r"^([A-Z]{2})\d+", cleaned)
    if not m:
        return ("", "Sin especificar")
    prefix = m.group(1)
    return (prefix, DEPT_CODE_MAP.get(prefix, prefix))


def detect_vehicle_brand(text_norm: str) -> str:
    """Detecta la marca principal de un vehículo en el texto normalizado."""
    brand_patterns: List[Tuple[str, str]] = [
        ("Volkswagen", r"\b(?:volkswagen|vw)\b"),
        ("Renault", r"\brenault\b"),
        ("Ford", r"\bford\b"),
        ("Chevrolet", r"\bchevrolet\b"),
        ("Toyota", r"\btoyota\b"),
        ("Fiat", r"\bfiat\b"),
        ("Peugeot", r"\bpeugeot\b"),
        ("Citroën", r"\bcitroen\b"),
        ("Mercedes-Benz", r"\b(?:mercedes[\s\-]*benz|mb\s+\d)\b"),
        ("Honda", r"\bhonda\b"),
        ("Nissan", r"\bnissan\b"),
        ("Suzuki", r"\bsuzuki\b"),
        ("Jeep", r"\bjeep\b"),
        ("Hyundai", r"\bhyundai\b"),
        ("Iveco", r"\biveco\b"),
        ("Scania", r"\bscania\b"),
    ]
    for label, pat in brand_patterns:
        if re.search(pat, text_norm):
            return label
    return "Otra / S/D"


def detect_vehicle_year(text_norm: str) -> Optional[int]:
    """Extrae el año del modelo del vehículo (1970-2026) evitando años de leyes/exptes."""
    explicit_m = re.search(
        r"\b(?:ano|modelo|mod\.?)\s*[:\-]?\s*(19[7-9]\d|20[0-2]\d)\b",
        text_norm,
    )
    if explicit_m:
        yr = int(explicit_m.group(1))
        if 1970 <= yr <= 2026:
            return yr

    # Evitar números precedidos por términos legales o de expediente
    cleaned = re.sub(
        r"\b(?:ley|ac\.?|acordada|expte\.?|expediente|decreto|res\.?|art\.?)\s*\d+[/\-]?\d*",
        " ",
        text_norm,
    )
    matches = re.findall(r"\b(19[8-9]\d|20[0-2]\d)\b", cleaned)
    for m in matches:
        yr = int(m)
        if 1980 <= yr <= 2026:
            return yr
    return None


def classify_auction(item: Dict[str, Any]) -> Dict[str, Any]:
    """
    Asigna rubro, subrubro, atributos específicos (marca/año u ocupación/dominio),
    zona geográfica prioritaria y métricas de evolución de puja.
    """
    type_id = item.get("type_id")
    type_name_norm = normalize_for_match(item.get("type_name", ""))
    short_title = item.get("short_title") or ""
    long_desc = item.get("long_description") or ""
    jud = item.get("judicial") or {}

    text_full = f"{short_title} {long_desc}"
    text_norm = normalize_for_match(text_full)
    short_norm = normalize_for_match(short_title)

    # 1. Determinar Rubro principal
    is_inmueble = (
        type_id == 1
        or "inmueble" in type_name_norm
        or bool(
            re.search(
                r"\b(inmueble|lote de terreno|terreno|vivienda|departamento|ph|cochera|chalet|finca|fraccion de campo|matricula|nomenclatura catastral)\b",
                short_norm,
            )
        )
    )
    is_vehicle_keyword = bool(
        re.search(
            r"\b(automotor|vehiculo|auto|sedan|rural|camioneta|pick\s*up|pickup|furgon|utilitario|camion|tractor|semirremolque|acoplado|motocicleta|moto|cuatriciclo|omnibus|minibus|volkswagen|renault|chevrolet|toyota|peugeot|citroen|scania|iveco|dominio\s+[a-z0-9]{5,7})\b",
            text_norm,
        )
    )

    if is_inmueble and not (type_id == 3 and is_vehicle_keyword):
        rubro = "Inmuebles"
    elif is_vehicle_keyword or (type_id == 3 and "registrable" in type_name_norm):
        rubro = "Vehículos"
    else:
        rubro = "Otros Muebles"

    # 2. Subrubro y atributos específicos
    marca = ""
    anio: Optional[int] = None
    rango_anio = ""
    ocupacion = ""
    dominio = ""

    if rubro == "Vehículos":
        if re.search(r"\b(motos?|motocicletas?|ciclomotores?|cuatriciclos?|scooters?|triciclos?)\b", text_norm):
            subrubro = "Motos"
        elif re.search(
            r"\b(camion|camiones|tractores?|acoplados?|semirremolques?|semiremolques?|bateas?|tolvas?|chasis c/cabina|chasis con cabina|chasis de camion|omnibus|colectivos?|micros?)\b",
            text_norm,
        ) and not re.search(r"\bcamionetas?\b", text_norm):
            subrubro = "Camiones y Acoplados"
        elif re.search(
            r"\b(camionetas?|pick\s*up|pickup|furgon|furgones|utilitarios?|kangoo|partner|berlingo|fiorino|saveiro|strada|amarok|hilux|ranger|s10|s-10|frontier|toro|oroch|ducato|sprinter|master|boxer|traffic|trafic|transit|doblo|caddy|kombi|4x4|suv|eco\s*sport|ecosport|duster|tracker|kicks|renegade|compass|tiguan|taos|rav4|sw4|cr-v|crv|vitara|grand vitara)\b",
            text_norm,
        ):
            subrubro = "Camionetas y Utilitarios"
        else:
            subrubro = "Autos"

        marca = detect_vehicle_brand(text_norm)
        anio = detect_vehicle_year(text_norm)
        if anio is None:
            rango_anio = "Sin especificar"
        elif anio >= 2015:
            rango_anio = "2015 en adelante"
        elif anio >= 2005:
            rango_anio = "2005 a 2014"
        else:
            rango_anio = "Hasta 2004"

    elif rubro == "Inmuebles":
        if re.search(r"\b(cocheras?|guardacoches?|unidades? complementarias?|bauleras?)\b", text_norm) and not re.search(
            r"\b(casas?|viviendas?|departamentos?|chalets?)\b", short_norm
        ):
            subrubro = "Cocheras y Otros"
        elif re.search(
            r"\b(locales? comerciales?|locales?|oficinas?|galpones?|galpon|naves?|depositos?|talleres?|campos?|chacras?|quintas?|fraccion rural|hectareas?|has\.|estancias?|hoteles?|fondo de comercio)\b",
            short_norm,
        ):
            subrubro = "Locales, Galpones y Campos"
        elif re.search(
            r"\b(departamentos?|deptos?|ph\b|p\.h\.|propiedad horizontal|duplex|triplex|monoambientes?|semipisos?|pisos?)\b",
            short_norm,
        ) and not re.search(r"\b(casas?|terrenos? baldios?|lotes? baldios?)\b", short_norm):
            subrubro = "Departamentos y PH"
        elif re.search(
            r"\b(lotes?|terrenos?|baldios?|fraccion de tierra|fraccion de terreno|parcelas?|manzanas?)\b",
            short_norm,
        ) and not re.search(r"\b(casas?|viviendas?|chalets?|edificios?|departamentos?)\b", short_norm):
            subrubro = "Terrenos y Lotes"
        elif re.search(r"\b(casas?|viviendas?|chalets?|fincas?|duplex|residencias?|edificios?)\b", text_norm):
            subrubro = "Casas y Viviendas"
        elif re.search(r"\b(lotes?|terrenos?|baldios?|parcelas?)\b", text_norm):
            subrubro = "Terrenos y Lotes"
        elif re.search(r"\b(departamentos?|deptos?|propiedad horizontal)\b", text_norm):
            subrubro = "Departamentos y PH"
        elif re.search(r"\b(locales?|galpones?|galpon|campos?|rural|hectareas?)\b", text_norm):
            subrubro = "Locales, Galpones y Campos"
        else:
            subrubro = "Casas y Viviendas"

        # Ocupación (siempre verificar desocupado antes que ocupado)
        if re.search(r"\bdesocupad[oa]s?\b", text_norm):
            ocupacion = "Desocupado"
        elif re.search(r"\bocupad[oa]s?\b", text_norm):
            ocupacion = "Ocupado"
        else:
            ocupacion = "Sin especificar"

        # Dominio (100% vs porcentaje / derechos)
        has_partial_pct = bool(
            re.search(r"(?:^|[\s(])(?!100\s*%)(?:[1-9]\d?(?:[.,]\d+)?\s*%|1/[234568]|2/3|3/4)(?:$|[\s).,;])", text_norm)
        )
        has_partial_words = bool(
            re.search(
                r"\b(parte indivisa|partes indivisas|derechos y acciones|acciones y derechos|derechos hereditarios|nuda propiedad|mitad indivisa|condominio)\b",
                text_norm,
            )
        )
        if has_partial_words or (has_partial_pct and not re.search(r"(?:^|[\s(])100\s*%", text_norm)):
            dominio = "Porcentaje / Derechos"
        else:
            dominio = "100% Dominio"

    else:
        if re.search(
            r"\b(maquina|maquinaria|torno|compresor|autoelevador|generador|motor|bomba|soldadora|guillotina|prensa|agricola|industrial|herramienta|balanza|heladera comercial)\b",
            text_norm,
        ):
            subrubro = "Maquinaria e Industria"
        else:
            subrubro = "Electrónica, Mobiliario y Varios"

    # 3. Departamento Judicial y Zona Prioritaria (según fuente SCBA o CSJN)
    source = item.get("source") or "SCBA"
    item["source"] = source
    item["uid"] = f"{source}-{item['id']}"

    if source == "CSJN":
        from csjn_scraper import evaluate_csjn_priority, extract_csjn_court_prefix

        depto_code = extract_csjn_court_prefix(item.get("code", ""))
        depto_display = jud.get("departamento_judicial") or (f"Federal ({depto_code})" if depto_code else "Federal (CSJN)")
        prio_level, prio_label, prio_city = evaluate_csjn_priority(item)
    else:
        depto_code, depto_name = extract_dept_from_code(item.get("code", ""))
        if jud.get("departamento_judicial"):
            depto_display = jud["departamento_judicial"].title()
        else:
            depto_display = depto_name

        # Construir dict temporal con departamento_judicial para evaluar prioridad geográfica
        zone_probe = dict(item)
        probe_jud = dict(jud)
        if not probe_jud.get("departamento_judicial") and depto_name != "Sin especificar":
            probe_jud["departamento_judicial"] = depto_name
        zone_probe["judicial"] = probe_jud
        prio_level, prio_label, prio_city = evaluate_zone_priority(zone_probe)

    # 4. Moneda y evolución de pujas
    currency_sym = (item.get("lot_currency_symbol") or "").upper()
    if (
        re.search(r"\b(dolares|dolar|u\$s|usd)\b", text_norm)
        or "U$S" in currency_sym
        or "USD" in currency_sym
    ):
        currency = "USD"
    else:
        currency = "ARS"

    base_val = float(item.get("base_value") or 0.0)
    reserve_val = float(item.get("reserve_price") or 0.0)
    if base_val > 0:
        initial_price = base_val
        price_type = "Con Base"
    elif reserve_val > 0:
        initial_price = reserve_val
        price_type = "Precio de Reserva"
    else:
        initial_price = 0.0
        price_type = "Sin Base"

    current_or_final = float(item.get("actual_bid_amount") or 0.0)
    bids_count = int(item.get("bids_count") or 0)
    status = int(item.get("status") or 0)
    sold = bool(status == 5 and bids_count > 0 and current_or_final > 0)

    increase_amount = 0.0
    increase_pct: Optional[float] = None
    multiplier: Optional[float] = None

    if initial_price > 0 and current_or_final > 0 and (bids_count > 0 or current_or_final > initial_price):
        increase_amount = max(0.0, round(current_or_final - initial_price, 2))
        if current_or_final >= initial_price:
            increase_pct = round(((current_or_final - initial_price) / initial_price) * 100.0, 1)
        multiplier = round(current_or_final / initial_price, 2)
    elif initial_price > 0 and bids_count > 0 and current_or_final == initial_price:
        increase_amount = 0.0
        increase_pct = 0.0
        multiplier = 1.0

    item.update(
        {
            "rubro": rubro,
            "subrubro": subrubro,
            "marca": marca,
            "anio": anio,
            "rango_anio": rango_anio,
            "ocupacion": ocupacion,
            "dominio": dominio,
            "depto_codigo": depto_code,
            "departamento_judicial": depto_display,
            "priority_level": prio_level,
            "priority_label": prio_label,
            "priority_city": prio_city,
            "currency": currency,
            "initial_price": initial_price,
            "price_type": price_type,
            "current_or_final_price": current_or_final,
            "bids_count": bids_count,
            "sold": sold,
            "increase_amount": increase_amount,
            "increase_pct": increase_pct,
            "multiplier": multiplier,
        }
    )
    return item


def qs_to_record(raw: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Convierte un objeto de /Auctions/QuickSearch al formato normalizado del dashboard."""
    aid = int(raw["Id"])
    status = int(raw.get("Status") or 0)
    status_map = {
        2: ("Published", "Publicada"),
        3: ("InProgress", "En curso"),
        4: ("Canceled", "Cancelada"),
        5: ("Finalized", "Finalizada"),
    }
    status_raw, status_label = status_map.get(status, ("Unknown", "Desconocida"))

    start_iso, start_disp = parse_dotnet_date(raw.get("StartDate"))
    end_iso, end_disp = parse_dotnet_date(raw.get("EndDate"))
    insc_start_iso, insc_start_disp = parse_dotnet_date(raw.get("StartInscriptionDate"))
    insc_end_iso, insc_end_disp = parse_dotnet_date(raw.get("DeadLineInscriptionDate"))

    thumb = normalize_image_url(raw.get("MainPictureUrl") or "")
    code_raw = (raw.get("Code") or "").strip()
    code_fmt = f"COD. {code_raw}" if code_raw and not code_raw.upper().startswith("COD") else code_raw

    record: Dict[str, Any] = dict(existing) if existing else {}
    record.update(
        {
            "id": aid,
            "code": code_fmt,
            "raw_code": code_raw,
            "status": status,
            "status_raw": status_raw,
            "status_label": status_label,
            "short_title": re.sub(r"\s+", " ", (raw.get("ShortDescription") or "")).strip(),
            "type_id": raw.get("TypeId"),
            "type_name": raw.get("TypeName") or "",
            "lots_count": raw.get("Lots_Count") or 1,
            "thumb_url": thumb or record.get("thumb_url", ""),
            "base_value": raw.get("BaseValue"),
            "reserve_price": raw.get("ReservePrice"),
            "has_initial_value": bool(raw.get("HasInitialValue")),
            "actual_bid_amount": raw.get("ActualBidCurrencyAmount"),
            "actual_bid_currency_str": (raw.get("ActualBidCurrencyAmountCurrency") or "").strip(),
            "bids_count": int(raw.get("BidsCount") or 0),
            "lot_currency_symbol": raw.get("LotCurrencySymbol") or "$",
            "lot_currency_text": raw.get("LotCurrencyText") or "Pesos",
            "start_date_iso": start_iso or record.get("start_date_iso", ""),
            "start_date_disp": start_disp or record.get("start_date_disp", ""),
            "end_date_iso": end_iso or record.get("end_date_iso", ""),
            "end_date_disp": end_disp or record.get("end_date_disp", ""),
            "insc_start_disp": insc_start_disp or record.get("insc_start_disp", ""),
            "insc_end_disp": insc_end_disp or record.get("insc_end_disp", ""),
            "url": f"{BASE_URL}/Auctions/Details/{aid}",
        }
    )
    if not record.get("images") and record.get("thumb_url"):
        record["images"] = [record["thumb_url"]]
    return record


def parse_all_homepage_cards(homepage_html: str) -> List[Dict[str, Any]]:
    """Extrae tarjetas de todas las pestañas de la portada (Publicadas, En curso, Finalizadas, Canceladas)."""
    found: Dict[int, Dict[str, Any]] = {}
    status_to_code = {
        "Published": 2,
        "InProgress": 3,
        "Canceled": 4,
        "Finalized": 5,
    }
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

        cod_m = re.search(r'hCod["\'][^>]*>(.*?)</small>', inner_html, re.DOTALL | re.I)
        code = re.sub(r"<[^>]+>", "", cod_m.group(1)).strip() if cod_m else ""
        raw_code = re.sub(r"^COD\.?\s*", "", code, flags=re.I).strip()

        desc_m = re.search(r'thumbnail-description["\'][^>]*>(.*?)</div>', inner_html, re.DOTALL | re.I)
        short_desc = re.sub(r"<[^>]+>", " ", desc_m.group(1)).strip() if desc_m else ""
        short_desc = re.sub(r"\s+", " ", short_desc)

        img_m = re.search(
            r'b-thumbnail__content__image[^>]*\b(?:data-src|src)=["\']([^"\']+)["\']',
            inner_html,
            re.I,
        )
        thumb = normalize_image_url(img_m.group(1)) if img_m else ""

        found[aid] = {
            "id": aid,
            "status": status_to_code[st_raw],
            "status_raw": st_raw,
            "code": code,
            "raw_code": raw_code,
            "short_title": short_desc,
            "thumb_url": thumb,
            "url": f"{BASE_URL}/Auctions/Details/{aid}",
        }
    return list(found.values())


def enrich_item_from_detail(item: Dict[str, Any]) -> Dict[str, Any]:
    """Enriquece una subasta activa (Status 2 o 3) con imágenes, datos judiciales y montos/fechas."""
    probe = {
        "id": item["id"],
        "code": item.get("code", ""),
        "category": item.get("type_name", "Subasta"),
        "short_title": item.get("short_title", ""),
        "thumb_url": item.get("thumb_url", ""),
        "url": item["url"],
        "status": item.get("status_label", ""),
    }
    detailed = fetch_auction_details(probe)
    item["title"] = detailed.get("title") or item.get("short_title") or ""
    item["long_description"] = detailed.get("long_description") or ""
    if detailed.get("images"):
        item["images"] = detailed["images"]
    item["judicial"] = detailed.get("judicial") or {}
    item["dates_amounts"] = detailed.get("dates_amounts") or {}
    item["detail_enriched"] = True
    item["detail_enriched_status"] = item.get("status")
    return item


def compute_stats(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Calcula estadísticas globales y por subrubro para guiar hasta dónde conviene pujar."""
    finalized = [x for x in items if x.get("status") == 5]
    sold_with_base = [
        x for x in finalized if x.get("sold") and x.get("increase_pct") is not None and x.get("initial_price", 0) > 0
    ]

    def _summarize(subset_all_fin: List[Dict[str, Any]], subset_sold: List[Dict[str, Any]]) -> Dict[str, Any]:
        pcts = sorted([x["increase_pct"] for x in subset_sold if x.get("increase_pct") is not None])
        mults = sorted([x["multiplier"] for x in subset_sold if x.get("multiplier") is not None])
        bids = [x["bids_count"] for x in subset_sold if x.get("bids_count", 0) > 0]

        def _pct(vals: List[float], q: float) -> Optional[float]:
            if not vals:
                return None
            idx = (len(vals) - 1) * q
            lo = int(idx)
            hi = min(lo + 1, len(vals) - 1)
            frac = idx - lo
            return round(vals[lo] * (1 - frac) + vals[hi] * frac, 1)

        total_fin = len(subset_all_fin)
        sold_total = sum(1 for x in subset_all_fin if x.get("sold"))
        return {
            "finalized_total": total_fin,
            "sold_total": sold_total,
            "sold_with_base": len(pcts),
            "sale_rate_pct": round((sold_total / total_fin) * 100.0, 1) if total_fin else 0.0,
            "median_inc_pct": _pct(pcts, 0.5),
            "p25_inc_pct": _pct(pcts, 0.25),
            "p75_inc_pct": _pct(pcts, 0.75),
            "mean_inc_pct": round(sum(pcts) / len(pcts), 1) if pcts else None,
            "median_multiplier": round(mults[len(mults) // 2], 2) if mults else None,
            "avg_bids": round(sum(bids) / len(bids), 1) if bids else 0.0,
        }

    by_subrubro: Dict[str, Any] = {}
    subrubros = sorted({x.get("subrubro", "") for x in items if x.get("subrubro")})
    for sr in subrubros:
        sr_fin = [x for x in finalized if x.get("subrubro") == sr]
        sr_sold = [x for x in sold_with_base if x.get("subrubro") == sr]
        by_subrubro[sr] = _summarize(sr_fin, sr_sold)

    return {
        "global": _summarize(finalized, sold_with_base),
        "by_subrubro": by_subrubro,
    }


def generate_dashboard_data(enrich_active: bool = True, max_new_csjn_finalized: int = 160) -> Dict[str, Any]:
    """Ejecuta la recolección completa (SCBA + CSJN CABA/PBA) y escribe data/subastas_data.json y .js."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Cargar histórico existente por uid ("SCBA-<id>" o "CSJN-<id>")
    existing_by_uid: Dict[str, Dict[str, Any]] = {}
    if DATA_JSON_PATH.exists():
        try:
            prev = json.loads(DATA_JSON_PATH.read_text(encoding="utf-8"))
            for row in prev.get("items", []):
                if isinstance(row, dict) and "id" in row:
                    src = row.get("source") or "SCBA"
                    uid = row.get("uid") or f"{src}-{int(row['id'])}"
                    row["source"] = src
                    row["uid"] = uid
                    existing_by_uid[uid] = row
            logger.info("Histórico previo cargado: %d subastas.", len(existing_by_uid))
        except Exception as exc:
            logger.warning("No se pudo leer histórico previo (%s), iniciando desde cero.", exc)

    # 2. Consultar SCBA (portada + QuickSearch masivo)
    qs_by_id: Dict[int, Dict[str, Any]] = {}
    homepage_cards: List[Dict[str, Any]] = []
    try:
        homepage_html = http_get(BASE_URL + "/")
        homepage_cards = parse_all_homepage_cards(homepage_html)
        logger.info("SCBA portada obtenida: %d tarjetas visibles.", len(homepage_cards))
    except Exception as exc:
        logger.warning("No se pudo consultar la portada SCBA: %s", exc)

    for idx, term in enumerate(QUICKSEARCH_TERMS, start=1):
        try:
            results = quick_search(term)
            for item in results:
                aid = int(item["Id"])
                qs_by_id[aid] = item
        except Exception as exc:
            logger.warning("SCBA QuickSearch fallo para '%s': %s", term, exc)
        if idx % 15 == 0:
            time.sleep(0.2)

    logger.info("SCBA QuickSearch masivo completado: %d subastas únicas obtenidas.", len(qs_by_id))

    missing_codes = {
        c["raw_code"]
        for c in homepage_cards
        if c["id"] not in qs_by_id and c.get("raw_code")
    }
    for raw_code in sorted(missing_codes):
        try:
            for item in quick_search(raw_code):
                qs_by_id[int(item["Id"])] = item
        except Exception as exc:
            logger.warning("SCBA QuickSearch por código '%s' falló: %s", raw_code, exc)

    # 3. Combinar histórico + nuevos resultados SCBA
    merged: Dict[str, Dict[str, Any]] = {uid: dict(row) for uid, row in existing_by_uid.items()}

    for aid, qs_item in qs_by_id.items():
        uid = f"SCBA-{aid}"
        rec = qs_to_record(qs_item, existing=merged.get(uid))
        rec["source"] = "SCBA"
        rec["uid"] = uid
        merged[uid] = rec

    for card in homepage_cards:
        aid = card["id"]
        uid = f"SCBA-{aid}"
        if uid not in merged:
            merged[uid] = {
                "id": aid,
                "source": "SCBA",
                "uid": uid,
                "code": card.get("code", ""),
                "raw_code": card.get("raw_code", ""),
                "status": card["status"],
                "status_raw": card["status_raw"],
                "status_label": {
                    2: "Publicada",
                    3: "En curso",
                    4: "Cancelada",
                    5: "Finalizada",
                }.get(card["status"], "Publicada"),
                "short_title": card.get("short_title", ""),
                "thumb_url": card.get("thumb_url", ""),
                "images": [card["thumb_url"]] if card.get("thumb_url") else [],
                "url": card["url"],
                "bids_count": 0,
            }

    # 4. Enriquecer subastas activas SCBA (Publicadas y En curso) si no tienen detalle cacheado
    if enrich_active:
        active_to_enrich = [
            row
            for row in merged.values()
            if row.get("source") == "SCBA" and row.get("status") in (2, 3) and not row.get("detail_enriched")
        ]
        logger.info("SCBA: enriqueciendo %d subastas activas nuevas sin cache...", len(active_to_enrich))
        for idx, row in enumerate(active_to_enrich, start=1):
            try:
                enrich_item_from_detail(row)
                if idx % 10 == 0:
                    logger.info("  SCBA enriquecidas %d/%d...", idx, len(active_to_enrich))
            except Exception as exc:
                logger.warning("No se pudo enriquecer SCBA #%d: %s", row["id"], exc)

    # 5. Consultar CSJN (Subastas Federales - solo PBA y CABA)
    try:
        from csjn_scraper import (
            discover_csjn_all_ids,
            fetch_csjn_details_batch,
            is_pba_or_caba,
        )

        csjn_id_status, csjn_hints = discover_csjn_all_ids()
        to_fetch_active: List[Tuple[int, int, Optional[Dict[str, Any]]]] = []
        to_fetch_fin: List[Tuple[int, int, Optional[Dict[str, Any]]]] = []

        for aid, st in sorted(csjn_id_status.items(), key=lambda kv: kv[0], reverse=True):
            if st == 4:
                continue
            uid = f"CSJN-{aid}"
            cached = merged.get(uid)
            # Re-descargar siempre activas (para actualizar pujas en curso) o las que no estén cacheadas
            if st in (2, 3):
                to_fetch_active.append((aid, st, csjn_hints.get(aid)))
            elif st == 5:
                if not cached or cached.get("status") != 5 or not cached.get("detail_enriched"):
                    to_fetch_fin.append((aid, st, csjn_hints.get(aid)))

        to_fetch = to_fetch_active + to_fetch_fin[:max_new_csjn_finalized]
        logger.info(
            "CSJN: descargando %d fichas (%d activas, %d finalizadas nuevas)...",
            len(to_fetch),
            len(to_fetch_active),
            min(len(to_fetch_fin), max_new_csjn_finalized),
        )
        csjn_fetched = fetch_csjn_details_batch(to_fetch, max_workers=4)
        kept_csjn = 0
        skipped_interior = 0
        for det in csjn_fetched:
            if is_pba_or_caba(det):
                merged[det["uid"]] = det
                kept_csjn += 1
            else:
                # Si antes estaba cacheada pero resultó ser del interior, la excluimos
                merged.pop(det["uid"], None)
                skipped_interior += 1
        logger.info(
            "CSJN procesadas: %d guardadas (CABA/PBA), %d descartadas (interior del país).",
            kept_csjn,
            skipped_interior,
        )
    except Exception as exc:
        logger.warning("No se pudo actualizar CSJN en el dashboard: %s", exc)

    # 6. Clasificar y calcular métricas sobre todo el dataset (excluimos canceladas)
    final_items: List[Dict[str, Any]] = []
    canceled_count = 0
    for row in merged.values():
        if row.get("status") == 4:
            canceled_count += 1
            continue
        classified = classify_auction(row)
        final_items.append(classified)

    # Orden por prioridad geográfica y luego ID más reciente
    final_items.sort(key=lambda x: (x.get("priority_level", 3), -int(x["id"])))

    now_ar = datetime.now(AR_TZ)
    stats = compute_stats(final_items)

    counts = {
        "total": len(final_items),
        "in_progress": sum(1 for x in final_items if x.get("status") == 3),
        "published": sum(1 for x in final_items if x.get("status") == 2),
        "finalized": sum(1 for x in final_items if x.get("status") == 5),
        "canceled_excluded": canceled_count,
        "by_source": {
            "SCBA": sum(1 for x in final_items if x.get("source") == "SCBA"),
            "CSJN": sum(1 for x in final_items if x.get("source") == "CSJN"),
        },
    }

    payload = {
        "generated_at": now_ar.isoformat(timespec="seconds"),
        "generated_at_disp": now_ar.strftime("%d/%m/%Y %H:%M") + " hs",
        "counts": counts,
        "stats": stats,
        "items": final_items,
    }

    json_str = json.dumps(payload, ensure_ascii=False, indent=2)
    DATA_JSON_PATH.write_text(json_str, encoding="utf-8")
    DATA_JS_PATH.write_text(f"window.SUBASTAS_DATA = {json_str};\n", encoding="utf-8")
    logger.info(
        "Dataset generado: %d total (SCBA=%d, CSJN=%d | %d en curso, %d publicadas, %d finalizadas) -> %s",
        counts["total"],
        counts["by_source"]["SCBA"],
        counts["by_source"]["CSJN"],
        counts["in_progress"],
        counts["published"],
        counts["finalized"],
        DATA_JSON_PATH,
    )
    return payload


if __name__ == "__main__":
    generate_dashboard_data(enrich_active=True)
