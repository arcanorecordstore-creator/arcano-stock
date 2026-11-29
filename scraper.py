"""Scraping de paginas de tiendas online de vinilos.

Estrategia:
- Usa cloudscraper para esquivar la proteccion anti-bot de Cloudflare.
- Parsea con BeautifulSoup la estructura real de Deejay.de:
  - Meta tags (og:title, og:image, og:description) como fuente principal.
  - h1/h2/h3 para artista, titulo y sello.
  - Texto plano con regex para precio, formato, release date.
  - Listas con items "A1: ..." para tracklist.
- Devuelve un dict con la misma estructura que vision.py.
"""
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import cloudscraper
from bs4 import BeautifulSoup


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

REQUEST_TIMEOUT = 25
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_COVER_BYTES = 8 * 1024 * 1024

ALLOWED_DOMAINS = {"deejay.de", "www.deejay.de"}

# Rotulos de deejay.de que aparecen como "estilo" pero no son generos musicales
NO_GENEROS = {"news", "all", "vinyl only", "repress", "exclusive", "limited", "180g",
              "charts", "sale", "pop", "hip-hop", "equipment", "fashion", "pop & rock",
              "novedades", "neuheiten", "nouveautes", "nouveautés", "novita", "novità"}

# Precio de venta sugerido: MISMA cuenta que el Drop Hunter (static/app.js):
#   (costo EUR + envio/comision) x cambio + margen, redondeado a 50 (mitad para arriba)
#   Ej: 13,87 EUR -> 16,37 -> $818,5 -> $1.318,5 -> $1.300
PRECIO_ENVIO_COMISION_EUR = 2.5
PRECIO_TC_UYU_POR_EUR = 50
PRECIO_MARGEN_UYU = 500
PRECIO_REDONDEO_UYU = 50

_VARIOS = ("various", "various artists", "v.a.", "v/a", "va", "varios")


def precio_sugerido_uyu(costo_eur):
    """Precio de venta sugerido en pesos a partir del costo en euros (0 si no hay costo)."""
    try:
        c = float(costo_eur or 0)
    except (TypeError, ValueError):
        return 0
    if c <= 0:
        return 0
    import math
    bruto = (c + PRECIO_ENVIO_COMISION_EUR) * PRECIO_TC_UYU_POR_EUR + PRECIO_MARGEN_UYU
    return int(math.floor(bruto / PRECIO_REDONDEO_UYU + 0.5) * PRECIO_REDONDEO_UYU)


# ---- Tracks: mismas reglas que el Drop Hunter (deejay_scraper.py) ----

def _split_artist_title(text):
    """'Artista - Titulo' -> ('Artista', 'Titulo'). Acepta -, – y —, y el formato con
    comillas de algunos compilados: 'Hardsoul featuring Ron Carroll ‘Back Together’ (Mix)'.
    Si no hay separador devuelve ('', texto)."""
    text = (text or "").strip()
    m = re.match(r"^(.+?)\s+(?:‘(.+)’|“(.+)”|\"(.+)\")(.*)$", text)
    if m and " - " not in text and " – " not in text:
        artist = m.group(1).strip()
        quoted = (m.group(2) or m.group(3) or m.group(4) or "").strip()
        title = (quoted + " " + m.group(5).strip()).strip()
        if artist and quoted:
            return artist, title
    for sep in (" – ", " — ", " - "):
        if sep in text:
            a, b = text.split(sep, 1)
            if a.strip() and b.strip():
                return a.strip(), b.strip()
    return "", text


def _artist_tokens(s):
    """'Aline Umber, AGELESS & X feat. Y' -> {'aline umber', 'ageless', 'x', 'y'}"""
    parts = re.split(r"\s*(?:,|&|/|\bfeat\.?|\bft\.?|\bvs\.?|\bx\b|\band\b)\s*",
                     s or "", flags=re.IGNORECASE)
    return {p.strip().lower() for p in parts if p.strip()}


def _fix_swapped_tracks(tracks, header):
    """Si el sello cargo el tracklist como 'Titulo - Artista', lo da vuelta. Decide por
    MAYORIA comparando con los artistas del disco (en 'Various' no hay con que comparar)."""
    hdr = _artist_tokens(header)
    if not hdr or (header or "").strip().lower() in _VARIOS:
        return
    swap = keep = 0
    for t in tracks:
        if not t.get("artista"):
            continue
        izq = len(_artist_tokens(t["artista"]) & hdr)
        der = len(_artist_tokens(t["titulo"]) & hdr)
        if der > izq:
            swap += 1
        elif izq > der:
            keep += 1
    if swap > keep:
        for t in tracks:
            if t.get("artista"):
                t["artista"], t["titulo"] = t["titulo"], t["artista"]


def _fix_duplicate_sides(tracks):
    """Si deejay repite un lado por error (dos 'A1'), el repetido pasa al siguiente
    libre (A1 -> A2 -> A3...). Antes ese track se perdia."""
    usados = {t["lado"] for t in tracks if t.get("lado")}
    vistos = set()
    for t in tracks:
        s = t.get("lado")
        if s and s in vistos:
            m = re.match(r"^([A-Za-z]*)(\d+)$", s)
            if m:
                n = int(m.group(2)) + 1
                while f"{m.group(1)}{n}" in usados:
                    n += 1
                s = f"{m.group(1)}{n}"
                usados.add(s)
                t["lado"] = s
        vistos.add(s)


def deejay_audio_url(disco_id, letra):
    """Direccion del MP3 de muestra de un tema (la misma que arma el reproductor de
    deejay: /streamit/<penultimo digito>/<ultimo digito>/<id><letra>.mp3)."""
    d = str(disco_id)
    return f"https://www.deejay.de/streamit/{d[-2]}/{d[-1]}/{d}{letra}.mp3"


MAX_AUDIO_BYTES = 30 * 1024 * 1024


def download_audio(url, dest_path):
    """Baja el MP3 de muestra de un tema. Devuelve True si quedo un audio valido.
    Desde Render deejay suele bloquearlo (Cloudflare): para eso esta el boton de
    favoritos, que lo baja el Chrome de Facundo."""
    try:
        sc = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "desktop": True})
        r = sc.get(url, timeout=REQUEST_TIMEOUT,
                   headers={"User-Agent": USER_AGENT, "Referer": "https://www.deejay.de/"})
        ct = (r.headers.get("content-type") or "").lower()
        if r.status_code != 200 or not ct.startswith("audio") or len(r.content) < 10000 \
                or len(r.content) > MAX_AUDIO_BYTES:
            return False
        with open(dest_path, "wb") as fh:
            fh.write(r.content)
        return True
    except Exception:
        return False


def armar_tracklist_texto(tracks):
    """Lineas 'A1. Artista - Titulo' (o 'A1. Titulo' sin artista), como las arma la API
    del Drop Hunter."""
    lineas = []
    for i, t in enumerate(tracks):
        pref = f"{t.get('lado')}. " if t.get("lado") else f"{i + 1}. "
        lineas.append(pref + (f"{t['artista']} - {t['titulo']}" if t.get("artista") else (t.get("titulo") or "")))
    return "\n".join(lineas)


def generos_mayuscula_inicial(genero):
    """'HOUSE - DEEP HOUSE' -> 'House - Deep House' (decision de Facundo, nov-2026: las
    fichas nuevas con mayuscula inicial). Siglas conocidas quedan en mayusculas.
    Si ya viene con mayusculas y minusculas, no se toca."""
    if not genero or genero != genero.upper():
        return genero
    siglas = {"UK", "US", "USA", "IDM", "EBM", "DJ", "EP", "LP", "UKG", "R&B", "2-STEP", "DNB", "D&B"}

    def _pal(w):
        if w.upper() in siglas:
            return w.upper()
        return "-".join(p[:1].upper() + p[1:].lower() for p in w.split("-"))
    return " ".join(_pal(w) for w in genero.split(" "))

# Encabezados para pedir la pagina. SIN "br" (Brotli): desde oct-2026 deejay.de
# responde comprimido en Brotli si lo anunciamos y, si el servidor no tiene la
# libreria para descomprimirlo, llega basura y no se lee ningun dato.
HEADERS_PAGINA = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-US,en;q=0.9,de;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
}


@dataclass
class ScrapeResult:
    ok: bool
    data: dict = field(default_factory=dict)
    error: Optional[str] = None
    http_status: Optional[int] = None
    raw_html_excerpt: Optional[str] = None


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def is_supported_url(url: str) -> tuple[bool, str]:
    if not url or not isinstance(url, str):
        return False, "URL vacia."
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False, "URL invalida."
    if parsed.scheme not in ("http", "https"):
        return False, "La URL debe empezar con http:// o https://"
    domain = (parsed.netloc or "").lower()
    if not domain:
        return False, "URL invalida (sin dominio)."
    if domain not in ALLOWED_DOMAINS:
        return False, (
            f"Dominio no soportado: {domain}. Solo se soporta deejay.de por ahora. "
            "Para otros sitios usar 'Desde screenshot'."
        )
    return True, domain


def _clean(value):
    if value is None:
        return None
    if isinstance(value, str):
        v = " ".join(value.split())
        return v if v else None
    return value


def _to_int(value):
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        m = re.search(r"\d{4}", str(value))
        return int(m.group(0)) if m else None


def _to_float(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    s = s.replace("€", "").replace("EUR", "").replace("eur", "").strip()
    # Manejar "1.234,56" -> "1234.56"
    if re.match(r"^\d{1,3}(\.\d{3})+,\d+$", s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


# -----------------------------------------------------------------------------
# Parser de Deejay.de (basado en estructura real)
# -----------------------------------------------------------------------------

def _parse_deejay(soup: BeautifulSoup, page_url: str) -> dict:
    """Parser para deejay.de."""
    out = {"source_url": page_url}

    # ---- Meta tags ----
    meta = {}
    for tag in soup.find_all("meta"):
        prop = tag.get("property") or tag.get("name")
        content = tag.get("content")
        if prop and content:
            meta[prop.lower()] = content

    og_title = meta.get("og:title")
    if og_title:
        # Web nueva (oct-2026): "Artista - Titulo / Sello CAT - Vinyl | deejay.de"
        og_title = re.sub(r"\s*\|\s*deejay\.de\s*$", "", og_title, flags=re.IGNORECASE)
    og_image = meta.get("og:image") or meta.get("og:image:secure_url")
    og_description = meta.get("og:description") or meta.get("description")

    # og:title observado:
    #   "Various - Memories. Untold / TAMIZDAT / ТАМИЗДАТ TMZ004 - Vinyl"
    if og_title:
        parts = og_title.split(" - ")
        if len(parts) >= 2:
            out["artista"] = _clean(parts[0])
            rest = " - ".join(parts[1:])

            # Recortar "- Vinyl" al final si esta
            formato_fallback = None
            if rest.endswith(" - Vinyl"):
                formato_fallback = "Vinyl"
                rest = rest[: -len(" - Vinyl")]
            elif " - " in rest:
                # Ultimo segmento puede ser " - LP" o " - 12 Inch"
                last_dash = rest.rsplit(" - ", 1)
                if last_dash[1].strip() and len(last_dash[1].strip()) < 30:
                    formato_fallback = last_dash[1].strip()
                    rest = last_dash[0]

            if " / " in rest:
                slash_parts = rest.split(" / ")
                out["titulo"] = _clean(slash_parts[0])
                # El sello suele ser slash_parts[1] (puede haber variantes en otros idiomas en [2], [3]...)
                if len(slash_parts) >= 2:
                    sello = _clean(slash_parts[1])
                    if sello and len(sello) < 100:
                        # Quitar el catalog number al final si esta pegado
                        # ej: "ТАМИЗДАТ TMZ004" del ultimo segmento
                        out["sello"] = sello
                # Si hay un ultimo segmento con catnum, no nos importa, ya tenemos sello
            else:
                out["titulo"] = _clean(rest)

            if formato_fallback and not out.get("formato"):
                out["formato"] = formato_fallback

    if og_image and not out.get("cover_url"):
        cover = og_image.replace("/l2/", "/xl/")
        out["cover_url"] = cover

    # ---- Web nueva de deejay.de (oct-2026): cada dato en su lugar ----
    #   <h2 class="artist"><a>Artista</a></h2>
    #   <h1 class="pd-title" itemprop="inalbum name">Titulo</h1>
    #   <span class="musiclabel"><strong>CAT001</strong><br><a>Sello</a></span>
    #   <span class="medium disc1">12inch</span>
    #   <span class="date-full">11.08.2026</span>
    #   <div class="pd-styles" itemprop="genre"><a class="style-main">House</a><a class="style-sub">..</a>
    #   <a class="track"><b class="track-pos">A1</b>..<span class="track-title">Titulo</span></a>
    #   <div class="kaufen"><span class="price">11,56 &euro;</span>
    titulo_de_h1 = False
    h1 = soup.find(attrs={"itemprop": "inalbum name"}) or soup.select_one("h1.pd-title")
    if h1:
        t = _clean(h1.get_text())
        if t and len(t) < 200:
            out["titulo"] = t           # completo: "Tema A / Tema B" y "15/16/17" quedan enteros
            titulo_de_h1 = True
    # El h2.artist de ESTE disco es el que va pegado al h1 del titulo (la pagina tiene
    # otros h2.artist de discos recomendados). Se lee el texto tal cual, con sus
    # separadores ("Speed X Frequency", "Stardust / Pepe Bradock"), sin el boton
    # "add artist to watchlist".
    h2 = None
    _h1t = soup.select_one("h1.pd-title")
    if _h1t:
        _prev = _h1t.find_previous_sibling("h2")
        if _prev is not None and "artist" in (_prev.get("class") or []):
            h2 = _prev
    h2 = h2 or soup.select_one("h2.artist")
    if h2:
        import copy as _copy
        _h2 = _copy.copy(h2)
        for _x in _h2.select(".addartist, .watchIt"):
            _x.decompose()
        nombre = _clean(_h2.get_text(" "))
        if nombre and len(nombre) < 200:
            # El encabezado manda sobre el og:title: con varios artistas el og se lee mal.
            out["artista"] = nombre
    # Sello y catalogo POR SEPARADO (como el Drop Hunter, decision de Facundo nov-2026):
    #   <span class="musiclabel"><strong>CAT001</strong><br><a>Sello</a></span>
    # Respaldo: el JSON-LD de la pagina (brand = sello, mpn = catalogo).
    ml = soup.select_one("span.musiclabel")
    if ml:
        nombre = ml.find("a")
        cat = ml.find("strong")
        if nombre and _clean(nombre.get_text()) and len(_clean(nombre.get_text())) < 100:
            out["sello"] = _clean(nombre.get_text())
        if cat and _clean(cat.get_text()) and len(_clean(cat.get_text())) < 60:
            out["catalogo"] = _clean(cat.get_text())
    if not ml or not out.get("catalogo"):
        import json as _json
        for sc in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                ld = _json.loads(sc.string or sc.get_text() or "")
            except Exception:
                continue
            for obj in (ld if isinstance(ld, list) else [ld]):
                if not isinstance(obj, dict) or obj.get("@type") != "Product":
                    continue
                marca = obj.get("brand")
                marca = marca.get("name") if isinstance(marca, dict) else marca
                if marca and not ml:
                    out["sello"] = _clean(str(marca))
                if obj.get("mpn") and not out.get("catalogo"):
                    out["catalogo"] = _clean(str(obj.get("mpn")))
    pr = soup.select_one("div.kaufen span.price") or soup.select_one(".kaufen .price")
    if pr:
        val = _to_float(pr.get_text(" "))
        if val and 0.5 <= val <= 500:
            out["costo_eur"] = val
    df = soup.select_one("span.date-full")
    if df:
        m = re.search(r"\d{1,2}\.\d{1,2}\.(\d{4})", df.get_text())
        if m:
            out["anio"] = _to_int(m.group(1))
    med = soup.select_one("span.medium")
    if med:
        medio = (_clean(med.get_text()) or "").lower().replace(" ", "")
        # Se guarda "Vinyl" como siempre; solo los formatos chicos se distinguen
        if medio.startswith("7inch"):
            out["formato"] = '7"'
        elif medio.startswith("10inch"):
            out["formato"] = '10"'
    bloque_gen = soup.select_one("div.pd-styles") or soup.find(attrs={"itemprop": "genre"})
    if bloque_gen:
        links = bloque_gen.select("a.style-main, a.style-sub") or bloque_gen.find_all("a")
        generos = []
        for a in links:
            g = _clean(a.get_text())
            if g and g.lower() not in NO_GENEROS and len(g) <= 30 and g not in generos:
                generos.append(g)
        if generos:
            out["genero"] = " - ".join(generos[:6])
    # Tracks: SOLO los de este disco. Los de "Combina con" (otros discos recomendados)
    # tambien son a.track, pero su id es tipTrack_<otro> o playTrack_<otro id>.
    _m_id = re.search(r"__(\d+)(?:/|$)", meta.get("og:url") or page_url or "")
    disco_id = _m_id.group(1) if _m_id else None
    anclas = soup.select("a.track")
    if disco_id and any((a.get("id") or "").startswith(f"playTrack_{disco_id}_") for a in anclas):
        anclas = [a for a in anclas if (a.get("id") or "").startswith(f"playTrack_{disco_id}_")]
    else:
        anclas = [a for a in anclas if not (a.get("id") or "").startswith("tipTrack_")]
    tracks, ids_vistos = [], set()
    for a in anclas:
        tit = a.select_one(".track-title")
        if not tit:
            continue
        clave = a.get("id") or f"n{len(tracks)}"
        if clave in ids_vistos:
            continue
        ids_vistos.add(clave)
        txt = _clean(tit.get_text())
        if not txt:
            continue
        pos = a.select_one(".track-pos")
        lado = _clean(pos.get_text()) if pos else None
        artista, titulo = _split_artist_title(txt)
        tr = {"lado": lado, "artista": artista or None, "titulo": titulo}
        # Audio de muestra de deejay: playTrack_<disco>_<letra> -> /streamit/.../<disco><letra>.mp3
        _ma = re.match(r"playTrack_(\d+)_([a-z0-9]+)$", a.get("id") or "")
        if _ma:
            tr["dj_audio_key"] = _ma.group(2)
            tr["dj_audio_url"] = deejay_audio_url(_ma.group(1), _ma.group(2))
        tracks.append(tr)
    if tracks:
        tracks = tracks[:20]
        _fix_duplicate_sides(tracks)
        _fix_swapped_tracks(tracks, out.get("artista") or "")
        # Disco de UN artista: deejay trae solo el titulo de cada tema -> artista del disco
        if out.get("artista") and out["artista"].strip().lower() not in _VARIOS:
            for t in tracks:
                if not t.get("artista"):
                    t["artista"] = out["artista"]
        for i, t in enumerate(tracks):
            t["posicion"] = i
        out["tracks"] = tracks
        out["tracklist"] = armar_tracklist_texto(tracks)

    # ---- Precio desde meta tags (mas confiable que el texto) ----
    # Deejay/OpenGraph suele exponer product:price:amount
    for price_key in ("product:price:amount", "og:price:amount", "twitter:data1"):
        if out.get("costo_eur"):
            break
        raw = meta.get(price_key)
        if raw:
            val = _to_float(raw)
            if val and 0.5 <= val <= 500:
                out["costo_eur"] = val

    # ---- Tracklist desde meta description ----
    if og_description and not out.get("tracklist"):
        track_matches = re.findall(
            r"\b([ABCDEFGH][12345]):\s*([^\n]+?)(?=\s*(?:[ABCDEFGH][12345]:|$))",
            og_description,
            re.DOTALL,
        )
        if not track_matches:
            track_matches = re.findall(
                r"\b([ABCDEFGH][12345]):\s*([^\n]+)",
                og_description,
            )
        if track_matches:
            lines = []
            for side, text in track_matches:
                text = _clean(text)
                if text:
                    lines.append(f"{side}. {text}")
            if lines:
                out["tracklist"] = "\n".join(lines)

    # ---- h1 / h3 fallback para artista, titulo, sello ----
    h1s = soup.find_all("h1")
    h1_texts = [_clean(h.get_text()) for h in h1s]
    h1_texts = [t for t in h1_texts if t and 1 < len(t) < 200]

    if not out.get("artista") and len(h1_texts) >= 1:
        out["artista"] = h1_texts[0]
    if not out.get("titulo") and len(h1_texts) >= 2:
        out["titulo"] = h1_texts[1]

    if not out.get("sello"):
        h3 = soup.find("h3")
        if h3:
            sello_text = _clean(h3.get_text())
            if sello_text and len(sello_text) < 100:
                out["sello"] = sello_text

    # ---- Texto completo para regex ----
    raw_page_text = soup.get_text(" ", strip=True)
    # Normalizar todos los tipos de espacio (no-break, saltos, tabs) a espacio simple
    page_text = re.sub(r"[\s\u00a0\u202f\u2009\u2007]+", " ", raw_page_text)

    # ---- Precio (EUR) ----
    # Deejay muestra el precio de varias formas posibles:
    #   "13,87 €" / "13,87€" / "€ 13,87" / "EUR 13,87" / "13.87 EUR"
    # El simbolo € puede venir separado por espacios o estar pegado.
    if not out.get("costo_eur"):
        # Lista de patrones en orden de preferencia
        precio_patterns = [
            r"(\d{1,4}[.,]\d{2})\s*€",       # 13,87 €
            r"€\s*(\d{1,4}[.,]\d{2})",       # € 13,87
            r"(\d{1,4}[.,]\d{2})\s*EUR",     # 13,87 EUR
            r"EUR\s*(\d{1,4}[.,]\d{2})",     # EUR 13,87
        ]
        precios_encontrados = []
        for pat in precio_patterns:
            for m in re.finditer(pat, page_text):
                val = _to_float(m.group(1))
                if val and val > 0:
                    precios_encontrados.append(val)
        if precios_encontrados:
            # Tomar el menor precio razonable (suele ser el precio de venta,
            # no totales del carrito ni sumas). Pero filtrar valores absurdos.
            candidatos = [p for p in precios_encontrados if 0.5 <= p <= 500]
            if candidatos:
                out["costo_eur"] = min(candidatos)
            else:
                out["costo_eur"] = precios_encontrados[0]

    # ---- Formato (despues de "Format:") ----
    if not out.get("formato"):
        m = re.search(r"Format:\s*([^\n\r|]+?)(?:\s+Release:|\s+Features:|\s+\d{1,2}[.,]\d{2}\s*€|$)", page_text)
        if m:
            fmt = _clean(m.group(1))
            if fmt and len(fmt) < 50:
                out["formato"] = fmt

    # ---- Anio (despues de "Release:") ----
    if not out.get("anio"):
        m = re.search(r"Release:\s*\d{1,2}[.\-/]\d{1,2}[.\-/](\d{4})", page_text)
        if not m:
            m = re.search(r"Release:\s*(\d{4})[.\-/]\d{1,2}[.\-/]\d{1,2}", page_text)
        if not m:
            m = re.search(r"Release:[^\d]{0,5}(\d{4})", page_text)
        if m:
            out["anio"] = _to_int(m.group(1))

    # ---- Genero (de los chips/links de categoria) ----
    if not out.get("genero") and not soup.select_one("h1.pd-title"):
        genres = []
        # Tomar links a /m_<Cat>/sm_News/substyles_X o /m_<Cat>/sm_News al final del producto
        for link in soup.find_all("a", href=re.compile(r"/m_[^/]+/sm_News(?:/substyles_\d+)?$")):
            txt = _clean(link.get_text())
            if not txt or len(txt) > 30:
                continue
            # Filtrar links de menu principal (que suelen ser los mismos pero en nav superior)
            if txt.lower() in NO_GENEROS:
                continue
            if txt not in genres:
                genres.append(txt)
        if genres:
            # Tomamos los ultimos 5 (los del header se filtran arriba; los del producto quedan al final)
            # Separados por " - " (no coma): el separador de generos que usa Arcano.
            out["genero"] = " - ".join(genres[:6])

    # ---- Tracklist fallback desde lista HTML ----
    if not out.get("tracklist"):
        lines = []
        for li in soup.find_all("li"):
            text = _clean(li.get_text())
            if not text:
                continue
            m = re.match(r"^([ABCDEFGH][12345])\s*[:.]\s*(.+)", text)
            if m:
                side = m.group(1)
                rest = _clean(m.group(2))
                if rest and len(rest) < 200:
                    lines.append(f"{side}. {rest}")
        if lines:
            seen = set()
            uniq = []
            for line in lines:
                if line not in seen:
                    seen.add(line)
                    uniq.append(line)
            out["tracklist"] = "\n".join(uniq[:20])

    # ---- Limpieza final: titulo con "/" residual ----
    if out.get("titulo") and "/" in out["titulo"] and not titulo_de_h1:
        out["titulo"] = _clean(out["titulo"].split("/")[0])

    # Sello que vino del og:title como "Sello CAT001": separar el catalogo si lo tenemos
    if out.get("sello") and out.get("catalogo") and out["sello"].endswith(" " + out["catalogo"]):
        out["sello"] = _clean(out["sello"][: -len(out["catalogo"])])

    if out.get("genero"):
        out["genero"] = generos_mayuscula_inicial(out["genero"])
    # Lo mismo que el Drop Hunter: disco de deejay = nuevo, y precio de venta sugerido
    out.setdefault("condicion", "Nuevo / Sellado")
    if out.get("costo_eur") and not out.get("precio_uyu"):
        out["precio_uyu"] = precio_sugerido_uyu(out["costo_eur"])

    # ---- Formato: refinar si dice "Vinyl" generico (solo en la web vieja: la nueva
    # trae el formato en <span class="medium"> y buscar '12"' en toda la pagina
    # agarraba el de otros discos recomendados) ----
    if (out.get("formato") and out["formato"].lower() in ("vinyl", "excl vinyl")
            and not soup.select_one("span.medium")):
        if "12 Inch" in page_text or '12"' in page_text:
            out["formato"] = '12"'
        elif "7 Inch" in page_text or '7"' in page_text:
            out["formato"] = '7"'

    return out


# -----------------------------------------------------------------------------
# Descarga de portada
# -----------------------------------------------------------------------------

def download_cover(url: str, dest_dir: str) -> Optional[str]:
    if not url:
        return None
    try:
        scraper = cloudscraper.create_scraper()
        resp = scraper.get(
            url,
            headers={"User-Agent": USER_AGENT, "Referer": "https://www.deejay.de/"},
            timeout=REQUEST_TIMEOUT,
            stream=True,
        )
        if resp.status_code != 200:
            return None
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "image" not in content_type:
            return None

        ext = ".jpg"
        if "png" in content_type:
            ext = ".png"
        elif "gif" in content_type:
            ext = ".gif"
        elif "webp" in content_type:
            ext = ".webp"

        filename = f"cover_{uuid.uuid4().hex[:12]}{ext}"
        dest_path = os.path.join(dest_dir, filename)
        os.makedirs(dest_dir, exist_ok=True)

        total = 0
        with open(dest_path, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    total += len(chunk)
                    if total > MAX_COVER_BYTES:
                        fh.close()
                        os.remove(dest_path)
                        return None
                    fh.write(chunk)

        if total == 0:
            os.remove(dest_path)
            return None

        return filename
    except Exception:
        return None


# -----------------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------------

def scrape_url(url: str) -> ScrapeResult:
    url = (url or "").strip()
    ok, domain_or_msg = is_supported_url(url)
    if not ok:
        return ScrapeResult(ok=False, error=domain_or_msg)

    try:
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "desktop": True}
        )
        resp = scraper.get(url, headers=HEADERS_PAGINA, timeout=REQUEST_TIMEOUT)
    except cloudscraper.exceptions.CloudflareChallengeError:
        return ScrapeResult(
            ok=False,
            error=(
                "Cloudflare bloqueo el acceso a la pagina. "
                "Usar 'Desde screenshot' como alternativa."
            ),
        )
    except Exception as e:
        return ScrapeResult(ok=False, error=f"Error de red: {type(e).__name__}: {e}")

    if resp.status_code == 403:
        return ScrapeResult(
            ok=False,
            http_status=403,
            error=(
                "El sitio rechazo el acceso (403). Probablemente Cloudflare. "
                "Usar 'Desde screenshot' como alternativa."
            ),
        )
    if resp.status_code == 404:
        return ScrapeResult(ok=False, http_status=404, error="La pagina no existe (404).")
    if resp.status_code != 200:
        return ScrapeResult(
            ok=False,
            http_status=resp.status_code,
            error=f"El sitio devolvio status HTTP {resp.status_code}.",
        )

    return parse_html(resp.text or "", url)


def parse_html(html: str, url: str = "") -> ScrapeResult:
    """Lee la pagina de un disco de deejay.de que YA tenemos (la manda el Chrome de
    Facundo con el boton 'Enviar a Arcano': desde nov-2026 deejay bloquea a los
    programas, pero no a su navegador). Mismo resultado que scrape_url."""
    html = html or ""
    if len(html) > MAX_HTML_BYTES:
        html = html[:MAX_HTML_BYTES]
    if not url:
        m = re.search(r'property="og:url"\s+content="([^"]+)"', html) or \
            re.search(r'content="([^"]+)"\s+property="og:url"', html)
        url = m.group(1) if m else ""

    lower_html = html.lower()
    if "cf-challenge" in lower_html or "just a moment" in lower_html or "checking your browser" in lower_html:
        return ScrapeResult(
            ok=False,
            error=(
                "La pagina devolvio un desafio anti-bot de Cloudflare. "
                "Usar 'Desde screenshot' como alternativa."
            ),
        )

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as e:
        return ScrapeResult(ok=False, error=f"No se pudo parsear el HTML: {e}")

    data = _parse_deejay(soup, url)
    data["source_url"] = url

    campos_clave = ["artista", "titulo", "sello", "costo_eur"]
    presentes = sum(1 for k in campos_clave if data.get(k))
    if presentes >= 3:
        data["confianza"] = "alta"
    elif presentes >= 2:
        data["confianza"] = "media"
    else:
        data["confianza"] = "baja"

    if presentes == 0:
        return ScrapeResult(
            ok=False,
            error=(
                "Se pudo cargar la pagina pero no se extrajo ningun dato util. "
                "Probablemente la estructura del sitio cambio. Usar 'Desde screenshot'."
            ),
            raw_html_excerpt=html[:500],
        )

    return ScrapeResult(ok=True, data=data, http_status=200)


# -----------------------------------------------------------------------------
# Busqueda por artista + titulo
# -----------------------------------------------------------------------------

def search_deejay(artista: str, titulo: str) -> Optional[str]:
    """Busca un disco en deejay.de por artista+titulo.

    Returns:
        URL del primer resultado encontrado, o None si nada matchea / falla.
    """
    if not artista or not titulo:
        return None

    query = f"{artista} {titulo}".strip()
    from urllib.parse import quote_plus
    import unicodedata

    def _norm(txt):
        txt = unicodedata.normalize("NFKD", txt or "").encode("ascii", "ignore").decode().lower()
        return re.sub(r"[^a-z0-9]+", " ", txt).strip()

    # Web nueva (oct-2026): la busqueda va en la direccion -> deejay.de/Artista+Titulo
    # (la vieja "?sb=...&type=Vinyl" ahora muestra la portada y devolvia siempre el
    # primer disco destacado). Si no encuentra con artista+titulo, prueba solo artista.
    palabras_artista = [w for w in _norm(artista).split() if len(w) >= 3] or _norm(artista).split()
    _comunes = {"the", "and", "vol", "ep", "lp", "remix", "remixes", "edit", "mix"}
    palabras_titulo = [w for w in _norm(titulo).split() if len(w) >= 3 and w not in _comunes]
    for intento, q in enumerate((query, artista.strip())):
        search_url = "https://www.deejay.de/" + quote_plus(q)
        try:
            scraper_session = cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "windows", "desktop": True}
            )
            resp = scraper_session.get(search_url, headers=HEADERS_PAGINA, timeout=REQUEST_TIMEOUT)
        except Exception:
            return None
        if resp.status_code != 200:
            continue
        html = resp.text or ""
        if "cf-challenge" in html.lower() or "just a moment" in html.lower():
            return None
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            return None

        # Resultados: links a /<Artista>_<Titulo>_<Cat>_Vinyl__<id> dentro de cada
        # .artikel (los del menu de destacados no cuentan).
        candidatos = []
        for art in soup.select(".artikel"):
            for link in art.find_all("a", href=True):
                href = link["href"]
                if re.search(r"__\d+($|\?)", href) and href not in candidatos:
                    candidatos.append(href)
        # Control: el resultado tiene que tener el nombre del artista y, entre los que
        # lo tienen, gana el que mas palabras del titulo comparte. Buscando solo por
        # artista (2do intento) se exige que coincida el titulo: si no, mejor no traer
        # nada que poner la tapa de OTRO disco del mismo artista.
        mejor, mejor_pts = None, -1
        for href in candidatos:
            h = " " + _norm(href) + " "
            if palabras_artista and not any(f" {w} " in h for w in palabras_artista):
                continue
            pts = sum(1 for w in palabras_titulo if f" {w} " in h)
            if pts > mejor_pts:
                mejor, mejor_pts = href, pts
        if mejor and (intento == 0 or not palabras_titulo or mejor_pts >= 1):
            href = mejor
            if not href.startswith("http"):
                href = "https://www.deejay.de" + href if href.startswith("/") else "https://www.deejay.de/" + href
            return href

    return None


def find_cover_and_year(artista: str, titulo: str, dest_dir: str) -> dict:
    """Busca en Deejay.de un disco por artista+titulo y devuelve:

    {
        "cover_local": "cover_abc.jpg" | None,
        "anio": 2024 | None,
        "found_url": "https://..." | None,
    }
    """
    out = {"cover_local": None, "anio": None, "found_url": None}

    url = search_deejay(artista, titulo)
    if not url:
        return out

    out["found_url"] = url

    # Scrapear la pagina para obtener cover_url y anio
    result = scrape_url(url)
    if not result.ok:
        return out

    data = result.data or {}
    if data.get("anio"):
        out["anio"] = data["anio"]

    cover_url = data.get("cover_url")
    if cover_url:
        local = download_cover(cover_url, dest_dir)
        if local:
            out["cover_local"] = local

    return out
