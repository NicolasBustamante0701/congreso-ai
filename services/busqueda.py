"""
Búsqueda unificada de la barra superior.

Una consulta va, en paralelo, a cada fuente donde puede haber algo:
  proyectos       SPLEY por tema (palabra en el título) — fuente oficial
  transcripciones lo que se dijo en las sesiones ya transcritas (FTS local)
  agenda          actividades de los próximos 14 días (agenda oficial)
Un número de proyecto se reconoce aunque venga dentro de una frase ("de qué
trata el PL 00172-2026-2031?", "proyecto de ley 172") y entonces se busca por
número en SPLEY, no como palabras del título.

Cada fuente informa su propio estado (ok / error) y por qué es relevante
cada resultado: si una fuente no responde se dice, en vez de devolver "no
hay resultados". No hay ranking semántico: coincidencia literal y BM25,
que es lo que se puede explicar.
"""
import asyncio
import re

from services import transcripts

# Con periodo, en cualquier parte de la consulta: "00172-2026-2031",
# "00571-2026-2031-CD", "14864/2025-CR". Antes tenía que ser la consulta
# entera, así que "de qué trata el PL 00172-2026-2031?" se buscaba como tema
# y salían proyectos cuyo título solo decía "2026-2031".
RE_NUMERO = re.compile(
    r"(?<![\d/-])\d{1,5}\s*[-/]\s*20\d{2}(?:\s*-\s*20\d{2})?(?:\s*-\s*[A-Z]{1,2})?(?![\w-])", re.I)
# Sin periodo, solo si se dice que es un proyecto: "PL 172", "P.L. N° 172",
# "proyecto de ley 172". Un número suelto ("ley 30220") no es de proyecto.
RE_NUMERO_SUELTO = re.compile(
    r"\b(?:p\.?\s*l\.?|proyectos?(?:\s+de\s+ley)?|proposici[oó]n(?:\s+legislativa)?)"
    r"\s*(?:n[°º.o]?\s*)?(\d{1,5})(?![\d/-])", re.I)
TIMEOUT_FUENTE = 25


def numero_en(q: str) -> str | None:
    """El número de proyecto que trae la consulta, o None."""
    for m in RE_NUMERO.finditer(q):
        numero = re.sub(r"\s+", "", m.group(0)).upper()
        # "proyectos del periodo 2026-2031" nombra un periodo, no un proyecto.
        if not re.fullmatch(r"20\d{2}-20\d{2}", numero):
            return numero
    m = RE_NUMERO_SUELTO.search(q)
    return m.group(1) if m else None


def _palabras(q: str) -> list[str]:
    # Mismas palabras clave que la búsqueda de proyectos (mayúsculas, sin
    # acentos ni relleno): con "dame", "ver", etc. como palabras obligatorias,
    # una pregunta escrita en frase nunca encontraba nada en la agenda.
    from scraper import _keywords_materia
    return _keywords_materia(q)


async def _proyectos(q: str) -> dict:
    from scraper import _fetch_spley_por_materia, fetch_proyectos
    # Con relacionados: primero los títulos con todas las palabras y después,
    # marcados, los que tienen solo alguna ("retrasos aéreos" no dice
    # "transporte" pero es lo que se busca en "transporte aéreo").
    r = await _fetch_spley_por_materia(q, limit=40, relacionados=True)
    if r is None:
        r = await fetch_proyectos(materia=q, limit=10)
    if r.get("error"):
        return {"estado": "error", "detalle": r["error"]}
    items = r.get("items") or []
    return {"estado": "ok", "total": r.get("total_disponible") or len(items),
            "criterio": r.get("criterio") or f"título contiene «{q}»",
            "items": [{k: p.get(k, "") for k in ("numero", "titulo", "estado", "fecha_presentacion", "camara", "enlace", "coincide_solo")}
                      for p in items]}


async def _proyecto_por_numero(numero: str) -> dict:
    from scraper import fetch_proyectos
    r = await fetch_proyectos(numero=numero, limit=10)
    if r.get("error"):
        return {"estado": "error", "detalle": r["error"]}
    items = r.get("items") or []
    return {"estado": "ok", "total": len(items),
            "criterio": f"número {numero} en SPLEY",
            "vacio": f"SPLEY no tiene ningún proyecto con el número {numero}. Revisa el número o el periodo.",
            "items": [{k: p.get(k, "") for k in ("numero", "titulo", "estado", "fecha_presentacion", "camara", "enlace")}
                      for p in items]}


async def _agenda(q: str) -> dict:
    from scraper import fetch_agenda_camaras
    r = await fetch_agenda_camaras(dias=14)
    if r.get("error"):
        return {"estado": "error", "detalle": r["error"]}
    from scraper import _sin_acentos
    palabras = _palabras(q)
    def coincide(s):
        texto = _sin_acentos(" ".join(str(s.get(k, "")) for k in ("tema", "lugar", "organiza", "camara")))
        return palabras and all(p in texto for p in palabras)
    items = [s for s in r.get("sesiones", []) if coincide(s)]
    return {"estado": "ok", "total": len(items), "criterio": "todas las palabras en tema, lugar u organizador",
            "items": items[:10]}


async def _transcripciones(q: str) -> dict:
    items = transcripts.buscar(q, limite=10)
    return {"estado": "ok", "total": len(items), "criterio": "palabras en lo transcrito (BM25)", "items": items}


async def buscar(q: str) -> dict:
    q = q.strip()
    numero = numero_en(q)

    async def con_tope(nombre, coro):
        try:
            return nombre, await asyncio.wait_for(coro, TIMEOUT_FUENTE)
        except TimeoutError:
            return nombre, {"estado": "error", "detalle": f"no respondió en {TIMEOUT_FUENTE} s"}
        except Exception as e:
            return nombre, {"estado": "error", "detalle": type(e).__name__}

    tareas = [con_tope("transcripciones", _transcripciones(q))]
    if numero:
        tareas.append(con_tope("proyectos", _proyecto_por_numero(numero)))
    else:
        tareas += [con_tope("proyectos", _proyectos(q)), con_tope("agenda", _agenda(q))]
    fuentes = dict(await asyncio.gather(*tareas))
    return {"q": q, "numero": numero, "fuentes": fuentes}
