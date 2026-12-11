"""
ChatOrchestrator — las tres fases del endpoint /chat.

  Fase 1 (router, 8B)  elige qué herramienta hace falta, o ninguna.
  Fase 2               ejecuta las herramientas elegidas y recorta sus resultados.
  Fase 3 (main, 70B)   redacta la respuesta final en streaming.

Hay además un atajo: analizar un PDF ya cargado o una sesión de YouTube no
necesita scraping, así que va directo a Fase 3 con el workflow correspondiente.

Todos los métodos públicos son generadores asíncronos que emiten strings SSE
ya formateados (ver services/sse.py).
"""
import asyncio
import json
import re
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

from config import ahora_lima, logger
from scraper import fetch_transcript_youtube
from services import calendario, documentos, llm, sse, tool_cache
from services.observability import timed
from services.prompt_registry import (
    EXTENSIONES,
    NOTA_EXTENSION,
    ROUTER_PROMPT,
    SYSTEM_MINI,
    WORKFLOW_PDF_FORMULA,
    WORKFLOW_SESION,
    WORKFLOWS,
    resumen_con_fechas,
    system_con_fecha,
)
from services.tools import STATUS_LABELS, TOOL_MAP, TOOLS

DOC_ID_RE = re.compile(r"\[documento_id: ([0-9a-f]{12})\]")

# Un tool result de 7k chars ≈ 2000 tokens. Más que eso dispara el TPM.
MAX_TOOL_RESULT_CHARS = 7000

# Tope por intento de una herramienta. Cada request al Congreso ya tiene 25s
# de timeout, pero algunas herramientas encadenan varios (el expediente pide 5
# pestañas): sin tope total, una herramienta podía colgar el chat minutos.
TOOL_TIMEOUT_SECONDS = 60
# La fórmula legal de un PDF escaneado pasa por OCR: expediente + descarga +
# hasta scraper.OCR_PLAZO_FORMULA de lectura. Con 60 s se cortaba entera.
TOOL_TIMEOUT_POR_TOOL = {"leer_formula_legal": 90}

# Herramientas que corren a la vez en Fase 2. El resumen semanal pide 5: con
# 4 en paralelo ninguna fuente del Congreso recibe una ráfaga de pedidos.
MAX_TOOLS_PARALELO = 4

# Tope propio para las herramientas que devuelven listados largos.
#
# Con 7000 el JSON de un "últimos 15 días" (89 proyectos, ~400 caracteres cada
# uno entre título, sumilla, autores y enlace) se cortaba a la mitad: el modelo
# recibía un JSON inválido terminado en "[recortado]" y no podía clasificar por
# temas ni citar los enlaces de los que no llegó a ver. Subirlo para todas las
# herramientas no hace falta —las demás devuelven objetos chicos— y encarece
# cada pedido, así que el margen extra va solo donde el listado lo justifica.
# Medido: 89 proyectos (una consulta real de "últimos 15 días") ocupan ~49 mil
# caracteres ya con el payload aligerado — sin sumilla duplicada, sin campos
# vacíos y con los autores acotados a tres. 60 mil deja margen para una ventana
# algo más cargada sin volver a cortar por la mitad.
MAX_TOOL_RESULT_CHARS_POR_TOOL = {
    "buscar_proyectos": 60000,
    # Índice + conteo de asuntos de hasta tres agendas (una por cámara) y el
    # texto de la principal: con 7000 el texto se comía todo el espacio.
    "fetch_agenda_pleno": 16000,
    # Un proyecto debatido en el Pleno pasa de 15 pasos de seguimiento (PL 98:
    # 18 000 caracteres). Con 7000 se cortaban justo los últimos: Diana no
    # veía que el Pleno lo aprobó tras una reconsideración y lo envió al Senado.
    "fetch_expediente": 22000,
    # Cuadro de las dos cámaras + página de cada comisión + nómina de la
    # Comisión Permanente (28 integrantes): ~12 mil caracteres.
    "fetch_comisiones": 16000,
    # Una comisión de Diputados llega a 40 integrantes, y "Constitución" sin
    # cámara trae las dos.
    "fetch_miembros_comision": 20000,
    # Hasta 6 artículos de ~1800 caracteres.
    "consultar_normas": 14000,
    # Con 7000 un PDF con carátula, oficio o sellos OCR llegaba cortado antes
    # de terminar el articulado.
    "leer_formula_legal": 14000,
}

# Si aun así no entra, esto se descarta antes de cortar filas: repite los
# PDFs que ya vienen dentro de cada paso del seguimiento.
_DESCARTABLES = ("todos_los_adjuntos",)
# En estas listas lo último es lo más nuevo: se recortan por el principio.
_LISTAS_CRONOLOGICAS = ("seguimiento",)


# "14864/2025-CR", "00588-2026-2031-CD", "PL 98".
_NUM_EN_PEDIDO_RE = re.compile(r"\b0*(\d{2,5})\s*[-/]\s*\d{4}(?:\s*-\s*\d{4})?\s*-\s*[A-Za-z]{1,2}\b")


def _sin_acentos_min(texto: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", texto.lower())
                   if unicodedata.category(c) != "Mn")


def _corregir_numero_copiado(args: dict, pedido: str) -> dict:
    """
    Si el router copió mal el número de proyecto que el usuario escribió, se
    usa el del pedido. Visto con Mistral (open-mistral-nemo) el 15/10/2026:
    el usuario escribió 14864/2025-CR y el router pidió 148864/2025-CR, así
    que Diana respondió que el proyecto no existe.
    """
    en_pedido = [m.group(0) for m in _NUM_EN_PEDIDO_RE.finditer(pedido or "")]
    if len(en_pedido) != 1:
        return args
    correcto = en_pedido[0]
    digitos_ok = int(_NUM_EN_PEDIDO_RE.match(correcto).group(1))
    for clave in ("numero_proyecto", "numero"):
        valor = str(args.get(clave) or "")
        m = re.match(r"\D*0*(\d+)", valor)
        if m and int(m.group(1)) != digitos_ok:
            logger.warning("Número de proyecto mal copiado por el router: %r → %r", valor, correcto)
            args = {**args, clave: correcto}
    return args


def _camara_solo_si_se_nombro(args: dict, pedido: str) -> dict:
    """
    El filtro `camara` de buscar_proyectos vale solo si el usuario nombró la
    cámara. Visto con Mistral (open-mistral-nemo) el 24/10/2026: "proyectos
    presentados esta semana sobre salud" salió con camara='congreso' (el
    Congreso unicameral 2021-2026) y Diana dijo que no había ninguno, cuando
    en Diputados había varios. 'congreso' además exige que se pida el periodo
    anterior: "proyectos del Congreso" se dice del Congreso entero.
    """
    camara = _sin_acentos_min(str(args.get("camara") or ""))
    texto = _sin_acentos_min(pedido or "")
    if camara.startswith("diputad"):
        nombrada = "diputad" in texto
    elif camara.startswith("senad"):
        nombrada = "senad" in texto
    else:
        nombrada = bool(re.search(r"2021\s*-\s*2026|unicameral|periodo anterior", texto))
    if nombrada:
        return args
    logger.warning("Filtro camara=%r que el usuario no pidió: se quita", args.get("camara"))
    return {k: v for k, v in args.items() if k != "camara"}


# Preguntas de procedimiento: se responden con la Constitución y los
# Reglamentos (services/normas.py), no con la memoria del modelo.
_PROCEDIMIENTO_TEMA_RE = re.compile(
    r"\b(censur\w*|interpel\w*|cuesti[oó]n de confianza|confianza|vacancia|vacar|disoluci\w*|disolver"
    r"|qu[oó]rum|votaci[oó]n|votos|mayor[ií]a|firmas|reglamento|constituci[oó]n|art[ií]culo"
    r"|comisi[oó]n permanente|acusaci[oó]n constitucional|antejuicio|juicio pol[ií]tico|inmunidad"
    r"|insistencia|segunda votaci[oó]n|legislatura|junta de portavoces|mesa directiva|moci[oó]n)\b",
    re.IGNORECASE)
_PROCEDIMIENTO_PREGUNTA_RE = re.compile(
    r"(qu[eé]\s+(es|son|pasa|significa|implica|requiere|dice|ocurre|sucede)|c[oó]mo\s+(funciona|se|es)"
    r"|cu[aá]nt[oa]s?|qui[eé]n(es)?\s+(puede|debe|preside|vota|decide|aprueba)|requisito|procedimiento"
    r"|expl[ií]ca|plazo|puede[n]?\b|debe[n]?\b|y\s+si\b|si\s+(lo|la|los|las)\s+\w+|detalle)",
    re.IGNORECASE)


def _es_procedimiento(texto: str) -> bool:
    return bool(_PROCEDIMIENTO_TEMA_RE.search(texto or "") and _PROCEDIMIENTO_PREGUNTA_RE.search(texto or ""))


def _compactar_para_agrupado(resultado):
    """Deja en cada proposición solo las columnas del cuadro agrupado."""
    if not isinstance(resultado, dict) or not isinstance(resultado.get("items"), list):
        return resultado
    items = [{k: p[k] for k in CAMPOS_AGRUPADO if p.get(k)} for p in resultado["items"]]
    return {**resultado, "items": items}


# "dividido por temas", "agrupado por materia": el cuadro lo arma el código.
POR_TEMAS_RE = re.compile(r"\b(temas?|tem[aá]tic\w*|materias?)\b", re.IGNORECASE)

PROMPT_CLASIFICAR = """Clasifica proposiciones legislativas del Congreso del Perú por tema.

Recibes una lista "id | titulo". Devuelve SOLO un objeto JSON, sin texto antes ni después:
{"grupos": [{"tema": "Seguridad ciudadana y justicia", "ids": [1, 4, 7]}, ...],
 "lectura": "2-3 oraciones: qué temas concentran la producción y qué patrón se ve."}

Reglas:
- Entre 4 y 8 temas, con nombres cortos y concretos.
- Cada id va en UN solo tema, y todos los ids de la lista van en alguno.
- "ids" son los números enteros de la primera columna.
- "lectura" se basa solo en los títulos; no inventes autores, fechas ni resultados."""

# Grupos sueltos, por si el JSON entero no parsea (una coma de más, la
# "lectura" con comillas sin escapar): cada {"tema": ..., "ids": [...]} se
# rescata por separado.
_GRUPO_RE = re.compile(r'"tema"\s*:\s*"([^"]+)"\s*,\s*"(?:ids|numeros)"\s*:\s*\[([^\]]*)\]')
_LECTURA_RE = re.compile(r'"lectura"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _parsear_clasificacion(texto: str, numeros: list[str]) -> tuple[list[tuple[str, list[str]]], str] | None:
    """
    Grupos (tema, números) validados contra la lista real: cada número una
    sola vez, los que el modelo inventó afuera y los que olvidó en "Otros".
    None si la respuesta no es un JSON con grupos.
    """
    m = re.search(r"\{.*\}", texto, re.DOTALL)
    datos = None
    if m:
        try:
            datos = json.loads(m.group(0))
            grupos_crudos = datos["grupos"]
        except (ValueError, KeyError, TypeError):
            datos = None
    if datos is None:
        grupos_crudos = [{"tema": t, "ids": re.findall(r'"?([\w-]+)"?', lista)}
                         for t, lista in _GRUPO_RE.findall(texto)]
        lectura = _LECTURA_RE.search(texto)
        datos = {"lectura": lectura.group(1) if lectura else ""}
        if not grupos_crudos:
            return None

    def a_numero(ref):
        # ids 1..N (lo que se pide ahora) o el número completo del proyecto.
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            i = int(ref)
            return numeros[i - 1] if 1 <= i <= len(numeros) else None
        return ref if isinstance(ref, str) else None

    validos = set(numeros)
    vistos: set[str] = set()
    grupos: list[tuple[str, list[str]]] = []
    for g in grupos_crudos if isinstance(grupos_crudos, list) else []:
        if not isinstance(g, dict):
            continue
        tema = str(g.get("tema") or "").strip()
        suyos = []
        for ref in g.get("ids") or g.get("numeros") or []:
            n = a_numero(ref)
            if n in validos and n not in vistos and n not in suyos:
                suyos.append(n)
        if not tema or not suyos:
            continue
        vistos.update(suyos)
        grupos.append((tema, suyos))
    if not grupos:
        return None
    faltan = [n for n in numeros if n not in vistos]
    if faltan:
        grupos.append(("Otros", faltan))
    return grupos, str(datos.get("lectura") or "").strip()


def _cuadro_por_temas(items: list[dict], grupos: list[tuple[str, list[str]]],
                      lectura: str, total_disponible: int | None = None) -> str:
    """Markdown del cuadro agrupado (formato de workflow_proyectos.md)."""
    por_numero = {p["numero"]: p for p in items}
    total = len(items)
    temas = f"{len(grupos)} tema" + ("s" if len(grupos) != 1 else "")
    partes = [f"Hay {total} proposiciones legislativas en el periodo consultado. "
              f"Te las muestro todas, agrupadas en {temas}:\n"]
    if total_disponible and total_disponible > total:
        partes = [f"Hay {total_disponible} proposiciones en el periodo; te muestro "
                  f"{total}, agrupadas en {temas}:\n"]
    for tema, nums in grupos:
        partes.append(f"### {tema} ({len(nums)})\n")
        partes.append("| Nº | FECHA | TÍTULO |\n|---|---|---|")
        for n in nums:
            p = por_numero[n]
            titulo = " ".join(str(p.get("titulo") or "").replace("|", "/").split())
            num = f"[{n}]({p['enlace']})" if p.get("enlace") else n
            partes.append(f"| {num} | {p.get('fecha_presentacion') or '—'} | {titulo} |")
        partes.append("")
    partes.append(f"**{total} proposiciones en {temas}.**\n")
    if lectura:
        partes.append(f"### Mi lectura\n{lectura}\n")
    return "\n".join(partes)


# Lo que usa el resumen semanal de cada proposición: sin autores ni
# proponente, 134 proposiciones de 15 días entran sin recortar filas.
CAMPOS_RESUMEN = ("numero", "fecha_presentacion", "titulo", "estado", "camara", "enlace")


def _separar_por_semana(resultado, desde: str):
    """
    Parte las proposiciones del resumen semanal en las de la semana y las de
    contexto (8 a 15 días), por su fecha real.

    El prompt pedía esa separación y el modelo igual metía proyectos del
    06/10 entre los hallazgos de la semana del 08/10 al 15/10 (visto el
    15/10/2026). Separadas de antemano, cada lista ya dice dónde va.
    """
    if not isinstance(resultado, dict) or not isinstance(resultado.get("items"), list):
        return resultado
    try:
        corte = datetime.strptime(desde, "%d/%m/%Y").date()
    except ValueError:
        return resultado
    semana, contexto = [], []
    for p in resultado["items"]:
        fila = {k: p[k] for k in CAMPOS_RESUMEN if p.get(k)}
        try:
            fecha = datetime.strptime(p.get("fecha_presentacion") or "", "%d/%m/%Y").date()
        except ValueError:
            continue   # sin fecha no se puede ubicar en ninguna ventana
        (semana if fecha >= corte else contexto).append(fila)
    otros = {k: v for k, v in resultado.items() if k not in ("items", "total")}
    # Las de contexto no se le pasan al modelo: con la lista delante, Gemini
    # y Mistral igual las mezclaban en los temas de la semana (16/10/2026).
    # La sección "Contexto vigente" la arma el código (_bloque_contexto).
    return {**otros,
            "proposiciones_de_la_semana": semana,
            "_contexto_vigente": contexto,
            "nota": (f"\"proposiciones_de_la_semana\" son todas las presentadas desde el "
                     f"{desde}. No escribas la sección \"Contexto vigente\": la agrega el sistema.")}


MAX_CONTEXTO = 8


def _bloque_contexto(contexto: list[dict]) -> str:
    """Sección "Contexto vigente" del resumen, con las proposiciones de 8 a 15 días."""
    if not contexto:
        return ""
    lineas = ["## Contexto vigente",
              "Proposiciones de la semana anterior que siguen en trámite:"]
    for p in contexto[:MAX_CONTEXTO]:
        titulo = " ".join(str(p.get("titulo") or "").split())
        num = f"[{p['numero']}]({p['enlace']})" if p.get("enlace") else p["numero"]
        fecha = (p.get("fecha_presentacion") or "")[:5]
        estado = p.get("estado") or "en trámite"
        lineas.append(f"- **{num}** ({fecha}) — {titulo.capitalize()} — {estado}")
    if len(contexto) > MAX_CONTEXTO:
        lineas.append(f"- Y {len(contexto) - MAX_CONTEXTO} más en el periodo, consultables en SPLEY.")
    return "\n".join(lineas) + "\n\n"


def _fecha(texto) -> "datetime.date | None":
    try:
        return datetime.strptime(str(texto or "")[:10], "%d/%m/%Y").date()
    except ValueError:
        return None


def _agenda_pleno_de_la_semana(resultado, desde: str):
    """
    Agenda del Pleno para el resumen semanal: la que es anterior a la semana
    queda solo como referencia, sin su contenido.

    Con Mistral el resumen del 16/10/2026 presentaba la interpelación "del
    Pleno del 6 de octubre" y las comisiones investigadoras de esa agenda
    como actividad de la semana del 09/10 al 16/10, aunque el prompt lo
    prohíbe.
    """
    corte = _fecha(desde)
    if not isinstance(resultado, dict) or corte is None:
        return resultado

    def vieja(a):
        f = _fecha(a.get("fecha"))
        return f is not None and f < corte

    def solo_referencia(a):
        return {"camara": a.get("camara"), "titulo": a.get("titulo"), "fecha": a.get("fecha"),
                "enlace": a.get("enlace"), "anterior_a_la_semana": True}

    out = dict(resultado)
    if vieja(resultado):
        out = {**solo_referencia(resultado), "fuente": resultado.get("fuente"),
               "nota": (f"La última Agenda del Pleno publicada es del {resultado.get('fecha')}, "
                        f"anterior a la semana ({desde} en adelante): no hay agenda del Pleno "
                        "de esta semana. No uses su contenido como actividad de la semana.")}
    if isinstance(resultado.get("otras_agendas"), list):
        out["otras_agendas"] = [solo_referencia(a) if vieja(a) else a
                                for a in resultado["otras_agendas"]]
    out.pop("agendas_anteriores", None)
    return out


def _mociones_de_la_semana(resultado, desde: str):
    """Interpelaciones y censuras del resumen: solo las presentadas en la semana."""
    corte = _fecha(desde)
    if not isinstance(resultado, dict) or corte is None:
        return resultado
    out = dict(resultado)
    descartadas = 0
    for clave in ("mociones_interpelacion", "mociones_censura"):
        if isinstance(resultado.get(clave), list):
            dentro = [m for m in resultado[clave] if (_fecha(m.get("fecha")) or corte) >= corte]
            descartadas += len(resultado[clave]) - len(dentro)
            out[clave] = dentro
    if descartadas:
        out["nota"] = (f"Se quitaron {descartadas} mociones presentadas antes del {desde}: "
                       "no son de esta semana.")
    return out


def _dias_pedidos(texto: str) -> set[int]:
    """
    Días relativos a hoy que nombra el pedido: hoy=0, mañana=1, pasado
    mañana=2. "Esta mañana" o "en la mañana" son la franja horaria, no el día.
    """
    t = re.sub(r"\b(?:esta|en la|por la|de la|a la)\s+mañana\b", " ", (texto or "").lower())
    dias = set()
    if re.search(r"\bpasado\s+mañana\b", t):
        dias.add(2)
        t = re.sub(r"\bpasado\s+mañana\b", " ", t)
    if re.search(r"\bmañana\b", t):
        dias.add(1)
    if re.search(r"\bhoy\b", t):
        dias.add(0)
    return dias


_AGENDA_RE = re.compile(r"\bagendas?\b", re.IGNORECASE)
_SESION_RE = re.compile(r"\bsesi[oó]n(?:es)?\b", re.IGNORECASE)
_CUANDO_RE = re.compile(
    r"\b\d{1,2}/\d{1,2}\b|\bhoy\b|\bmañana\b|\besta semana\b|\bpr[oó]xim[oa]s?\b"
    r"|\blunes\b|\bmartes\b|\bmi[eé]rcoles\b|\bjueves\b|\bviernes\b|\bs[aá]bado\b|\bdomingo\b",
    re.IGNORECASE)


def _pide_agenda(texto: str) -> bool:
    """El pedido es sobre la agenda, o sobre una sesión con fecha o día."""
    texto = texto or ""
    return bool(_AGENDA_RE.search(texto)
                or (_SESION_RE.search(texto) and _CUANDO_RE.search(texto)))


# Más allá de esto la agenda oficial no publica sesiones.
_AGENDA_DIAS_MAX = 31


def _dias_hasta_fecha_pedida(texto: str, hoy) -> int | None:
    """
    Si el pedido nombra una fecha futura (26/10 o 26/10/2026), cuántos días
    de agenda hay que traer para que entre: hoy + los que faltan. Visto el
    24/10/2026: "¿qué se va a tratar en la sesión ... el 26/10/2026?" salía
    con el default de 2 días (hoy y mañana) y Diana decía que no existía.
    """
    from datetime import date
    hasta = None
    for d, m, a in re.findall(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", texto or ""):
        anio = int(a) if a else hoy.year
        anio += 2000 if anio < 100 else 0
        try:
            f = date(anio, int(m), int(d))
        except ValueError:
            continue
        if not a and f < hoy:          # "05/01" pedido en diciembre: el año que viene
            try:
                f = date(anio + 1, int(m), int(d))
            except ValueError:
                continue
        delta = (f - hoy).days
        if 0 <= delta < _AGENDA_DIAS_MAX:
            hasta = max(hasta or 0, delta + 1)
    return hasta


def _agenda_de_los_dias(resultado, dias: set[int], hoy) -> object:
    """
    Deja en la agenda solo las sesiones de los días pedidos. Sin esto, si
    mañana no tenía nada publicado, el modelo presentaba la agenda de hoy
    como la de mañana (19/10/2026).
    """
    if not dias or not isinstance(resultado, dict) or not isinstance(resultado.get("sesiones"), list):
        return resultado
    fechas = [(hoy + timedelta(days=d)).strftime("%d/%m/%Y") for d in sorted(dias)]
    sesiones = [s for s in resultado["sesiones"] if s.get("fecha") in fechas]
    out = {k: v for k, v in resultado.items() if k not in ("instruccion", "total", "total_sesiones")}
    out["sesiones"] = sesiones
    out["total"] = len(sesiones)
    if not sesiones:
        out["aviso"] = (f"La agenda oficial no tiene sesiones publicadas para el {' ni el '.join(fechas)}, "
                        "que es lo que pidió el usuario. Dilo así y no muestres sesiones de otros días "
                        "como si fueran de esa fecha.")
    return out


def _nombre_comision(sesion: dict) -> str:
    """La comisión que organiza, sin la línea de la presidencia."""
    for texto in (sesion.get("organiza") or "", sesion.get("tema") or ""):
        m = re.search(r"Comisi[oó]n [^.(]*?(?=\s+President[ea]:|\s*\(|\.|$)", texto)
        if m:
            return m.group(0).strip()
    return " ".join((sesion.get("organiza") or "—").split())[:80]


def _tabla_agenda(datos: dict, solo_comisiones: bool) -> str:
    """Sesiones de la agenda oficial como tabla, más otras actividades y avisos."""
    sesiones = datos.get("sesiones") or []
    def orden(s):
        m = re.match(r"(\d{1,2}):(\d{2})\s*([AP]M)?", s.get("hora") or "", re.IGNORECASE)
        h, mi = (int(m.group(1)), int(m.group(2))) if m else (99, 0)
        if m and m.group(3):
            h = h % 12 + (12 if m.group(3).upper() == "PM" else 0)
        f = s.get("fecha") or ""
        return f[6:] + f[3:5] + f[:2], h, mi

    sesiones = sorted(sesiones, key=orden)
    tabla = [s for s in sesiones if s.get("es_comision")] if solo_comisiones else sesiones
    otras = [s for s in sesiones if not s.get("es_comision")] if solo_comisiones else []

    def celda(t, tope=None):
        t = " ".join(str(t or "—").replace("|", "/").split())
        return t if not tope or len(t) <= tope else t[:tope].rsplit(" ", 1)[0] + "…"

    partes = []
    if tabla:
        fechas = sorted({s["fecha"] for s in tabla}, key=lambda f: f[6:] + f[3:5] + f[:2])
        partes.append(f"## {'Sesiones de comisiones' if solo_comisiones else 'Agenda'} — "
                      + ", ".join(f[:5] for f in fechas) + "\n")
        partes.append("| Fecha | Hora | Cámara | Comisión | Tema | Lugar | Agenda |")
        partes.append("|---|---|---|---|---|---|---|")
        for s in tabla:
            links = [f"[Agenda de la sesión]({s['documento']})"] if s.get("documento") else []
            links.append(f"[Agenda del día]({s['enlace']})")
            partes.append(f"| {s['fecha'][:5]} | {s['hora']} | {celda(s.get('camara'))} | "
                          f"{celda(_nombre_comision(s))} | {celda(s.get('tema'), 220)} | "
                          f"{celda(s.get('lugar'))} | {' · '.join(links)} |")
    else:
        partes.append("No hay sesiones de comisión en la agenda oficial de los días consultados.")
    if otras:
        partes.append("\n**Otras actividades del día** (no son sesiones de comisión):")
        partes += [f"- {s['fecha'][:5]}, {s['hora']} — {celda(s.get('tema'), 150)} "
                   f"({celda(s.get('organiza'), 70)})" for s in otras]
    for a in datos.get("avisos") or []:
        doc = f" ([documento oficial]({a['documento']}))" if a.get("documento") else ""
        partes.append(f"\n**Aviso:** {a['aviso']}{doc}")
    return "\n".join(partes) + "\n"


def _recortar_resultado(nombre: str, resultado) -> str:
    """
    Serializa el resultado de una herramienta dentro del tope que le toca.

    Antes se cortaba el JSON en el carácter N y se pegaba '... [recortado]"}':
    el modelo recibía un JSON roto, con la última fila partida a la mitad, y
    sin saber cuántas faltaban. Ahora se quitan FILAS enteras de la lista más
    larga hasta que entra, y se avisa con "truncado": {mostrados, total}, que
    el prompt le pide comunicar. Solo si no hay lista que recortar (un texto
    gigante) se cae al corte por caracteres.
    """
    tope = MAX_TOOL_RESULT_CHARS_POR_TOOL.get(nombre, MAX_TOOL_RESULT_CHARS)
    texto = json.dumps(resultado, ensure_ascii=False)
    if len(texto) <= tope:
        return texto

    if isinstance(resultado, dict) and any(k in resultado for k in _DESCARTABLES):
        resultado = {k: v for k, v in resultado.items() if k not in _DESCARTABLES}
        texto = json.dumps(resultado, ensure_ascii=False)
        if len(texto) <= tope:
            return texto

    if isinstance(resultado, dict):
        listas = [(k, v) for k, v in resultado.items() if isinstance(v, list) and len(v) > 1]
        if listas:
            clave, filas = max(listas, key=lambda kv: len(json.dumps(kv[1], ensure_ascii=False)))
            total = len(filas)
            # Búsqueda binaria de cuántas filas entran.
            lo, hi = 1, total - 1
            mejor = None
            while lo <= hi:
                mid = (lo + hi) // 2
                parte = filas[-mid:] if clave in _LISTAS_CRONOLOGICAS else filas[:mid]
                aviso = {"campo": clave, "mostrados": mid, "total": total}
                if clave in _LISTAS_CRONOLOGICAS:
                    aviso["se_muestran"] = "los más recientes"
                prueba = {**resultado, clave: parte, "truncado": aviso}
                t = json.dumps(prueba, ensure_ascii=False)
                if len(t) <= tope:
                    mejor, lo = t, mid + 1
                else:
                    hi = mid - 1
            if mejor:
                return mejor

    return texto[:tope] + '\n[RESULTADO RECORTADO: el resto no entró y no está en estos datos]'


# Ventana del resumen semanal, en días hacia atrás desde hoy — lo que cuenta
# como "esta semana" para agenda de sesiones y el corte estricto del informe.
RESUMEN_DIAS = 7

# Ventana más amplia, SOLO para proyectos de ley: un proyecto presentado hace
# 10-13 días (fuera de la semana estricta) casi siempre sigue en su mismo
# estado inicial ("PRESENTADO", sin resolver) — mostrarlo como contexto
# vigente es de bajo riesgo. No se aplica a interpelaciones/noticias: esas sí
# pueden quedar obsoletas (resueltas, archivadas) en ese mismo lapso sin forma
# de saberlo desde los datos, así que ahí se mantiene el corte estricto de 7
# días (ver REGLA DE FECHA en resumen.md).
RESUMEN_CONTEXTO_DIAS = 15

# Herramientas fijas del resumen semanal — no se le deja la elección al
# router. Dejado a su criterio con tool_choice="required" terminaba llamando
# 7-8 herramientas de golpe (fetch_interpelaciones, fetch_comisiones,
# fetch_comisiones, fetch_agenda_camaras...) y reventaba el límite del proveedor,
# tumbando la función entera. Pasó con Groq y su TPM de 6k; con Gemini el techo
# es de requests por día, así que 7-8 llamadas por resumen queman la cuota
# igual de rápido y la lista fija sigue haciendo falta.
#
# fetch_interpelaciones sí se agregó a la lista fija: es la fuente de la
# noticia política más caliente de la semana (mociones contra ministros) y
# sin ella el resumen puede terminar hablando solo de trámite institucional
# mientras ignora lo más relevante — pasó en producción. fetch_comisiones
# sigue afuera: no aporta nada nuevo que buscar_destacados/fetch_agenda_pleno
# no cubran ya para un resumen semanal, así que agregarla sería puro peso extra.
RESUMEN_TOOLS = (
    ("buscar_proyectos",       {"dias": RESUMEN_CONTEXTO_DIAS}),
    ("buscar_destacados",      {}),
    ("fetch_agenda_pleno",     {}),
    ("fetch_agenda_camaras",   {"dias": RESUMEN_DIAS}),
    ("fetch_interpelaciones",  {}),
)

# Marcadores que indican que ya se mostró un expediente completo en el hilo.
EXPEDIENTE_MARKERS = (
    "FICHA DEL PROYECTO",
    "COMISIONES A LAS QUE FUE DERIVADO",
    "ACTOS DE TRABAJO POR COMISIÓN",
    "MI LECTURA",
)

PALABRAS_ANALISIS = (
    "analiza", "analizar", "resume", "resumir", "resumen", "fórmula legal",
    "formula legal", "qué propone", "que propone", "qué modifica", "que modifica",
    "artículo", "articulo", "deroga", "explica",
)

YT_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?v=|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)

# "proyectos de ley de los últimos N días" / "novedades de proyectos de
# ley..." — override determinístico del router. Probado en vivo, dos veces:
# el router (8B) es no determinístico para pedidos de "proyectos de ley
# recientes" — a veces sí llama a buscar_proyectos, a veces no llama a NADA
# y el modelo grande termina inventando una tabla completa de proyectos
# falsos (números, títulos, fechas, todo). La regla anti-invención del
# prompt ayuda pero no es 100% confiable — pasó en dos rondas de prueba
# distintas, con dos frases distintas ("...últimos 15 días..." y
# "...novedades de proyectos de ley en DIPUTADOS..."). Por eso la detección
# cubre ambos casos: un número explícito de días, o una palabra que implica
# "reciente" sin número — en ese caso se usa una ventana por defecto.
# No intenta preservar materia/autor del pedido original: se prioriza no
# inventar por sobre la precisión del filtro (SPLEY igual no filtra bien por
# materia — ver comentario en _fetch_spley_por_materia en scraper.py).
DEFAULT_DIAS_PROYECTOS = 15

# Un listado suelto muestra como mucho 15 filas (workflow_proyectos.md). Si le
# llegaban 100, el modelo mostraba 10-15 y decía "te muestro las 100". Solo
# cuando piden agrupar, contar o desglosar necesita el lote entero.
MAX_FILAS_LISTADO = 15
# Un cuadro agrupado necesita el lote entero. El router pedía limit=100 y en
# 15 días había 134 (15/10/2026): los encabezados sumaban 134, las tablas
# mostraban 91 y la nota decía "las primeras 100". El techo es de SPLEY, no
# del cuadro: 500 cubre de sobra una quincena.
MAX_FILAS_AGRUPADO = 500
# Lo único que usa la tabla compacta del cuadro agrupado
# (workflow_proyectos.md). Sin autores ni proponente, 134 proposiciones ocupan
# ~45 mil caracteres en vez de 76 mil, y entran sin recortar filas.
CAMPOS_AGRUPADO = ("numero", "fecha_presentacion", "titulo", "camara", "enlace")
AGRUPADO_RE = re.compile(
    r"\b(agrup\w*|cuadro|temas|clasific\w*|desglos\w*|resumen|bancadas?|"
    r"cu[aá]nt[oa]s|cantidad|total|todos|todas)\b", re.IGNORECASE)
DIAS_PROYECTOS_RE = re.compile(r"(\d+)\s*d[ií]as", re.IGNORECASE)
RECIENTE_RE = re.compile(r"\b(novedades|reciente|recientes|últim[oa]s?)\b", re.IGNORECASE)


# ── Atajo conversacional: saltear el router ────────────────────────────────
#
# prompts/router.md dice "usa SIEMPRE responder_directo" para saludos, cortesía
# y preguntas sobre el propio asistente. Medido contra Gemini: preguntarle eso
# al router cuesta un viaje de red completo que termina, sin excepción, en
# responder_directo — el 70% de la latencia de un "hola" se iba ahí. Cuando la
# respuesta del router es previsible con certeza, se la saltea.
#
# El criterio es deliberadamente estrecho: la regex ancla el mensaje ENTERO
# (^...$), así que "gracias, ahora dame los proyectos de ley" no matchea y sigue
# yendo al router. Ante cualquier duda se paga el router — equivocarse para el
# otro lado significa que el modelo grande responde sin datos, y este código ya
# tiene historial de inventar tablas de proyectos falsos cuando le falta la
# herramienta (ver _detecta_proyectos_por_dias).
#
# Los afirmativos sueltos ("sí", "dale", "ok") quedan AFUERA a propósito: si el
# turno anterior fue "¿quieres que busque los proyectos?", ese "sí" sí necesita
# herramienta y el router es quien tiene el contexto para verlo.
CONVERSACIONAL_RE = re.compile(
    r"^[\s¡¿]*(?:"
    r"hola|holis?|buenas|buen[oa]s?\s+(?:d[ií]as?|tardes|noches)|"
    r"qu[eé]\s+tal|c[oó]mo\s+(?:est[aá]s|va|andas|and[aá]s)|"
    r"gracias|muchas\s+gracias|mil\s+gracias|te\s+agradezco|"
    r"chau|adi[oó]s|hasta\s+luego|nos\s+vemos|"
    r"ja(?:ja)+|je(?:je)+|"
    r"qui[eé]n\s+(?:sos|eres)|c[oó]mo\s+te\s+llam[aá]s|"
    r"qu[eé]\s+(?:pod[eé]s|puedes|sab[eé]s|sabes)\s+hacer|"
    r"para\s+qu[eé]\s+(?:serv[ií]s|sirves)|"
    r"en\s+qu[eé]\s+(?:me\s+)?(?:pod[eé]s|puedes)\s+ayudar"
    r")[\s!¡?¿.,…\-]*$",
    re.IGNORECASE,
)

# Red de seguridad: si aparece cualquier término del dominio, va al router
# aunque la frase haya matcheado arriba.
DOMINIO_RE = re.compile(
    r"\b(proyecto|ley|leyes|comisi[oó]n|comisiones|congreso|senado|diputad|"
    r"sesi[oó]n|sesiones|pleno|dictamen|dictamenes|dict[aá]menes|citaci[oó]n|"
    r"moci[oó]n|votaci[oó]n|expediente|congresista|ministr|interpelaci[oó]n|"
    r"decreto|norma|agenda|pdf|documento)",
    re.IGNORECASE,
)


def _es_conversacional(texto: str) -> bool:
    """True solo si el mensaje entero es saludo, cortesía o meta-pregunta."""
    t = (texto or "").strip()
    if not t or len(t) > 80:
        return False
    if DOMINIO_RE.search(t):
        return False
    return bool(CONVERSACIONAL_RE.match(t))


def _detecta_proyectos_por_dias(texto: str) -> int | None:
    t = texto.lower()
    if "proyecto" not in t or "ley" not in t:
        return None
    m = DIAS_PROYECTOS_RE.search(t)
    if m:
        return int(m.group(1))
    if RECIENTE_RE.search(t):
        return DEFAULT_DIAS_PROYECTOS
    return None


# ── Corrección de nombres de congresistas en la respuesta final ────────────
#
# scraper.py normaliza los nombres de firmantes/autores a "Nombre Apellido"
# (ver _nombre_a_formato_natural y _normalizar_lista_autores) porque SPLEY
# los devuelve mezclados: unas veces "Apellido, Nombre", otras ya en orden
# natural, según qué endpoint respondió. Verificado en vivo (04/08/2026,
# probado con 3 variantes de instrucción distintas, incluyendo un ejemplo
# negativo explícito) que el modelo principal reescribe el nombre normalizado
# de vuelta a "Apellido, Nombre" en su respuesta pese a que el dato ya le
# llega limpio — es un estilo tan dominante en los documentos del Congreso
# que ninguna instrucción de prompt lo revirtió. Se corrige acá con un swap
# determinístico: solo se tocan los nombres que efectivamente trajeron las
# herramientas en este turno, nunca un patrón genérico de "Apellido, Nombre"
# que podría coincidir con texto no relacionado a personas.
_CAMPOS_NOMBRE = {"autor", "autor_principal", "coautores", "autores"}


def _extraer_nombres_normalizados(tool_msgs: list[dict]) -> set[str]:
    nombres: set[str] = set()

    def _recolectar(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in _CAMPOS_NOMBRE and isinstance(v, str) and v:
                    for parte in v.split(";"):
                        parte = parte.strip()
                        if parte and "," not in parte and " " in parte:
                            nombres.add(parte)
                else:
                    _recolectar(v)
        elif isinstance(obj, list):
            for item in obj:
                _recolectar(item)

    for msg in tool_msgs:
        contenido = msg.get("content", "")
        idx = contenido.find("{")
        if idx == -1:
            continue
        try:
            _recolectar(json.loads(contenido[idx:]))
        except (json.JSONDecodeError, ValueError):
            continue
    return nombres


def _fix_nombres_reformateados(texto: str, nombres_normalizados: set[str]) -> str:
    for nombre in nombres_normalizados:
        partes = nombre.split()
        if len(partes) < 2:
            continue
        for corte in range(1, len(partes)):
            variante = f"{' '.join(partes[corte:])}, {' '.join(partes[:corte])}"
            if variante in texto:
                texto = texto.replace(variante, nombre)
    return texto


# ── Verificación de citas ──────────────────────────────────────────────────
#
# El modelo a veces cita números de proyecto o enlaces que no estaban en los
# datos (pasó con proyectos "de salud mental" que no existían). La respuesta
# ya salió en streaming, así que no se puede borrar: se agrega una advertencia
# al final nombrando exactamente qué no se pudo verificar.
# El guion entre los dos años es opcional: el Congreso a veces publica
# "00088-20262031-CD" y el modelo lo escribe bien, "00088-2026-2031-CD".
# Sufijo de 1 o 2 letras: "-S" es el del Senado, y la agenda del 15/10/2026
# escribía "00098-2026-2031-d" para uno de Diputados. Con [A-Z]{2} esos no se
# reconocían en las fuentes y la respuesta cerraba con un falso "no pude
# verificar 00098-2026-2031-CD".
NUM_PROYECTO_RE = re.compile(r"\b(\d{1,5})\s*[-/]\s*(\d{4})(?:\s*-?\s*\d{4})?\s*-\s*([A-Za-z]{1,2})\b")
# "D" suelto es la Cámara de Diputados mal escrita: su sufijo es "CD".
_SUFIJOS_EQUIVALENTES = {"D": "CD"}
# El host solo tiene que parecerse al del Congreso ("congr"): un link con el
# dominio mal escrito ("wb2server.congrosgob.pe", visto el 15/10/2026 en el
# resumen semanal) no está en los datos y también se desenlaza.
LINK_CONGRESO_RE = re.compile(r"https?://[^\s)\]>\"'`/]*congr[^\s)\]>\"'`]*")


# Portales oficiales que el modelo puede sugerir aunque no vengan en los datos
# (verificados el 13/10/2026: responden 200). Cualquier otro link del
# Congreso que no esté en lo consultado se muestra como texto: Mistral
# inventaba "spley.congreso.gob.pe" (no existe) y "congreso.gob.pe/spley/" (404).
PORTALES_OFICIALES = (
    "https://wb2server.congreso.gob.pe/spley-portal/",
    "https://wb2server.congreso.gob.pe/smociones-portal/",
    "https://comunicaciones.congreso.gob.pe/agenda/",
    "https://diputados.congreso.gob.pe/sesiones-del-pleno/",
    "https://senado.congreso.gob.pe/sesiones_del_pleno/",
    "https://www.congreso.gob.pe/",
    "https://diputados.congreso.gob.pe/",
    "https://senado.congreso.gob.pe/",
)

_LINK_MD_CONGRESO_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s/]*congr[^)\s]*)\)")


def _norm_link(u: str) -> str:
    return u.rstrip(".,;:").rstrip("/")


def _links_permitidos(fuentes: str) -> set[str]:
    return ({_norm_link(u) for u in LINK_CONGRESO_RE.findall(fuentes)}
            | {_norm_link(u) for u in PORTALES_OFICIALES})


_EXPEDIENTE_NUM_RE = re.compile(r"/expediente/\d{4}/0*(\d+)")
_MENCION_PROYECTO_RE = re.compile(
    r"(?:\bPL|Proyecto de Ley|Proposici[oó]n Legislativa|Moci[oó]n)\s*(?:N\.?\s*[°º]?\s*)?0*(\d{1,5})\b",
    re.IGNORECASE)


def _numeros_mencionados(linea: str) -> set[int]:
    nums = {int(m.group(1)) for m in _MENCION_PROYECTO_RE.finditer(linea)}
    nums |= {int(m.group(1)) for m in NUM_PROYECTO_RE.finditer(linea)}
    return nums


# Gemini a veces escribe "[Ver documento]({https://...})": el link no funciona
# en la app y el filtro de links no lo reconoce (19/10/2026).
_LINK_CON_LLAVES_RE = re.compile(r"\]\(\{(https?://[^\s{}()]+)\}\)")


def _desenlazar(texto: str, permitidos: set[str]) -> str:
    """
    Quita los links del Congreso que no están en los datos ni son portales
    oficiales, y los de expediente que apuntan a otro proyecto que el que
    nombra la línea (visto: "PL 98 ... [Ver proyecto](.../expediente/2026/571)").
    """
    return "".join(_desenlazar_linea(linea, permitidos)
                   for linea in texto.splitlines(keepends=True))


def _desenlazar_linea(texto: str, permitidos: set[str]) -> str:
    mencionados = _numeros_mencionados(_LINK_MD_CONGRESO_RE.sub(r"\1", texto))

    def md(m):
        if _norm_link(m.group(2)) not in permitidos:
            return m.group(1)
        exp = _EXPEDIENTE_NUM_RE.search(m.group(2))
        if exp and mencionados and int(exp.group(1)) not in mencionados:
            return m.group(1)
        return m.group(0)

    def suelto(m):
        return m.group(0) if _norm_link(m.group(0)) in permitidos else ""

    texto = _LINK_MD_CONGRESO_RE.sub(md, texto)
    # Los que quedan son sueltos (los de un [texto](url) válido ya pasaron).
    partes = re.split(r"(\[[^\]\n]+\]\([^)\s]+\))", texto)
    return "".join(pt if i % 2 else LINK_CONGRESO_RE.sub(suelto, pt)
                   for i, pt in enumerate(partes))


# Razonamiento del modelo que se cuela como respuesta (Gemini por el shim de
# OpenAI): empieza hablando del pedido en tercera persona y termina con un
# "Redacto la respuesta..." pegado al texto real.
_INICIO_RAZONAMIENTO_RE = re.compile(
    r"^\s*(?:El usuario (?:pide|quiere|pregunta|solicita)|Reviso (?:los|el) (?:datos|resultado)|"
    r"Analizo|La instrucción dice|Debo (?:responder|revisar))", re.IGNORECASE)
_FIN_RAZONAMIENTO_RE = re.compile(
    r"(?:Redacto|Escribo|Preparo|Armo|Procedo a (?:redactar|escribir))[^.\n]*\.\s*")


# Mistral (ministral-14b, visto el 15/10/2026 en 2 de 13 preguntas) a veces
# "alinea" las columnas de una tabla con espacios y no para hasta agotar
# max_tokens: la respuesta quedaba en un encabezado y 13 mil espacios.
_DEGENERADO = " " * 120
# Ningún markdown legítimo necesita 8 espacios seguidos fuera de un bloque de
# código, y Diana no escribe código.
_RELLENO_RE = re.compile(r" {8,}")
CONTINUAR = ("La respuesta anterior se cortó. Continúa exactamente desde donde quedó, sin "
             "repetir nada de lo ya escrito y sin saludar. Escribe las tablas sin espacios de "
             "relleno, como | a | b |.")
SIN_RELLENO = ("Formato de tablas: escribe cada celda sin espacios de relleno, "
               "como | a | b |. Nunca alinees columnas con espacios.")
# Nombres internos de herramientas que un modelo chico a veces le muestra al
# usuario ("dime y te ayudo con `fetch_expediente`").
_NOMBRES_AMIGABLES = {
    "fetch_expediente": "el expediente completo",
    "leer_formula_legal": "la fórmula legal",
    "buscar_proyectos": "la búsqueda de proyectos",
    "rastrear_proyecto": "el estado del proyecto",
    "fetch_comisiones": "el cuadro de comisiones",
    "fetch_miembros_comision": "los integrantes de la comisión",
    "buscar_mociones": "el sistema de Mociones",
}
_NOMBRE_HERRAMIENTA_RE = re.compile(
    r"`?\b((?:fetch|buscar|leer|rastrear|responder)_[a-z_]+)\b`?")
_SEPARADOR_TABLA_RE = re.compile(r"^\s*\|\s*:?-{3,}", re.MULTILINE)


# Detalles de procedimiento que los modelos traen de memoria y suelen estar
# mal (o desactualizados desde el bicameral de 2026): "renunciar en 48 horas
# (art. 120)", "más de la mitad del número legal", "43 firmas". En texto
# libre, una línea con uno de estos que no aparece en las fuentes se quita.
_DETALLE_NO_VERIFICABLE_RE = re.compile(
    r"\b(?:art(?:í|i)culo|art\.)\s*\d+(?:\.\d+)?"
    r"|\b\d+\s*(?:horas|d(?:í|i)as(?:\s+(?:naturales|h(?:á|a)biles|calendario))?)\b"
    r"|\bmayor(?:í|i)a\s+(?:simple|absoluta|calificada)"
    r"|\bm(?:á|a)s de la mitad\b|\bun tercio\b|\bdos tercios\b|\b1/3\b|\b2/3\b"
    r"|\b\d+\s*(?:votos|firmas)\b"
    # Cálculos sobre el total ("32 de 130"): el modelo los saca de memoria.
    r"|\b\d+\s+de\s+(?:los\s+)?\d{2,}\b",
    re.IGNORECASE)

_UNIDADES = ["", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve", "diez",
             "once", "doce", "trece", "catorce", "quince", "dieciséis", "diecisiete", "dieciocho",
             "diecinueve", "veinte", "veintiuno", "veintidós", "veintitrés", "veinticuatro",
             "veinticinco", "veintiséis", "veintisiete", "veintiocho", "veintinueve"]
_DECENAS = {30: "treinta", 40: "cuarenta", 50: "cincuenta", 60: "sesenta", 70: "setenta",
            80: "ochenta", 90: "noventa"}
_ORDINALES = {"primer": 1, "segundo": 2, "tercer": 3, "cuarto": 4, "quinto": 5, "sexto": 6,
              "séptimo": 7, "octavo": 8, "noveno": 9, "décimo": 10}


def _numeros_en_letras_a_cifras(texto: str) -> str:
    """"setenta y dos horas" → "72 horas", "décimo día" → "10 día": las
    normas escriben los números en letras y el modelo, en cifras."""
    palabras = {w: i for i, w in enumerate(_UNIDADES) if w}
    for d, w in _DECENAS.items():
        palabras[w] = d
        for u in range(1, 10):
            palabras[f"{w} y {_UNIDADES[u]}"] = d + u
    palabras.update(_ORDINALES)
    for w in sorted(palabras, key=len, reverse=True):
        texto = re.sub(rf"\b{w}\b", str(palabras[w]), texto)
    return texto


def _canon(t: str) -> str:
    """"Art. 132", "art 132" y "Artículo 132" son lo mismo."""
    return re.sub(r"\bart(?:[íi]culo|\.)?\s*(\d)", r"artículo \1", t.lower())


def _quitar_no_verificable(texto: str, fuentes_min: str) -> tuple[str, int]:
    """Quita las líneas con detalles de procedimiento que no están en las fuentes."""
    quitadas = 0
    salida = []
    for linea in texto.splitlines(keepends=True):
        # Por número exacto: "5 días" no vale porque la fuente diga "15 días".
        # El detalle pasa por la misma conversión que las fuentes: si no,
        # "dos tercios" se buscaba contra "2 tercios" y se borraba siempre.
        if any(not re.search(r"(?<![\d/])" + re.escape(_canon(_numeros_en_letras_a_cifras(m.group(0).lower())))
                             + r"(?![\d])", fuentes_min)
               for m in _DETALLE_NO_VERIFICABLE_RE.finditer(linea)):
            quitadas += 1
            continue
        salida.append(linea)
    return "".join(salida), quitadas


def _listo_para_emitir(pendiente: str) -> bool:
    """
    Antes de mostrar la primera línea se espera a ver si la respuesta arranca
    bien: hasta el separador de la primera tabla (|---|), o 600 caracteres si
    no hay tabla. Así, si el modelo degenera en el encabezado de la tabla, se
    puede generar de nuevo sin que el usuario vea el arranque repetido.
    """
    return bool(_SEPARADOR_TABLA_RE.search(pendiente)) or len(pendiente) >= 600


def _quitar_razonamiento(texto: str) -> str:
    """Saca el razonamiento filtrado al comienzo de una respuesta, si lo hay."""
    if not _INICIO_RAZONAMIENTO_RE.match(texto):
        return texto
    finales = list(_FIN_RAZONAMIENTO_RE.finditer(texto))
    if finales:
        return texto[finales[-1].end():].lstrip()
    m = re.search(r"^(?:#|\||\*\*)", texto, re.MULTILINE)
    return texto[m.start():] if m else texto


_LISTA_NUMEROS_RE = re.compile(r"((?:\b\d{1,5}\s*(?:,|y|e)\s*)*\b\d{1,5})\s+de\s+(20\d\d)\b")


def _clave_proyecto(m: re.Match) -> tuple:
    # "00434-2026-2031-CD" y "434-2026-2031-CD" son el mismo proyecto.
    sufijo = m.group(3).upper()
    return int(m.group(1)), m.group(2), _SUFIJOS_EQUIVALENTES.get(sufijo, sufijo)


def _citas_no_verificadas(respuesta: str, fuentes: str) -> tuple[list[str], list[str]]:
    """Números de proyecto y enlaces del Congreso que están en la respuesta pero no en las fuentes."""
    nums_ok = {_clave_proyecto(m) for m in NUM_PROYECTO_RE.finditer(fuentes)}
    # "Propuestas Legislativas: 0008, 0013 y 0016 de 2026" (agenda del
    # 16/10/2026): el modelo las escribe "0016-2026-2031-CD". Número y año
    # están en la fuente; el sufijo, no.
    sin_sufijo = {(int(n), anio) for lista, anio in _LISTA_NUMEROS_RE.findall(fuentes)
                  for n in re.findall(r"\d{1,5}", lista)}
    links_ok = _links_permitidos(fuentes)
    nums, links = [], []
    for m in NUM_PROYECTO_RE.finditer(respuesta):
        clave = _clave_proyecto(m)
        if clave not in nums_ok and clave[:2] not in sin_sufijo and m.group(0) not in nums:
            nums.append(m.group(0))
    for u in LINK_CONGRESO_RE.findall(respuesta):
        u = u.rstrip(".,;:")
        if _norm_link(u) not in links_ok and u not in links:
            links.append(u)
    return nums, links


class ChatOrchestrator:
    """Ejecuta una vuelta completa de conversación sobre el historial dado."""

    def __init__(self, messages: list, extension: str | None = None):
        self.messages = messages or []
        # Largo de la respuesta: "corta", "media" (lo de siempre) o "larga".
        self.extension = extension if extension in EXTENSIONES else "media"
        ahora = ahora_lima()
        self.hoy = ahora.strftime("%d/%m/%Y")
        self.hoy_fecha = ahora.date()
        # Ventana del resumen semanal: los 7 días que terminan hoy.
        self.desde = (ahora - timedelta(days=RESUMEN_DIAS)).strftime("%d/%m/%Y")
        self.system_base = system_con_fecha(self.hoy)

        # Estado que rellena _analyze()
        self.last_msg = ""
        self.is_resumen = False
        self.forzar_dias_proyectos: int | None = None
        self.proyectos_agrupados = False
        self.contexto_resumen: list[dict] = []
        self.tabla_agenda_mostrada = False
        self.ultimos_resultados: dict = {}
        self.proyectos_items: list[dict] = []
        self.proyectos_total: int | None = None
        self.sector = None
        self.analizar_documento = False
        self.has_sesion = False
        self.has_expediente_en_contexto = False
        self.doc_en_contexto = False
        self.es_conversacional = False
        self.conversation: list = []

        # Estado que rellenan las fases 2 y 3
        self.tool_msgs: list = []
        self.tools_usados: list = []
        self.solo_responder_directo = False

    # ── Análisis del pedido ──────────────────────────────────────────────────

    def _analyze(self):
        """Clasifica el pedido para decidir el camino y armar el historial."""
        msgs = self.messages
        self.last_msg = msgs[-1].get("content", "") if msgs else ""
        low_last = self.last_msg.lower()

        # Resumen semanal: el frontend lo marca con un centinela.
        self.is_resumen = self.last_msg.strip().startswith("__RESUMEN_SEMANAL__")
        if self.is_resumen and ":" in self.last_msg:
            self.sector = self.last_msg.strip().split(":", 1)[1].strip()

        # "proyectos de ley de los últimos N días" — no is_resumen (que ya
        # tiene su propio set fijo de herramientas).
        if not self.is_resumen:
            self.forzar_dias_proyectos = _detecta_proyectos_por_dias(self.last_msg)

        # ¿Hay un PDF cargado? El frontend lo inyecta como mensaje de usuario.
        recientes = msgs[-6:]
        self.doc_en_contexto = any(
            "He cargado el documento" in (m.get("content", "") or "")
            for m in recientes if m.get("role") == "user"
        )
        # Páginas del documento completo que responden a esta pregunta (el
        # contexto inicial solo trae el comienzo de un PDF largo).
        self.paginas_doc = None
        if self.doc_en_contexto:
            self.paginas_doc = self._paginas_del_documento(recientes)
        pide_analisis = any(w in low_last for w in PALABRAS_ANALISIS)
        # Analizar un doc ya cargado se resuelve con el texto en contexto:
        # no hace falta ninguna herramienta de scraping.
        self.analizar_documento = self.doc_en_contexto and (
            pide_analisis or len(self.last_msg) < 60
        )

        self.has_sesion = (
            "youtube.com" in low_last or "youtu.be" in low_last
            or "transcript" in low_last or "[sesión" in low_last
        )

        # Saludo/cortesía puro: se saltea el router (ver CONVERSACIONAL_RE).
        # No aplica al resumen ni al override de proyectos, que ya tienen sus
        # propias herramientas fijas y ni pasan por Fase 1.
        self.es_conversacional = (
            not self.is_resumen
            and self.forzar_dias_proyectos is None
            and _es_conversacional(self.last_msg)
        )

        recent_assistant = " ".join(
            m.get("content", "") for m in msgs[-6:] if m.get("role") == "assistant"
        )
        self.has_expediente_en_contexto = any(
            marker in recent_assistant for marker in EXPEDIENTE_MARKERS
        )

        if self.is_resumen:
            base = (
                "Genera el resumen ejecutivo semanal completo del Congreso del Perú "
                f"cubriendo únicamente del {self.desde} al {self.hoy} "
                f"(últimos {RESUMEN_DIAS} días)."
            )
            if self.sector and self.sector != "general":
                base += (
                    f" Enfoca el análisis especialmente en el sector {self.sector} y los "
                    "proyectos de ley, noticias y agenda que impacten a ese sector."
                )
            self.conversation = [{"role": "user", "content": base}]
        else:
            self.conversation = msgs[-20:]

    def _paginas_del_documento(self, recientes: list) -> dict | None:
        m = None
        for msg in reversed(recientes):
            if msg.get("role") == "user":
                m = DOC_ID_RE.search(msg.get("content", "") or "")
                if m:
                    break
        if not m:
            return None
        try:
            paginas = documentos.paginas_relevantes(m.group(1), self.last_msg)
        except Exception as e:
            logger.warning("no se pudieron recuperar páginas del documento %s: %s", m.group(1), e)
            return None
        if not paginas:
            return None
        texto = "\n\n".join(f"[Página {n}]\n{t}" for n, t in paginas)
        return {"role": "user", "content": (
            "[Páginas del documento cargado que corresponden a la próxima pregunta — texto "
            "completo de esas páginas, con su número de página física. Responde con esto y "
            "cita las páginas.]\n" + texto)}

    def _con_paginas(self, msgs: list) -> list:
        """Inserta las páginas recuperadas justo antes de la última pregunta."""
        if not self.paginas_doc or not msgs:
            return msgs
        return msgs[:-1] + [self.paginas_doc] + msgs[-1:]

    @property
    def _short_circuit(self) -> bool:
        """Analizar doc o sesión no requiere Fase 1 ni 2."""
        return self.analizar_documento or (self.has_sesion and not self.is_resumen)

    # ── Atajo: documento o sesión en contexto ────────────────────────────────

    async def _run_short_circuit(self):
        system_p3 = self.system_base
        if self.analizar_documento:
            system_p3 += "\n" + WORKFLOW_PDF_FORMULA
        if self.has_sesion:
            system_p3 += "\n" + WORKFLOW_SESION
            ok = True
            async for ev in self._inject_transcript():
                if ev is None:          # centinela: sin transcript, ya se avisó
                    ok = False
                    break
                yield ev
            if not ok:
                return

        conversacion = self.conversation
        # Sobre un PDF cargado, una pregunta de procedimiento ("¿qué pasa si
        # lo censuran?") se responde con la Constitución y los Reglamentos:
        # el 18/10/2026 Mistral la contestó de memoria, con plazos falsos.
        if _es_procedimiento(self.last_msg):
            async for ev in self._ejecutar_herramientas([("consultar_normas", {"consulta": self.last_msg})]):
                yield ev
            system_p3 += "\n" + WORKFLOWS["consultar_normas"]
            conversacion = conversacion[:-1] + self.tool_msgs + conversacion[-1:]
        msgs = self._con_paginas([{"role": "system", "content": system_p3}] + conversacion)
        # 2048 cortaba a la mitad las respuestas sobre un PDF cargado (visto
        # el 18/10/2026: terminaba en "Detalle clave:"). Es un techo, no un costo.
        async for ev in self._stream_final(msgs, max_tokens=6000):
            yield ev

    async def _run_calendario(self):
        desde, dias = calendario.dias_pedidos(self.last_msg, self.hoy_fecha)
        yield sse.status("Armando el calendario con la agenda oficial...")
        d = await calendario.datos(desde, dias)
        self.tools_usados.append("calendario")
        partes = [f"## Agenda del Congreso — {calendario.titulo_fechas(d['fechas'])}", ""]
        if not d["error"] and d["tarjetas"]:
            partes += [calendario.marca(desde, dias), ""]
        partes.append(calendario.resumen(d))
        yield sse.text("\n".join(partes) + "\n")
        yield sse.DONE

    async def _inject_transcript(self):
        """
        Busca el transcript del video de YouTube del último mensaje y lo mete
        en la conversación. Emite None si no hay transcript disponible.
        """
        m = YT_ID_RE.search(self.last_msg)
        if not m:
            return

        yield sse.status("Obteniendo transcript de la sesión...")
        try:
            data = await fetch_transcript_youtube(m.group(1))
        except Exception as e:
            logger.warning("fetch_transcript_youtube falló: %s", e)
            data = None

        if data and data.get("ok") and data.get("text"):
            transcript_msg = {
                "role": "user",
                "content": (
                    f"[TRANSCRIPT DE LA SESIÓN — fuente: {data.get('source', 'youtube')}]\n"
                    f"{data['text']}\n"
                    "[FIN DEL TRANSCRIPT]"
                ),
            }
            self.conversation = (
                self.conversation[:-1] + [transcript_msg, self.conversation[-1]]
            )
            return

        # Sin subtítulos: responder sin gastar una llamada al modelo.
        yield sse.text(
            "No pude obtener el transcript de ese video (sin subtítulos disponibles "
            "o video privado). Para analizar la sesión puedes: (1) cargar el PDF del "
            "acta con el botón de adjunto, o (2) pegar el texto del transcript "
            "directamente en el chat."
        )
        yield sse.DONE
        yield None

    # ── Fase 1: elección de herramienta ──────────────────────────────────────

    def _router_messages(self) -> list:
        """
        Historial que se manda al router. Se recorta agresivamente: un PDF o un
        expediente en contexto son miles de tokens que no aportan nada a la
        elección de herramienta y revientan el TPM ya en la Fase 1.
        """
        # is_resumen ni pasa por acá — run() lo desvía a _phase2_resumen()
        # directo, sin Fase 1 (ver RESUMEN_TOOLS).
        if self.doc_en_contexto:
            return [{"role": "system", "content": ROUTER_PROMPT},
                    {"role": "user", "content": self.last_msg}]

        if self.has_expediente_en_contexto:
            ctx = (
                "[CONTEXTO: El asistente ya mostró el expediente completo de un proyecto "
                "en esta conversación (FICHA DEL PROYECTO, SEGUIMIENTO, COMISIONES, etc.). "
                "Si el usuario pregunta sobre ese expediente — comisiones, actos, predictamen, "
                "adjuntos, estado, autores — usa responder_directo. "
                "Solo llama fetch_expediente si pide OTRO proyecto diferente.]\n\n"
                f"Pregunta: {self.last_msg}"
            )
            return [{"role": "system", "content": ROUTER_PROMPT},
                    {"role": "user", "content": ctx}]

        return [{"role": "system", "content": ROUTER_PROMPT}] + self.messages[-4:]

    async def _phase1(self):
        """Devuelve el choice del router, o None si ya se emitió una respuesta."""
        try:
            return await llm.complete_router(self._router_messages(), tools=TOOLS)
        except Exception as e:
            logger.warning("Fase 1 (router) falló: %s", e)
            raise

    async def _phase1_fallback(self, exc):
        """
        El router falló. Si fue por un tool_call malformado, respondemos igual
        con el modelo grande y sin herramientas; si no, mostramos el error.
        """
        if not llm.is_tool_format_error(exc):
            yield sse.error(llm.friendly_error(exc))
            return

        msgs = [{"role": "system", "content": self.system_base}] + self.conversation
        async for ev in self._stream_final(msgs, max_tokens=2048):
            yield ev

    # ── Fase 2: ejecución de herramientas ────────────────────────────────────

    @staticmethod
    def _clean_args(raw: str) -> dict:
        try:
            args = json.loads(raw or "{}")
        except (ValueError, TypeError):
            return {}
        if not isinstance(args, dict):
            return {}
        if "limit" in args:
            try:
                args["limit"] = int(args["limit"])
            except (ValueError, TypeError):
                args["limit"] = 20
        return {k: v for k, v in args.items() if v != ""}

    # Herramientas donde repetir la llamada en el mismo turno nunca agrega
    # cobertura real — con el parámetro por defecto (sin camara) ya traen
    # todo. El router a veces llama esto una vez por cada cámara que el
    # usuario nombra (ej. "Senado y Diputados"), pensando que hace falta una
    # llamada por cámara — confirmado en vivo con fetch_comisiones, dos veces
    # seguidas en pruebas distintas, incluso después de aclarar la descripción
    # de la herramienta (el fix de prompt solo no alcanzó).
    TOOLS_UNA_SOLA_VEZ = {"fetch_comisiones"}

    @classmethod
    def _deduplicar_tool_calls(cls, real_calls: list) -> list:
        """
        Si una herramienta de TOOLS_UNA_SOLA_VEZ aparece más de una vez, se
        queda solo con la primera — las demás no aportan nada. La llamada que
        sobrevive se fuerza a args vacíos: si el router la mandó con
        camara='senado', quedarse con esos args tal cual perdería los enlaces
        de Diputados (fetch_comisiones con una cámara puntual NO incluye la
        otra — solo camara=None trae ambas). Sin argumentos garantiza la
        cobertura completa sin importar qué haya mandado el router.
        """
        vistas = set()
        resultado = []
        for tc in real_calls:
            name = tc.function.name
            if name in cls.TOOLS_UNA_SOLA_VEZ:
                if name in vistas:
                    continue
                vistas.add(name)
                tc = SimpleNamespace(id=tc.id, function=SimpleNamespace(name=name, arguments="{}"))
            resultado.append(tc)
        return resultado

    async def _phase2(self, choice):
        """Ejecuta las tool calls del router, emitiendo el estado de cada una."""
        if choice.finish_reason != "tool_calls" or not choice.message.tool_calls:
            return

        # responder_directo no es una herramienta real: es la señal de
        # "contesta con tu conocimiento, sin datos externos".
        real_calls = [tc for tc in choice.message.tool_calls
                      if tc.function.name != "responder_directo"]
        real_calls = self._deduplicar_tool_calls(real_calls)
        if not real_calls:
            if _pide_agenda(self.last_msg):
                # Una sesión o la agenda no se contestan de memoria. Visto el
                # 24/10/2026: con Gemini saturado (503), gemini-3-flash-preview
                # eligió responder_directo para "¿qué se va a tratar en la
                # sesión ... el 26/10/2026? Busca la agenda" y Diana dijo que
                # no la encontró sin haber consultado nada.
                logger.warning("El router no consultó la agenda pedida: se consulta igual")
                llamadas = [("fetch_agenda_camaras",
                             self._ajustar_args("fetch_agenda_camaras", {"dias": 14}))]
                async for ev in self._ejecutar_herramientas(llamadas):
                    yield ev
                return
            self.solo_responder_directo = True
            return

        # OJO: acá antes se armaba el intercambio nativo de function-calling de
        # OpenAI (mensaje "assistant" con tool_calls + mensaje "tool" por cada
        # resultado). Eso rompe con Gemini: exige un campo interno
        # ("thought_signature") atado a la respuesta original del modelo que
        # nosotros no tenemos cómo reconstruir a mano. Fase 3 nunca manda
        # `tools=` en su propio pedido (no es una llamada nativa real, ver
        # _stream_final) así que no hace falta ese formato — un mensaje de
        # texto plano con el resultado le sirve igual al modelo y funciona
        # con cualquier proveedor.
        llamadas = [(tc.function.name,
                     self._ajustar_args(tc.function.name, self._clean_args(tc.function.arguments)))
                    for tc in real_calls]
        async for ev in self._ejecutar_herramientas(llamadas):
            yield ev

    async def _phase2_tools_fijas(self, tools: tuple):
        """
        Corre una lista fija de herramientas directamente, sin pasar por el
        router — mismo formato de tool_calls que arma _phase2, pero con ids
        sintéticos en vez de los que devolvería el modelo. Usado cuando ya
        sabemos con certeza qué herramienta hace falta y no vale la pena
        (o es riesgoso) dejárselo a la elección del router de 8B — ver
        RESUMEN_TOOLS y _detecta_proyectos_por_dias.
        """
        llamadas = [(name, self._ajustar_args(name, dict(args)) if not self.is_resumen else args)
                    for name, args in tools]
        async for ev in self._ejecutar_herramientas(llamadas):
            yield ev

    async def _ejecutar_herramientas(self, llamadas: list):
        """
        Corre las herramientas EN PARALELO (hasta MAX_TOOLS_PARALELO a la vez)
        y agrega sus resultados a tool_msgs en el orden pedido.

        Antes iban una tras otra: el resumen semanal esperaba la suma de sus
        5 consultas al Congreso, cuando son independientes entre sí.

        Texto plano en vez del formato nativo de tool_calls (mensaje
        "assistant" + mensajes "tool"): rompe con Gemini, que exige un
        "thought_signature" atado a la respuesta original que no se puede
        reconstruir a mano. Fase 3 no manda `tools=`, así que no hace falta.
        """
        if not llamadas:
            return
        for name, _ in llamadas:
            self.tools_usados.append(name)
        etiquetas = list(dict.fromkeys(STATUS_LABELS.get(n, "Consultando el Congreso...")
                                       for n, _ in llamadas))
        yield sse.status(etiquetas[0] if len(etiquetas) == 1
                         else "Consultando en paralelo: " + " · ".join(e.rstrip(".") for e in etiquetas))

        sem = asyncio.Semaphore(MAX_TOOLS_PARALELO)

        async def una(name, args):
            async with sem:
                return await self._run_tool(name, args)

        resultados = await asyncio.gather(*(una(n, a) for n, a in llamadas))
        for (name, _), result in zip(llamadas, resultados):
            self.ultimos_resultados[name] = result
            if name == "buscar_proyectos" and self.is_resumen:
                result = _separar_por_semana(result, self.desde)
                if isinstance(result, dict):
                    self.contexto_resumen = result.pop("_contexto_vigente", [])
            elif name == "fetch_agenda_pleno" and self.is_resumen:
                result = _agenda_pleno_de_la_semana(result, self.desde)
            elif name == "fetch_interpelaciones" and self.is_resumen:
                result = _mociones_de_la_semana(result, self.desde)
            elif name in ("fetch_agenda_camaras", "fetch_agenda_comisiones") and not self.is_resumen:
                result = _agenda_de_los_dias(result, _dias_pedidos(self.last_msg), self.hoy_fecha)
                self.ultimos_resultados[name] = result
            elif name == "buscar_proyectos" and self.proyectos_agrupados:
                result = _compactar_para_agrupado(result)
                if isinstance(result, dict) and isinstance(result.get("items"), list):
                    self.proyectos_items = result["items"]
                    self.proyectos_total = result.get("total_disponible") or result.get("total")
            self.tool_msgs.append({
                "role": "user",
                "content": f"[Resultado de la herramienta {name}]\n"
                           f"(Datos que consultó el sistema para responder la última pregunta; "
                           f"el usuario no los envió ni los ve.)\n{_recortar_resultado(name, result)}",
            })

    def _ajustar_args(self, name: str, args: dict) -> dict:
        args = _corregir_numero_copiado(args, self.last_msg)
        if name == "buscar_proyectos" and args.get("camara"):
            args = _camara_solo_si_se_nombro(args, self.last_msg)
        if name in ("fetch_agenda_camaras", "fetch_agenda_comisiones"):
            necesarios = _dias_hasta_fecha_pedida(self.last_msg, self.hoy_fecha)
            if necesarios and int(args.get("dias") or 2) < necesarios:
                args = {**args, "dias": necesarios}
        if name == "fetch_interpelaciones" and args.get("ministro"):
            # "¿Hay alguna moción contra algún ministro?": Mistral llamaba con
            # ministro='Interior' y 'Salud' por su cuenta y se perdían las
            # demás mociones (16/10/2026). El filtro vale si el usuario lo nombró.
            if _sin_acentos_min(str(args["ministro"])) not in _sin_acentos_min(self.last_msg):
                args = {k: v for k, v in args.items() if k != "ministro"}
        if name == "buscar_mociones":
            # Igual que con el ministro: un filtro que el usuario no nombró
            # deja afuera mociones que sí pidió.
            pedido = _sin_acentos_min(self.last_msg)
            for campo in ("tipo", "texto"):
                palabras = [p[:6] for p in re.findall(r"\w{4,}", _sin_acentos_min(str(args.get(campo) or "")))]
                if campo in args and not all(p in pedido for p in palabras):
                    args = {k: v for k, v in args.items() if k != campo}
            if "dias" not in args and re.search(r"\besta semana\b", pedido):
                args["dias"] = 7
        if name == "fetch_agenda_pleno" and args.get("camara"):
            # "Dame la estructura de la Agenda del Pleno" no nombra cámara,
            # pero el router mandaba camara='congreso' y salía primero la del
            # Congreso unicameral de junio (16/10/2026). Solo vale si el
            # usuario la nombró.
            raiz = {"congreso": "congres", "senado": "senad", "diputados": "diputad"}.get(
                str(args["camara"]).lower().strip(), str(args["camara"]).lower()[:6])
            if raiz not in self.last_msg.lower():
                args = {k: v for k, v in args.items() if k != "camara"}
        if name in ("fetch_agenda_camaras", "fetch_agenda_comisiones"):
            # "¿Qué sesiones hay mañana?": el router mandaba dias=1, que es
            # solo hoy, y la agenda de hoy salía como si fuera la de mañana
            # (19/10/2026). dias cuenta desde hoy inclusive.
            minimo = max(_dias_pedidos(self.last_msg), default=0) + 1
            try:
                dias = int(args.get("dias") or 2)   # 2: default de las dos funciones
            except (ValueError, TypeError):
                dias = 2
            args["dias"] = max(dias, minimo)
        if name != "buscar_proyectos":
            return args
        # El pedido decía "últimos N días": que el router no pierda la ventana.
        if self.forzar_dias_proyectos and "dias" not in args and "numero" not in args:
            args["dias"] = self.forzar_dias_proyectos
        if AGRUPADO_RE.search(self.last_msg):
            args["limit"] = MAX_FILAS_AGRUPADO
            self.proyectos_agrupados = True
        else:
            args["limit"] = min(int(args.get("limit") or MAX_FILAS_LISTADO), MAX_FILAS_LISTADO)
        return args

    @staticmethod
    async def _run_tool(name: str, args: dict) -> dict:
        """
        Ejecuta una herramienta y normaliza cualquier fallo a 'sin_datos'.

        Un reintento corto ante excepción: los servidores del Congreso tienen
        hipos transitorios (timeout puntual, conexión caída) que no vuelven a
        pasar un segundo después — confirmado en vivo con buscar_proyectos,
        que falló una vez y funcionó perfecto al tiro siguiente contra la
        misma consulta. Sin esto, un hipo de 1 request tumbaba toda la
        respuesta con un "no puedo buscar ahora mismo".
        """
        if name not in TOOL_MAP:
            logger.warning("El modelo pidió una herramienta inexistente: %s", name)
            return {"sin_datos": True, "mensaje": f"Herramienta '{name}' no disponible."}

        en_cache = tool_cache.get(name, args)
        if en_cache is not None:
            logger.info("herramienta %s desde caché args=%s", name, args)
            return en_cache

        last_exc = None
        result = None
        ok = False
        tope = TOOL_TIMEOUT_POR_TOOL.get(name, TOOL_TIMEOUT_SECONDS)
        for intento in range(2):
            inicio = time.monotonic()
            try:
                with timed("herramienta", nombre=name, args=args, intento=intento + 1):
                    result = await asyncio.wait_for(TOOL_MAP[name](args), tope)
                ok = True
                break
            except Exception as e:
                last_exc = e
                # Si ya consumió el tope entero no se reintenta: duplicaba la
                # espera (2 × 60s) por una fuente que claramente no responde.
                agoto_el_tope = time.monotonic() - inicio >= tope * 0.95
                if intento == 0 and not agoto_el_tope:
                    logger.warning("Herramienta %s falló (intento 1/2), reintentando: %s", name, e)
                    await asyncio.sleep(1.5)
                    continue
                break

        if not ok:
            logger.error("Herramienta %s falló con args=%s: %s", name, args, last_exc)
            # "error", no "sin_datos": la fuente no respondió, que no es lo
            # mismo que "no hay resultados". Antes los dos casos llegaban
            # igual y el modelo afirmaba "no hay proyectos" cuando en
            # realidad SPLEY estaba caído.
            tipo = "timeout" if isinstance(last_exc, TimeoutError) else type(last_exc).__name__
            return {"error": "no_se_pudo_consultar",
                    "mensaje": (f"La fuente oficial no respondió ({tipo}). No se sabe si hay "
                                "datos: decile al usuario que no se pudo consultar y que reintente.")}

        if isinstance(result, dict) and "error" in result:
            return {"sin_datos": True,
                    "mensaje": result.get("error", "No hay información disponible.")}
        # Un OCR a medias no se guarda: el resto se sigue leyendo y la próxima
        # pregunta tiene que verlo, no la versión incompleta por 30 minutos.
        if not (isinstance(result, dict) and (result.get("sin_datos") or result.get("ocr_incompleto"))):
            result = tool_cache.put(name, args, result)
        return result

    # ── Fase 3: respuesta final ──────────────────────────────────────────────

    def _phase3_system(self) -> str:
        """Arma el system prompt: base compacta + solo los flujos que aplican."""
        if self.is_resumen:
            return resumen_con_fechas(self.hoy, self.desde)
        if self.solo_responder_directo or not self.tool_msgs:
            return self.system_base

        # Con tool results conviene SYSTEM_MINI (~800 tokens menos), salvo que
        # la herramienta tenga un workflow de formato propio que sí hace falta.
        needs_workflow = any(t in WORKFLOWS for t in self.tools_usados)
        if not needs_workflow:
            return SYSTEM_MINI.format(hoy=self.hoy)

        system_p3 = self.system_base
        for t in self.tools_usados:
            if t in WORKFLOWS:
                system_p3 += "\n" + WORKFLOWS[t]
        return system_p3

    def _phase3_max_tokens(self) -> int:
        if self.is_resumen:
            # Reporte multi-tema con links y agenda. Con 3500 se cortaba a
            # mitad de la agenda (visto 27/09/2026: terminaba en "**28/"):
            # en Gemini el razonamiento interno también descuenta de acá.
            # Es un techo, no un costo: solo se paga lo generado.
            return 12000
        if "fetch_expediente" in self.tools_usados:
            return 8000
        if self.tools_usados:
            # Proyectos/agenda: respuesta más corta, menos presión sobre el TPM.
            #
            # Salvo cuando la herramienta devolvió un listado grande. Una fila
            # de la tabla de proposiciones ronda los 70 tokens, así que un
            # "últimos 15 días" (89 proyectos) necesita más de 6000 y con 1800
            # la tabla se cortaba a la cuarta fila, en mitad de un título.
            # El presupuesto sigue el tamaño de lo que vino en vez de ser fijo:
            # así el caso grande entra entero sin inflar cada respuesta corta,
            # que son la mayoría.
            # 1800 cortaba la tabla a la mitad: 15 filas con título completo
            # y autores rondan 2500 tokens, y en Gemini el razonamiento
            # interno también descuenta de este presupuesto. Es un techo, no
            # un costo: solo se paga lo que se genera.
            chars = sum(len(m.get("content") or "") for m in self.tool_msgs)
            if self.proyectos_agrupados and chars > 30000:
                # Cuadro agrupado completo: 134 filas con link rondan 12 mil
                # tokens, más el razonamiento interno de Gemini.
                return 24000
            return 14000 if chars > 12000 else 8000
        # Conversación libre: "larga" necesita más margen para no cortarse.
        return 6000 if self.extension == "larga" else 4000

    async def _stream_final(self, msgs, max_tokens):
        """
        Streaming de Fase 3 con reintento sobre rate limit.

        Si este turno trajo nombres de congresistas de una herramienta, el
        texto se corrige (ver _fix_nombres_reformateados) LÍNEA POR LÍNEA: se
        emite cada línea apenas se completa. Antes se bufereaba la respuesta
        entera y el usuario no veía nada hasta el final — la línea base medía
        primer texto ≈ total (13.7s de 13.8s) en cada búsqueda de proyectos.
        Un nombre nunca cruza un salto de línea (cada fila de tabla trae el
        suyo), así que corregir por línea da el mismo resultado.
        """
        nombres = _extraer_nombres_normalizados(self.tool_msgs) if self.tool_msgs else set()
        permitidos = _links_permitidos(
            "\n".join(str(m.get("content") or "") for m in msgs + self.messages))

        # Texto libre (sin herramientas o sobre un documento cargado): los
        # detalles de procedimiento que no están en las fuentes se quitan.
        filtrar = bool(self._respaldo_preferido())
        fuentes_min = _canon(_numeros_en_letras_a_cifras(
            "\n".join(str(m.get("content") or "") for m in msgs + self.messages).lower())) if filtrar else ""
        omitidas = {"n": 0}

        def limpio(texto):
            texto = _RELLENO_RE.sub(" ", texto)
            texto = _LINK_CON_LLAVES_RE.sub(r"](\1)", texto)
            if filtrar:
                texto, n = _quitar_no_verificable(texto, fuentes_min)
                omitidas["n"] += n
            if self.tabla_agenda_mostrada:
                # La tabla ya la mostró el código: Mistral la repetía igual.
                texto = re.sub(r"(?m)^\s*\|.*(?:\n|$)", "", texto)
            texto = _NOMBRE_HERRAMIENTA_RE.sub(lambda m: _NOMBRES_AMIGABLES.get(m.group(1), "esa consulta"), texto)
            texto = _desenlazar(texto, permitidos)
            return _fix_nombres_reformateados(texto, nombres) if nombres else texto

        completo = ""
        aviso_corte = ""
        # Resumen semanal: la sección "Contexto vigente" la arma el código y
        # va justo antes de "## Agenda de sesiones".
        contexto = {"bloque": _bloque_contexto(self.contexto_resumen) if self.is_resumen else ""}

        def con_contexto(texto):
            if contexto["bloque"]:
                m = re.search(r"(?m)^## Agenda de sesiones", texto)
                if m:
                    texto = texto[:m.start()] + contexto["bloque"] + texto[m.start():]
                    contexto["bloque"] = ""
            return texto
        # Segundo intento solo si el primero degeneró antes de mostrar nada.
        # Largo que eligió el usuario: afecta la redacción, no los datos.
        nota = NOTA_EXTENSION.get(self.extension)
        if nota and msgs and msgs[0].get("role") == "system":
            msgs = [{**msgs[0], "content": f"{msgs[0]['content']}\n\n{nota}"}] + msgs[1:]
        # La instrucción va dentro del system existente: algunos proveedores
        # no aceptan dos mensajes system.
        reintento = ([{**msgs[0], "content": f"{msgs[0]['content']}\n\n{SIN_RELLENO}"}] + msgs[1:]
                     if msgs and msgs[0].get("role") == "system" else msgs)
        # 1) normal; 2) mismo proveedor con la instrucción de no rellenar;
        # 3) otro proveedor de la cadena. Mistral degenera igual con la
        # instrucción y con frequency_penalty (probado el 15/10/2026 en las
        # tablas de agenda), así que el tercero saltea al que falló.
        intentos = [msgs, reintento, reintento]
        excluir: tuple = ()
        continuado = False
        n_intento = -1
        while n_intento + 1 < len(intentos):
            n_intento += 1
            msgs_intento = intentos[n_intento]
            pendiente = ""
            # Mientras el comienzo parezca razonamiento filtrado, no se emite
            # nada: se decide al completarse la primera línea (o el final).
            revisando_inicio = True
            degenerado = False
            info: dict = {}
            gen = llm.stream(msgs_intento, max_tokens=max_tokens, excluir=excluir, info=info,
                             preferir=self._respaldo_preferido())
            try:
                async for kind, payload in gen:
                    if kind == "text":
                        # Siempre por línea: un link se limpia entero, nunca a medias.
                        pendiente += payload
                        if _DEGENERADO in pendiente[-(len(payload) + len(_DEGENERADO)):]:
                            degenerado = True
                            break
                        if not completo and not _listo_para_emitir(pendiente):
                            continue
                        if revisando_inicio:
                            if "\n" not in pendiente and len(pendiente) < 300:
                                continue
                            if _INICIO_RAZONAMIENTO_RE.match(pendiente):
                                continue  # se limpia completo al final
                            revisando_inicio = False
                        corte = pendiente.rfind("\n")
                        if corte < 0 and len(pendiente) > 1500:
                            # Párrafo larguísimo sin saltos: cortar en el último punto
                            # para no retener todo; un nombre no lleva ". " adentro.
                            corte = pendiente.rfind(". ")
                        if corte >= 0:
                            listo, pendiente = pendiente[:corte + 1], pendiente[corte + 1:]
                            listo = con_contexto(limpio(listo))
                            completo += listo
                            yield sse.text(listo)
                    elif kind == "status":
                        yield sse.status(payload)
                    elif kind == "error":
                        respaldo = "" if completo else self._respuesta_sin_ia()
                        if respaldo:
                            yield sse.text(respaldo)
                            yield sse.DONE
                            return
                        if pendiente:
                            listo = limpio(pendiente)
                            completo += listo
                            yield sse.text(listo)
                        yield sse.error(payload)
                        return
            finally:
                await gen.aclose()
            if degenerado:
                logger.warning("Respuesta degenerada (relleno de espacios), intento=%d, ya emitido=%d",
                               n_intento + 1, len(completo))
                if not completo and n_intento == 0:
                    yield sse.status("La respuesta salió mal formada, generándola de nuevo...")
                    continue
                if not completo and n_intento == 1 and info.get("proveedor") and \
                        len(llm.provider_chain()) > len(excluir) + 1:
                    excluir = excluir + (info["proveedor"],)
                    yield sse.status("Probando con otro proveedor de IA...")
                    continue
                respaldo = "" if completo else self._respuesta_sin_ia()
                if respaldo:
                    pendiente, revisando_inicio = respaldo, False
                    break
                if completo and not continuado:
                    # Degeneró a mitad de camino (Mistral, en la segunda tabla
                    # de un expediente: 16/10/2026). Lo mostrado no se puede
                    # borrar: se le pide que siga desde ahí, sin relleno.
                    continuado = True
                    intentos.append(reintento + [
                        {"role": "assistant", "content": completo},
                        {"role": "user", "content": CONTINUAR}])
                    n_intento = len(intentos) - 2
                    yield sse.status("Completando la respuesta...")
                    continue
                pendiente = pendiente.rstrip()
                aviso_corte = ("\n\n*La respuesta se cortó porque el modelo generó texto mal "
                               "formado. Vuelve a preguntar o cambia de proveedor en Ajustes.*")
            break
        if pendiente:
            if revisando_inicio:
                pendiente = _quitar_razonamiento(pendiente)
            listo = con_contexto(limpio(pendiente))
            completo += listo
            yield sse.text(listo)
        if contexto["bloque"] and completo:
            completo += "\n\n" + contexto["bloque"]
            yield sse.text("\n\n" + contexto["bloque"])
        if aviso_corte:
            yield sse.text(aviso_corte)
        if omitidas["n"]:
            nota = ("\n\n*Omití detalles de procedimiento (plazos, artículos o mayorías) que no "
                    "están en las fuentes consultadas: el modelo los traía de memoria y pueden "
                    "estar desactualizados desde el Congreso bicameral.*")
            completo += nota
            yield sse.text(nota)
        aviso = self._verificar_citas(completo, msgs)
        if aviso:
            yield sse.text(aviso)
        yield sse.DONE

    def _datos_agenda(self) -> dict | None:
        datos = (self.ultimos_resultados.get("fetch_agenda_comisiones")
                 or self.ultimos_resultados.get("fetch_agenda_camaras"))
        return datos if isinstance(datos, dict) and datos.get("sesiones") else None

    def _respaldo_preferido(self) -> tuple:
        """
        Respaldo que va primero si el proveedor principal falla.

        En respuestas de texto libre (preguntas sobre un PDF cargado o una
        sesión, conversación sin herramientas), Mistral gratis inventaba
        artículos, plazos y precedentes ("renunciar en 48 horas, art. 120")
        aunque el prompt lo prohíbe; Groq (gpt-oss) se atiene a la fuente
        (probado el 18/10/2026). Con datos grandes (tablas de proyectos) Groq
        no sirve: corta en 8000 tokens por pedido y recorta filas.
        """
        texto_libre = (self._short_circuit or self.solo_responder_directo or not self.tool_msgs
                       or set(self.tools_usados) <= {"consultar_normas"})
        return ("groq",) if texto_libre and not self.is_resumen else ()

    def _respuesta_sin_ia(self) -> str:
        """
        Agenda armada directo de los datos oficiales, para cuando ningún
        proveedor de IA puede redactar (16/10/2026, con Mistral degenerando:
        Groq sin responder, Gemini sin cuota). Solo
        para la agenda: es una tabla, no necesita redacción.
        """
        datos = self._datos_agenda()
        if not datos or self.tabla_agenda_mostrada:
            return ""
        solo = bool("fetch_agenda_comisiones" in self.ultimos_resultados
                    or re.search(r"comisi", self.last_msg, re.IGNORECASE))
        return ("*Diana no pudo redactar la respuesta con IA en este momento "
                "(proveedores saturados). Estos son los datos de la agenda oficial, tal cual:*\n\n"
                + _tabla_agenda(datos, solo))

    def _toca_tabla_agenda(self) -> bool:
        """
        Sesiones de comisión: la tabla la arma el código y la IA solo escribe
        "Mi lectura". Mistral dejaba afuera la columna de la comisión (tomaba
        literal "fecha, hora, lugar y link") o una sesión entera (16/10/2026).
        """
        return (not self.is_resumen and self._datos_agenda() is not None
                and bool(re.search(r"comisi", self.last_msg, re.IGNORECASE))
                and len(self.tools_usados) == 1)

    def _verificar_citas(self, respuesta: str, msgs: list) -> str:
        # Fuentes: lo que el modelo tuvo delante (resultados de herramientas,
        # PDF o transcript cargado, turnos anteriores ya verificados).
        fuentes = "\n".join(str(m.get("content") or "") for m in msgs + self.messages)
        # La sección "Contexto vigente" la escribe el código con datos que el
        # modelo no vio: también son fuente.
        if self.contexto_resumen:
            fuentes += "\n" + json.dumps(self.contexto_resumen, ensure_ascii=False)
        nums, links = _citas_no_verificadas(respuesta, fuentes)
        if not nums and not links:
            return ""
        logger.warning("Citas no verificadas en la respuesta: proyectos=%s enlaces=%s "
                       "(herramientas: %s)", nums, links, self.tools_usados)
        partes = []
        if nums:
            partes.append("números de proyecto " + ", ".join(nums))
        if links:
            partes.append("enlaces " + ", ".join(links))
        return ("\n\n---\n**Ojo:** no pude verificar " + " y ".join(partes) +
                " contra los datos consultados al Congreso. Pueden estar mal: "
                "confírmalos en el portal SPLEY antes de usarlos.")

    # ── Punto de entrada ─────────────────────────────────────────────────────

    async def run(self):
        """
        Generador de eventos SSE para una vuelta completa de conversación.

        Cualquier excepción termina en un evento de error legible: sin esto el
        stream se cortaba a mitad y el frontend se quedaba sin saber qué pasó.
        """
        inicio = time.monotonic()
        primer_texto = None
        resultado = "ok"
        try:
            async for ev in self._run():
                if primer_texto is None and ev.startswith('data: {"text"'):
                    primer_texto = time.monotonic() - inicio
                yield ev
        except (GeneratorExit, asyncio.CancelledError):
            resultado = "cancelado"
            raise
        except Exception as e:
            resultado = "error"
            logger.exception("Chat falló (último mensaje: %.120r)", self.last_msg)
            yield sse.error(llm.friendly_error(e))
            yield sse.DONE
        finally:
            # Una línea por vuelta con lo que importa para la línea base de
            # rendimiento (scripts/medir_chat.py la lee del log): cuánto tardó
            # el usuario en ver texto y cuánto la respuesta entera.
            logger.info("CHAT_METRICA resultado=%s primer_texto=%s total=%.2fs herramientas=%s",
                        resultado, f"{primer_texto:.2f}s" if primer_texto is not None else "-",
                        time.monotonic() - inicio, ",".join(map(str, self.tools_usados)) or "-")

    async def _run(self):
        self._analyze()
        logger.info("Chat: %d mensajes, resumen=%s, proyectos_dias=%s, conversacional=%s, atajo=%s",
                    len(self.messages), self.is_resumen, self.forzar_dias_proyectos,
                    self.es_conversacional, self._short_circuit)

        # "Dame el calendario de hoy": grilla armada con la agenda oficial,
        # sin modelo (services/calendario). Sobre un PDF cargado no: ahí
        # "calendario" es parte de la pregunta sobre el documento.
        if not self.is_resumen and not self.analizar_documento and calendario.pide_calendario(self.last_msg):
            async for ev in self._run_calendario():
                yield ev
            return

        if self._short_circuit:
            async for ev in self._run_short_circuit():
                yield ev
            return

        if self.is_resumen:
            # Herramientas fijas — nada de router acá (ver RESUMEN_TOOLS).
            async for ev in self._phase2_tools_fijas(RESUMEN_TOOLS):
                yield ev
        elif self.forzar_dias_proyectos is not None:
            # "proyectos de ley de los últimos N días". Primero el router,
            # porque sabe extraer el tema ("de SALUD de los últimos 15 días");
            # forzar la búsqueda de entrada descartaba el tema. Pero el router
            # a veces no busca nada y el modelo inventaba una tabla entera
            # (ver _detecta_proyectos_por_dias): en ese caso se fuerza.
            choice = None
            try:
                choice = await self._phase1()
            except Exception as e:
                logger.warning("Router falló en pedido de proyectos por días, se fuerza: %s", e)
            llamadas = (choice.message.tool_calls or []) if choice is not None else []
            if any(tc.function.name == "buscar_proyectos" for tc in llamadas):
                async for ev in self._phase2(choice):
                    yield ev
            else:
                tools = (("buscar_proyectos", {"dias": self.forzar_dias_proyectos}),)
                async for ev in self._phase2_tools_fijas(tools):
                    yield ev
        elif self.es_conversacional:
            # Saludo o cortesía: el router siempre contesta responder_directo
            # acá, así que se ahorra ese viaje de red entero (ver
            # CONVERSACIONAL_RE). Fase 3 queda igual que si hubiera pasado por
            # el router: mismo system prompt, mismo historial, sin tool_msgs.
            logger.info("Atajo conversacional: se saltea el router")
            self.solo_responder_directo = True
        else:
            try:
                choice = await self._phase1()
            except Exception as e:
                async for ev in self._phase1_fallback(e):
                    yield ev
                return

            async for ev in self._phase2(choice):
                yield ev

        # Pregunta de procedimiento sin herramientas (el router eligió
        # responder_directo): se le agregan los artículos que corresponden.
        if (not self.is_resumen and "consultar_normas" not in self.tools_usados
                and (self.solo_responder_directo or not self.tool_msgs)
                and _es_procedimiento(self.last_msg)):
            async for ev in self._ejecutar_herramientas([("consultar_normas", {"consulta": self.last_msg})]):
                yield ev

        # Con tool results el contexto ya viene del resultado; mandar 20 mensajes
        # extra dispara el TPM. Con herramientas: solo los últimos 4.
        conv_p3 = self.messages[-4:] if self.tool_msgs else self.conversation
        # Los datos van ANTES de la pregunta: puestos al final, el último
        # mensaje "del usuario" era un bloque de datos y el modelo respondía
        # como si el usuario se los hubiera traído ("los que acabas de traer"),
        # o arrancaba de cero con un saludo a mitad de la conversación.
        msgs = self._con_paginas(
            [{"role": "system", "content": self._phase3_system()}]
            + conv_p3[:-1]
            + self.tool_msgs
            + conv_p3[-1:]
        )

        if self._toca_cuadro_por_temas():
            yield sse.status(f"Clasificando {len(self.proyectos_items)} proposiciones por tema...")
            cuadro = await self._armar_cuadro_por_temas()
            if cuadro:
                yield sse.text(cuadro)
                yield sse.DONE
                return

        if self._toca_tabla_agenda():
            solo = True
            tabla = _tabla_agenda(self._datos_agenda(), solo)
            yield sse.text(tabla + "\n")
            self.tabla_agenda_mostrada = True
            msgs = [{**msgs[0], "content": (
                f"{msgs[0]['content']}\n\nYA SE LE MOSTRÓ AL USUARIO esta parte de la respuesta, "
                f"armada con los datos oficiales:\n\n{tabla}\nAhora escribe SOLO la sección "
                "\"### Mi lectura\": 2-3 líneas sobre qué sesión conviene seguir y por qué. No "
                "repitas la tabla ni agregues otras secciones.")}] + msgs[1:]
            async for ev in self._stream_final(msgs, 1500):
                yield ev
            return

        async for ev in self._stream_final(msgs, self._phase3_max_tokens()):
            yield ev

    def _toca_cuadro_por_temas(self) -> bool:
        """
        Cuadro de proposiciones "por temas" con más filas que un listado.

        Con 134 proposiciones (15/10/2026) el modelo armaba las tablas él
        mismo y perdía la cuenta: 4 sin poner, 1 repetida, encabezados que no
        coincidían con sus filas. Ahora el modelo solo clasifica y el código
        arma las tablas y los conteos.
        """
        return (self.proyectos_agrupados and not self.is_resumen
                and len(self.proyectos_items) > MAX_FILAS_LISTADO
                and bool(POR_TEMAS_RE.search(self.last_msg)))

    async def _armar_cuadro_por_temas(self) -> str | None:
        items = [p for p in self.proyectos_items if p.get("numero")]
        numeros = [p["numero"] for p in items]
        # Ids cortos en vez del número completo: la respuesta baja de ~8 mil
        # a ~1 mil caracteres (Mistral tardaba 45-220 s en escribir los 138
        # números y a veces cerraba mal el JSON).
        lista = "\n".join(f"{i} | {p.get('titulo') or ''}" for i, p in enumerate(items, 1))
        msgs = [{"role": "system", "content": PROMPT_CLASIFICAR},
                {"role": "user", "content": f"Pedido del usuario: {self.last_msg}\n\n{lista}"}]
        clasificacion = None
        for intento in range(2):
            texto = ""
            try:
                async for kind, payload in llm.stream(msgs, max_tokens=4000, temperature=0.1):
                    if kind == "text":
                        texto += payload
                    elif kind == "error":
                        logger.warning("clasificación por temas falló: %s", payload)
                        return None
            except Exception as e:
                logger.warning("clasificación por temas falló: %s", e)
                return None
            clasificacion = _parsear_clasificacion(texto, numeros)
            if clasificacion is not None:
                break
            logger.warning("clasificación por temas sin JSON válido (intento %d): %r",
                           intento + 1, texto[:300])
        if clasificacion is None:
            return None
        grupos, lectura = clasificacion
        return _cuadro_por_temas(items, grupos, lectura, self.proyectos_total)
