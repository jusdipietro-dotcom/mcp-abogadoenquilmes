"""MCP server for abogadoenquilmes.

Exposes two surfaces over a single Streamable HTTP MCP endpoint:

1. Jurisprudence — wraps the JurisArgentina FastAPI at juris.automaticialab.com.
   Lets Claude search hundreds of thousands of Argentine court rulings with
   full text (`jurisprudence_stats` returns the current total).

2. Causas — wraps the siteai-app Next.js portal at causas.abogadoenquilmes.com
   via a service-token endpoint (`/api/causas/mcp-list`). Lets Claude inspect
   the user's own active court cases.

Auth: clients must send `Authorization: Bearer $MCP_API_KEY`. The same token
works for every PC that registers this server with Claude Code.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from datetime import date, datetime
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mcp-abogadoenquilmes")

MCP_API_KEY = os.environ.get("MCP_API_KEY", "").strip()
JURIS_API_BASE = os.environ.get("JURIS_API_BASE", "https://juris.automaticialab.com").rstrip("/")
CAUSAS_API_BASE = os.environ.get("CAUSAS_API_BASE", "https://causas.abogadoenquilmes.com").rstrip("/")
CAUSAS_SERVICE_TOKEN = os.environ.get("CAUSAS_SERVICE_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8000"))

if not MCP_API_KEY:
    raise SystemExit("MCP_API_KEY env var is required")


_ALLOWED_HOSTS = [h.strip() for h in os.environ.get(
    "MCP_ALLOWED_HOSTS",
    "mcp.abogadoenquilmes.com,mcp.abogadoenquilmes.com:443",
).split(",") if h.strip()]

mcp = FastMCP(
    "abogadoenquilmes",
    instructions=(
        "Servidor MCP del estudio Di Pietro. Expone búsqueda de jurisprudencia "
        "argentina (cientos de miles de fallos: SAIJ, CSJN, JUBA, SCBA, PJN; el "
        "total actual lo da jurisprudence_stats) y las causas "
        "judiciales activas del usuario en MEV/SCBA. Usá search_jurisprudence "
        "para investigación legal y list_my_cases para revisar el estado de "
        "expedientes propios."
    ),
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_ALLOWED_HOSTS,
        allowed_origins=[f"https://{h.split(':')[0]}" for h in _ALLOWED_HOSTS],
    ),
)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

_juris_client: httpx.AsyncClient | None = None
_causas_client: httpx.AsyncClient | None = None


def _juris() -> httpx.AsyncClient:
    global _juris_client
    if _juris_client is None:
        _juris_client = httpx.AsyncClient(
            base_url=JURIS_API_BASE,
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"User-Agent": "mcp-abogadoenquilmes/1.0"},
        )
    return _juris_client


def _causas() -> httpx.AsyncClient:
    global _causas_client
    if _causas_client is None:
        headers = {"User-Agent": "mcp-abogadoenquilmes/1.0"}
        if CAUSAS_SERVICE_TOKEN:
            headers["Authorization"] = f"Bearer {CAUSAS_SERVICE_TOKEN}"
        _causas_client = httpx.AsyncClient(
            base_url=CAUSAS_API_BASE,
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers=headers,
        )
    return _causas_client


async def _get_json(client: httpx.AsyncClient, path: str, params: dict | None = None) -> Any:
    try:
        resp = await client.get(path, params=params)
    except httpx.RequestError as e:
        raise RuntimeError(f"Network error calling {path}: {e}") from e
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Upstream {resp.status_code} from {path}: {resp.text[:300]}"
        )
    return resp.json()


# ---------------------------------------------------------------------------
# Jurisprudence tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def search_jurisprudence(
    query: str | None = None,
    jurisdiccion: str | None = None,
    materia: str | None = None,
    tribunal: str | None = None,
    fecha_desde: str | None = None,
    fecha_hasta: str | None = None,
    voces: str | None = None,
    fuente: str | None = None,
    page: int = 1,
    per_page: int = 20,
    sort: str = "relevance",
) -> dict:
    """Busca en la base de jurisprudencia argentina (cientos de miles de fallos con texto completo;
    el total actual lo da jurisprudence_stats).

    Combina full-text search en castellano (con stemming + acentos) con filtros
    estructurados. Devuelve resultados paginados + facetas por jurisdicción/materia/fuente.

    Args:
        query: texto a buscar. Soporta comillas para frase exacta, OR, -excluir.
            Ej: '"despido injustificado" indemnización -accidente'.
        jurisdiccion: Nacional, Federal, Provincial, Local, Internacional.
        materia: Civil y Comercial, Penal, Laboral, etc. (15 categorías).
        tribunal: match parcial (ILIKE). Ej: "Cámara Civil Quilmes".
        fecha_desde: YYYY-MM-DD.
        fecha_hasta: YYYY-MM-DD.
        voces: descriptor exacto (ej: "DAÑO MORAL").
        fuente: scba_primera (sentencias de primera instancia PBA, la más grande),
            saij, juba, scba_camara, csjn, pjn, scba_corte, sanjuan.
            SAIJ trae solo el sumario y casi nunca tribunal/materia: filtrar
            por materia o tribunal deja afuera la mayoría de sus fallos.
        page: 1-indexed.
        per_page: 1-100, default 20.
        sort: relevance | fecha_desc | fecha_asc. Si no hay query, ignora relevance.

    Returns:
        { total, total_exact, page, per_page, pages, results: [{id, fuente, tribunal,
        jurisdiccion, materia, fecha, caratula, actor, demandado, voces, url_original,
        sumario, fragmento, relevance}], filters: { jurisdicciones, materias, fuentes } }

        `fragmento` (solo si hay query): hasta dos pasajes del texto completo (o del
        sumario) alrededor de los términos buscados, marcados «así». Sirve para ver
        por qué matchea cada fallo sin abrirlo. Si no tiene marcas, la coincidencia
        está en otro campo (carátula o voces). Es null si no hay query o si el
        cálculo excedió su timeout.

        `total_exact`: true si `total` es un conteo exacto. Si es false, `total` (y
        por lo tanto `pages`) es una estimación del planificador y puede diferir
        mucho del real (pasa sin filtros o si el conteo exacto excede el timeout).
        Los conteos de `filters` siempre son exactos.
    """
    params: dict[str, Any] = {"page": page, "per_page": per_page, "sort": sort}
    if query:
        params["q"] = query
    for k, v in {
        "jurisdiccion": jurisdiccion,
        "materia": materia,
        "tribunal": tribunal,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "voces": voces,
        "fuente": fuente,
    }.items():
        if v:
            params[k] = v
    return await _get_json(_juris(), "/api/search", params)


# Internal columns returned by /api/fallo that are useless (and huge) for clients.
_FALLO_DROP_KEYS = ("tsv_busqueda",)


def _clean_fallo(fallo: dict) -> dict:
    """Drop internal columns and decode `metadata` when it arrives as a JSON string."""
    cleaned = {k: v for k, v in fallo.items() if k not in _FALLO_DROP_KEYS}
    metadata = cleaned.get("metadata")
    if isinstance(metadata, str):
        try:
            cleaned["metadata"] = json.loads(metadata)
        except ValueError:
            pass  # not valid JSON: keep the original string
    return cleaned


@mcp.tool()
async def get_fallo(fallo_id: int) -> dict:
    """Trae un fallo individual con texto completo (descarga on-demand de SAIJ si falta).

    Args:
        fallo_id: ID numérico devuelto por search_jurisprudence (campo `id`).

    Returns:
        Documento completo con texto_completo, sumario, voces, magistrados,
        metadata (objeto), etc.
    """
    fallo = await _get_json(_juris(), f"/api/fallo/{fallo_id}")
    return _clean_fallo(fallo) if isinstance(fallo, dict) else fallo


@mcp.tool()
async def jurisprudence_stats() -> dict:
    """Estadísticas globales de la base de jurisprudencia.

    Returns:
        { total, by_fuente, by_jurisdiccion, by_materia, fecha_min, fecha_max }
    """
    return await _get_json(_juris(), "/api/stats")


# /api/voces hard-limits its answer to this many matches.
VOCES_LIMIT_MAX = 20


@mcp.tool()
async def list_voces(query: str, limit: int = 20) -> Any:
    """Autocompleta voces/descriptores temáticos (ej: 'DAÑO', 'DESPIDO').

    Útil para encontrar el descriptor canónico antes de filtrar con search_jurisprudence.

    Args:
        query: prefijo o substring (min 2 chars).
        limit: cantidad de matches a devolver, 1-20 (máximo 20), default 20.

    Returns:
        Lista de { voz, count } ordenada por count descendente.
    """
    limit = max(1, min(limit, VOCES_LIMIT_MAX))
    data = await _get_json(_juris(), "/api/voces", {"q": query, "limit": limit})
    if isinstance(data, list):
        return data[:limit]
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        return {**data, "results": data["results"][:limit]}
    return data


@mcp.tool()
async def list_jurisprudence_filters() -> dict:
    """Lista todos los valores distintos disponibles para los filtros de search.

    Returns:
        { jurisdicciones, materias, fuentes, tribunales (top), departamentos }
    """
    return await _get_json(_juris(), "/api/filters")


# ---------------------------------------------------------------------------
# Causas tools (siteai-app /api/causas/mcp-list)
# ---------------------------------------------------------------------------

@mcp.tool()
async def list_my_cases(
    search: str | None = None,
    page: int = 1,
    limit: int = 50,
) -> dict:
    """Lista las causas judiciales del estudio (MEV/SCBA + PJN nacional).

    Devuelve los datos generales de cada causa (carátula, expediente, juzgado,
    portal y fechas). No incluye vencimientos (use mis_vencimientos_y_alertas)
    ni audiencias (están en el Google Calendar del estudio).
    Backend: causas-dashboard-mev → tabla `causas` en siteai-db.

    Args:
        search: coincidencia parcial en caratula, nro_expediente, court_name o
            expediente_pjn, sin distinguir mayúsculas ni acentos. Busca en TODAS
            las causas (no solo en la página actual).
        page: 1-indexed.
        limit: 1-200, default 50.

    Returns:
        { causas: [{ id, caratula, nro_expediente, estado, court_name (juzgado),
        set_name, pid_juzgado, nid_causa, fecha_inicio, portal (SCBA|PJN),
        expediente_pjn, ver_causa_url, total_movimientos, ultima_actualizacion,
        procesando_por, ultimo_movimiento_fecha, created_at, updated_at }],
        total, page, limit, pages }. `total` es exacto (con o sin búsqueda).
    """
    if not CAUSAS_SERVICE_TOKEN:
        raise RuntimeError(
            "CAUSAS_SERVICE_TOKEN no configurado en el MCP server."
        )
    params: dict[str, Any] = {"page": page, "limit": limit}
    if search:
        params["search"] = search
    return await _get_json(_causas(), "/api/mcp/causas", params)


# get_my_case post-processing (the upstream API always returns every movement
# with its full ruling text, which can exceed 1M characters for large cases).
MOVIMIENTOS_LIMIT_MAX = 200
TEXTO_PREVIEW_CHARS = 300
_MOV_DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y")


def _parse_mov_fecha(value: Any) -> date | None:
    """Parse a movement date (SCBA uses DD/MM/YYYY); None when unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    # Drop a trailing time component (e.g. "10/12/2026 14:30").
    if " " in text and "/" in text:
        text = text.split(" ", 1)[0]
    for fmt in _MOV_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _mov_id(mov: dict) -> int | None:
    try:
        return int(mov.get("id"))
    except (TypeError, ValueError):
        return None


def _mov_sort_key(mov: dict) -> tuple:
    """Key for reverse sorting: dated first, newest date first, then highest id."""
    fecha = _parse_mov_fecha(mov.get("fecha"))
    mov_id = _mov_id(mov)
    return (
        fecha is not None,
        fecha or date.min,
        mov_id is not None,
        mov_id if mov_id is not None else 0,
    )


# SCBA notification pages are stored with the portal menu (up to "Cerrar Sesión"),
# trailing analytics scripts and sometimes escaped HTML. None of it is the ruling.
_SCBA_CHROME_END = re.compile(r"^Cerrar Sesi.n[ \t]*$", re.MULTILINE)
_CHROME_MAX_POS = 2000  # the portal menu is always at the very top of the page
_SCRIPT_START = "window.dataLayer"
_JS_VAR_LINE = re.compile(r"^var [^\n]*;[ \t]*$", re.MULTILINE)
_NON_TEXT_TAGS = ("style", "script", "head")
_TAG = re.compile(r"</?[a-zA-Z][^<>]*>")  # only tag-shaped spans, never "plazo < 5 ... > 100"
_BLANK_LINES = re.compile(r"\n[ \t]*(?:\n[ \t]*)+")


def _drop_blocks(markup: str, tag: str) -> str:
    """Remove every <tag ...>...</tag> block with plain string search (linear time)."""
    out, pos, lower = [], 0, markup.lower()
    while True:
        start = lower.find(f"<{tag}", pos)
        end = lower.find(f"</{tag}", start) if start != -1 else -1
        close = lower.find(">", end) if end != -1 else -1
        if close == -1:
            out.append(markup[pos:])
            return "".join(out)
        out.append(markup[pos:start])
        pos = close + 1


def _strip_markup(texto: str) -> str:
    markup = html.unescape(texto)
    for tag in _NON_TEXT_TAGS:
        markup = _drop_blocks(markup, tag)
    return _TAG.sub(" ", markup)


def _clean_texto(texto: str) -> str:
    """Remove SCBA portal chrome, page scripts and HTML markup from a movement text."""
    chrome = _SCBA_CHROME_END.search(texto, 0, _CHROME_MAX_POS)
    if chrome and texto[chrome.end():].strip():
        texto = texto[chrome.end():]
    cut = texto.find(_SCRIPT_START)
    if cut != -1 and texto[:cut].strip():
        texto = texto[:cut]
    texto = _JS_VAR_LINE.sub("", texto)
    if "&lt;" in texto:
        texto = _strip_markup(texto)
    return _BLANK_LINES.sub("\n", texto).strip()


def _texto_preview(clean: str, descripcion: Any) -> str:
    """First chars of the ruling body: what follows the movement description, if present."""
    body = clean
    if isinstance(descripcion, str) and descripcion.strip():
        idx = clean.find(descripcion.strip())
        rest = clean[idx + len(descripcion.strip()):] if idx != -1 else ""
        if rest.strip():
            body = rest
    return body.strip()[:TEXTO_PREVIEW_CHARS].strip()


def _with_clean_texto(mov: dict) -> dict:
    """Same movement with `texto` cleaned (full text kept)."""
    return {**mov, "texto": _clean_texto(mov.get("texto") or "")}


def _without_texto(mov: dict) -> dict:
    """Replace the full ruling text with a short preview and its (cleaned) length."""
    clean = _clean_texto(mov.get("texto") or "")
    summary = {k: v for k, v in mov.items() if k != "texto"}
    summary["texto_preview"] = _texto_preview(clean, mov.get("descripcion"))
    summary["texto_chars"] = len(clean)
    return summary


def _shape_movimientos(
    causa: dict,
    limit: int,
    offset: int,
    incluir_texto: bool,
    movimiento_id: int | None,
) -> dict:
    """Return a new causa dict with one page (or one movement) of movimientos."""
    ordered = sorted(causa.get("movimientos") or [], key=_mov_sort_key, reverse=True)
    if movimiento_id is not None:
        idx = next(
            (i for i, m in enumerate(ordered) if _mov_id(m) == movimiento_id), None
        )
        if idx is None:
            raise ValueError(
                f"Movimiento {movimiento_id} no encontrado en la causa {causa.get('id')}."
            )
        page, offset, limit = [_with_clean_texto(ordered[idx])], idx, 1
    else:
        limit = max(1, min(limit, MOVIMIENTOS_LIMIT_MAX))
        offset = max(0, offset)
        page = ordered[offset:offset + limit]
        shape = _with_clean_texto if incluir_texto else _without_texto
        page = [shape(m) for m in page]
    return {
        **causa,
        "movimientos": page,
        "movimientos_total": len(ordered),
        "movimientos_offset": offset,
        "movimientos_limit": limit,
        "movimientos_devueltos": len(page),
    }


@mcp.tool()
async def get_my_case(
    causa_id: int,
    movimientos_limit: int = 20,
    movimientos_offset: int = 0,
    incluir_texto: bool = False,
    movimiento_id: int | None = None,
) -> dict:
    """Trae una causa propia con sus movimientos, del más nuevo al más viejo.

    Cada movimiento incluye fecha, fojas, descripción, URL al proveído y (si
    existe) nota del usuario y análisis IA. Los movimientos vienen paginados y,
    por defecto, SIN el texto completo del proveído (puede pesar >1M caracteres
    en causas grandes): en su lugar traen `texto_preview` (primeros 300
    caracteres) y `texto_chars` (largo del texto completo).

    Para leer el texto completo de un proveído puntual: tomá su `id` de esta
    misma respuesta y volvé a llamar con `movimiento_id=<id>`.

    Args:
        causa_id: id numérico devuelto por list_my_cases (campo `id`).
        movimientos_limit: cantidad de movimientos a devolver, 1-200, default 20.
        movimientos_offset: cuántos movimientos saltear (paginación), default 0.
        incluir_texto: si es true, cada movimiento trae `texto` completo en lugar
            de `texto_preview`/`texto_chars`. Usar con limit chico.
        movimiento_id: si se indica, devuelve sólo ese movimiento con `texto`
            completo (ignora limit/offset/incluir_texto). Error si no existe.

    Returns:
        Causa con `movimientos: [{ id, fecha, fojas, descripcion, proveido_url,
        texto_preview, texto_chars (o texto), link_url, nota_usuario?,
        analisis_ia? }, ...]` más `movimientos_total` (movimientos disponibles; usar este y no
        `total_movimientos`, que es un contador del portal y puede diferir),
        `movimientos_offset`, `movimientos_limit` y `movimientos_devueltos`.
        Hay más páginas si offset + devueltos < movimientos_total.
    """
    if not CAUSAS_SERVICE_TOKEN:
        raise RuntimeError(
            "CAUSAS_SERVICE_TOKEN no configurado en el MCP server."
        )
    causa = await _get_json(_causas(), f"/api/mcp/causas/{causa_id}")
    if not isinstance(causa, dict):
        return causa
    return _shape_movimientos(
        causa, movimientos_limit, movimientos_offset, incluir_texto, movimiento_id
    )


VENCIMIENTOS_DIAS_MAX = 365
VENCIMIENTOS_LIMIT_MAX = 500


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


@mcp.tool()
async def mis_vencimientos_y_alertas(
    dias: int = 30,
    causa_id: int | None = None,
    limit: int = 25,
) -> dict:
    """Resumen de vencimientos, alertas y riesgos abiertos de las causas.

    Herramienta de SOLO LECTURA: no crea, modifica ni cierra nada.

    Combina tres listas:
    - agenda: vencimientos próximos (tareas con fecha de vencimiento
      pendientes o en curso, y cuotas de honorarios impagas). El estudio
      agenda las audiencias en Google Calendar (acá solo aparecen si además
      se cargaron como tarea): para una vista completa, cruzá esta lista con
      los eventos del calendario. Incluye también
      todo lo ya vencido (`vencido: true`). Primero lo próximo (de lo más
      cercano a lo más lejano) y después lo vencido (de lo más reciente a lo
      más viejo).
    - alertas: alertas abiertas generadas por el análisis de los movimientos
      (qué acción requiere cada uno), ordenadas por urgencia (alta, media,
      resto) y, dentro de cada nivel, de la más nueva a la más vieja.
    - riesgos: riesgos abiertos detectados por causa (por ejemplo, plazos o
      caducidades), ordenados por severidad (critica, alta, media).

    Args:
        dias: horizonte de la agenda en días desde hoy, 1-365, default 30.
        causa_id: si se indica, filtra las tres listas a esa causa (campo `id`
            de list_my_cases).
        limit: máximo de elementos por lista, 1-500, default 25. Si
            `truncado` es true, subilo o filtrá por `causa_id`.

    Returns:
        { desde (fecha de hoy, ISO), dias, agenda: [{ tipo (tarea|cuota), fecha,
        titulo, vencido, causa_id, caratula, ... }], alertas: [{ movimiento_id,
        urgencia, accion_tipo, accion_resumen, causa_id, caratula, mov_fecha,
        ... }], riesgos: [{ id, causa_id, tipo, severidad, titulo, detalle,
        fundamento, detectado_at, caratula, ... }], totales: { agenda, alertas,
        riesgos } (cantidad devuelta en cada lista), truncado (true si alguna
        lista tenía más elementos que `limit`), errores }.
        `errores` es un objeto { seccion: tipo de error } con las secciones que no se
        pudieron cargar; esas secciones vienen vacías y el resto se devuelve
        igual. Si está vacío, todo se cargó bien.
    """
    if not CAUSAS_SERVICE_TOKEN:
        raise RuntimeError(
            "CAUSAS_SERVICE_TOKEN no configurado en el MCP server."
        )
    params: dict[str, Any] = {
        "dias": _clamp(dias, 1, VENCIMIENTOS_DIAS_MAX),
        "limit": _clamp(limit, 1, VENCIMIENTOS_LIMIT_MAX),
    }
    if causa_id is not None:
        params["causa_id"] = causa_id
    return await _get_json(_causas(), "/api/mcp/vencimientos", params)


PLAZO_DIAS_MAX = 365


@mcp.tool()
async def calcular_plazo(dias: int, fecha_inicio: str | None = None) -> dict:
    """Calcula el vencimiento de un plazo procesal en días hábiles judiciales (PBA).

    Herramienta de SOLO LECTURA y determinista: es aritmética sobre el
    calendario judicial cargado, no interviene ningún modelo de IA. Asiste al
    cómputo y NO reemplaza la verificación del abogado.

    El día de inicio es el de la notificación y NO se cuenta (art. 156 CPCC
    PBA): el plazo corre desde el día hábil siguiente. Se saltean fines de
    semana y los días inhábiles cargados en el calendario.

    ADVERTENCIA: el calendario solo tiene cargados los días inhábiles ciertos
    (feriados de fecha fija, Semana Santa, Carnaval y feria judicial de enero).
    Los feriados trasladables, la feria judicial de invierno, los puentes
    turísticos y los asuetos solo cuentan si se cargaron a mano. Si
    `pendientes_en_el_rango` no está vacío, el vencimiento real puede ser
    POSTERIOR al calculado: hay que verificarlo antes de usarlo. Aunque esté
    vacío, puentes y asuetos no se detectan (ver `advertencia`).

    Args:
        dias: cantidad de días hábiles del plazo, 0-365 (fuera de ese rango
            da error, no se ajusta). En la práctica el máximo ronda 270 días
            hábiles: un plazo que supera 400 días corridos devuelve error.
        fecha_inicio: fecha de la notificación, formato YYYY-MM-DD. Si se
            omite, se usa la fecha de hoy en Argentina.

    Returns:
        { fecha_inicio, dias_habiles, fecha_vencimiento, dias_salteados:
        [{ fecha, motivo }] (cada día no contado y por qué), dias_corridos,
        anios_sin_calendario (años del rango sin calendario sembrado: el
        cálculo puede estar incompleto), pendientes_en_el_rango: [{
        fecha_nominal, motivo, detalle }] (feriados trasladables y feria de
        invierno no cargados que podrían caer en este plazo), cargo_de_gracia:
        { fecha, detalle } (art. 124 CPCC PBA: primeras dos horas del despacho
        del día hábil siguiente al vencimiento; hereda las mismas advertencias
        del vencimiento), calendario_manual_cargado
        (true si hay días cargados a mano en el rango), advertencia }.
    """
    if not CAUSAS_SERVICE_TOKEN:
        raise RuntimeError(
            "CAUSAS_SERVICE_TOKEN no configurado en el MCP server."
        )
    if not 0 <= int(dias) <= PLAZO_DIAS_MAX:
        # Never clamp a legal term silently: a different `dias` is a different answer.
        raise ValueError(f"dias debe estar entre 0 y {PLAZO_DIAS_MAX}; se recibió {dias}.")
    params: dict[str, Any] = {"dias": int(dias)}
    if fecha_inicio:
        params["fecha_inicio"] = fecha_inicio.strip()
    return await _get_json(_causas(), "/api/mcp/plazos", params)


@mcp.tool()
async def batch_ia_status() -> dict:
    """Estado del worker batch IA que analiza movimientos pendientes.

    El worker vive dentro de causas-dashboard. Cada pasada analiza los
    pendientes y termina al vaciar la cola (`running: false`). Un supervisor
    (`supervisor`, arranca con el contenedor) revisa cada
    BATCH_ANALISIS_IDLE_POLL segundos (300 por defecto) y lanza otra pasada si
    hay pendientes. Normal: `running: false` + `supervisor.activo: true` +
    `pendientes: 0`. Si `supervisor.pausado: true`, alguien lo detuvo con
    el stop del MCP.

    Usa una cascada Groq (6 modelos free) → Gemini 2.0/2.5 Flash (free) →
    opcionalmente Anthropic Haiku (si BATCH_IA_ENABLE_ANTHROPIC=true en env).

    Returns:
        {
            state: { running, started_at, procesados, errores, ultimo_modelo,
                     ultimo_error, workers, modelos_uso },
            supervisor: { activo, pausado, poll_s, ultimo_chequeo,
                          pasadas_lanzadas, ultimo_error },
            total_movimientos, analizados, pendientes, pct_done
        }
    """
    if not CAUSAS_SERVICE_TOKEN:
        raise RuntimeError(
            "CAUSAS_SERVICE_TOKEN no configurado en el MCP server."
        )
    return await _get_json(_causas(), "/api/mcp/batch-ia/status")


# ---------------------------------------------------------------------------
# Auth + ASGI app
# ---------------------------------------------------------------------------

class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Block any request that doesn't carry the right token.

    Accepts the token via:
      - `Authorization: Bearer <token>` header (preferred — works for Claude Code CLI)
      - `?api_key=<token>` query string (fallback for clients like Claude on the web
        that can't attach custom headers when registering an MCP server)

    Exempts /health and / so EasyPanel / Traefik can probe the container.
    """

    async def dispatch(self, request: Request, call_next):
        if request.url.path in ("/health", "/"):
            return await call_next(request)

        token = ""
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth[len("Bearer "):].strip()
        if not token:
            token = request.query_params.get("api_key", "").strip()

        if not token:
            return JSONResponse(
                {"error": "missing bearer token (use Authorization header or ?api_key=)"},
                status_code=401,
            )
        if token != MCP_API_KEY:
            return JSONResponse({"error": "invalid bearer token"}, status_code=401)
        return await call_next(request)


def build_app():
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuthMiddleware)

    async def health(_request: Request) -> Response:
        return JSONResponse(
            {
                "status": "ok",
                "name": "mcp-abogadoenquilmes",
                "juris_base": JURIS_API_BASE,
                "causas_base": CAUSAS_API_BASE,
                "causas_token_configured": bool(CAUSAS_SERVICE_TOKEN),
            }
        )

    async def root(_request: Request) -> Response:
        return JSONResponse(
            {
                "name": "mcp-abogadoenquilmes",
                "mcp_endpoint": "/mcp",
                "transport": "streamable-http",
                "auth": "Bearer token in Authorization header",
            }
        )

    # add unauthenticated info routes so the container is debuggable from a browser
    from starlette.routing import Route

    app.router.routes.append(Route("/health", health, methods=["GET"]))
    app.router.routes.append(Route("/", root, methods=["GET"]))
    return app


app = build_app()


if __name__ == "__main__":
    import uvicorn

    logger.info("starting MCP server on :%d  juris=%s  causas=%s",
                PORT, JURIS_API_BASE, CAUSAS_API_BASE)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
