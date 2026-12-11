"""
Calendario del día: la agenda oficial como grilla de horas × días.

Pedido el 10/12/2026 ("¿puedes hacer que me entregue un calendario del día
cuando le pida? algo así", con una agenda impresa de ejemplo). Se arma sin
modelo de lenguaje: cada tarjeta sale de una sesión publicada en la agenda
oficial, así que no puede aparecer una sesión que no exista.

  datos()   trae la agenda de los días pedidos (caché corta)
  html()    documento autónomo e imprimible (el chat lo muestra en un iframe y
            Electron lo guarda en PDF)
  texto()   la misma agenda en texto, para pegar en WhatsApp
  resumen() una línea para el mensaje del chat

Colores como en el ejemplo: Diputados azul, Senado rojo, Congreso morado y
eventos / grupos de trabajo verde.
"""
import html as _html
import re
import time
from datetime import date, datetime, timedelta

from config import ahora_lima
from services.agenda_formato import partes

DIAS_MAX = 7
_CACHE: dict[tuple[str, int], tuple[float, dict]] = {}
_TTL = 5 * 60

_DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre"]

# Lo que no es una sesión formal de la cámara (comisión, Pleno, Junta) va como
# evento, aunque lo organice una comisión: "Foro …", "Mesa técnica …".
_EVENTO = re.compile(
    r"^(?:Liga|Mesa|Foro|Evento|Ceremonia|Conferencia|Presentaci[oó]n|Reuni[oó]n|Grupo de trabajo"
    r"|Seminario|Taller|Conversatorio|Homenaje|Exposici[oó]n|Iluminaci[oó]n|Visita|Inauguraci[oó]n"
    r"|Encuentro|Congreso\b|Simposio|Jornada|Feria|Concierto|Muestra|Charla|Lanzamiento|Juramentaci[oó]n)",
    re.IGNORECASE)
_LIGA = re.compile(r"^Liga Parlamentaria de Amistad\s+Per[uú]\s*[-–]\s*(.+?)"
                   r"(?:\s+(?:Primera|Segunda|Tercera|Sesi[oó]n|Reuni[oó]n|Instalaci[oó]n|Elecci[oó]n)\b.*)?$",
                   re.IGNORECASE)
_CANCELADA = re.compile(r"\s*\(\s*cancelad[oa]\s*\)\s*", re.IGNORECASE)

CATEGORIAS = {
    "diputados": ("DIPUTADOS", "#1d4ed8", "#eef3ff"),
    "senado": ("SENADO", "#b91c1c", "#fdf0f0"),
    "congreso": ("CONGRESO", "#6d28d9", "#f4effe"),
    "bicameral": ("BICAMERAL", "#6d28d9", "#f4effe"),
    "evento": ("EVENTO / GRUPO DE TRABAJO", "#15803d", "#eefaf2"),
}


# ── Fechas ───────────────────────────────────────────────────────────────────

def nombre_dia(f: date, con_anio: bool = False) -> str:
    t = f"{_DIAS_SEMANA[f.weekday()]} {f.day} de {_MESES[f.month - 1]}"
    return f"{t} de {f.year}" if con_anio else t


def titulo_fechas(fechas: list[date]) -> str:
    """'jueves 10 de diciembre y viernes 11 de diciembre de 2026'."""
    nombres = [nombre_dia(f) for f in fechas]
    t = nombres[0] if len(nombres) == 1 else ", ".join(nombres[:-1]) + " y " + nombres[-1]
    return f"{t} de {fechas[-1].year}"


def _hora_min(hora: str) -> int | None:
    """'4:30 PM' → 990 (minutos desde medianoche)."""
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*([AP]\.?\s*M\.?)?", hora or "", re.IGNORECASE)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if m.group(3):
        h = h % 12 + (12 if m.group(3).upper().startswith("P") else 0)
    return h * 60 + mi


def _hhmm(minutos: int) -> str:
    return f"{minutos // 60:02d}:{minutos % 60:02d}"


# ── Datos ────────────────────────────────────────────────────────────────────

async def datos(desde: date, dias: int) -> dict:
    """La agenda oficial de `dias` días desde `desde`, ya repartida en tarjetas."""
    from scraper import fetch_agenda_camaras

    dias = max(1, min(int(dias), DIAS_MAX))
    clave = (desde.isoformat(), dias)
    hit = _CACHE.get(clave)
    if hit and time.monotonic() < hit[0]:
        return hit[1]

    fechas = [desde + timedelta(days=i) for i in range(dias)]
    out = {"fechas": fechas, "actualizado": ahora_lima(), "tarjetas": [], "avisos": [],
           "aviso_fuentes": None, "error": None}
    try:
        r = await fetch_agenda_camaras(dias=dias, desde=desde)
    except Exception as e:
        r = {"error": f"No se pudo consultar la agenda oficial ({type(e).__name__})."}
    if r.get("error"):
        out["error"] = r["error"]
        return out          # un error no se guarda: el próximo pedido reintenta
    out["avisos"] = r.get("avisos") or []
    out["aviso_fuentes"] = r.get("aviso_fuentes")
    validas = {f.strftime("%d/%m/%Y") for f in fechas}
    sesiones = [s for s in r.get("sesiones") or []
                if s.get("fecha") in validas and _hora_min(s.get("hora")) is not None]
    out["tarjetas"] = armar_tarjetas(sesiones)
    _CACHE[clave] = (time.monotonic() + _TTL, out)
    return out


def _categoria(s: dict, p: dict) -> str:
    camara = (s.get("camara") or "").lower()
    # Solo el encabezado: un grupo de trabajo cuyo tema es "elección de los
    # miembros de la Mesa Directiva" no es una sesión de la Mesa Directiva.
    texto = p["titulo"]
    if re.search(r"Pleno del Congreso", texto, re.IGNORECASE):
        return "congreso"
    formal = re.match(r"(?:Sesi[oó]n del\s+)?(?:Pleno\b|Junta de Portavoces|Mesa Directiva)", texto, re.IGNORECASE)
    if not formal and (_EVENTO.match(p["titulo"]) or _EVENTO.match(p["actividad"] or "")):
        return "evento"
    if not formal and not s.get("es_comision"):
        return "evento"
    if "bicameral" in camara:
        return "bicameral"
    if "senado" in camara:
        return "senado"
    if "diputad" in camara:
        return "diputados"
    return "congreso"


def _quien(responsable: str) -> str:
    """'Presidente: Diputado Juan Pérez (Fuerza Popular)' → 'Dip. Juan Pérez (Fuerza Popular), presidente'."""
    t = " ".join((responsable or "").split())
    rol = ""
    m = re.match(r"^(Presidente|Presidenta|Coordinador|Coordinadora)\s*:\s*(.+)$", t)
    if m:
        rol, t = m.group(1).lower(), m.group(2)
    t = re.sub(r"^(?:Senador|Senadora)\s*:?\s+", "Sen. ", t)
    t = re.sub(r"^(?:Diputado|Diputada)\s*:?\s+", "Dip. ", t)
    return f"{t}, {rol}" if rol else t


def _tarjeta(s: dict) -> dict:
    tema_original = s.get("tema") or ""
    cancelada = bool(_CANCELADA.search(tema_original)) or (s.get("estado") or "").lower().startswith("cancel")
    p = partes(_CANCELADA.sub(" ", tema_original), s.get("organiza") or "")
    lineas = []
    if p["actividad"]:
        lineas.append(p["actividad"])
    if p["invitado"]:
        lineas.append(f"Invitado: {p['invitado']}")
    if p["tema"]:
        lineas.append(f"Tema: {p['tema']}")
    if p["comision"]:
        lineas.append(p["comision"])
    estado = "Cancelada" if cancelada else (s.get("estado") or "")
    return {
        "fecha": s["fecha"],
        "min": _hora_min(s["hora"]),
        "categoria": _categoria(s, p),
        "titulo": p["titulo"],
        "convoca": _quien(p["responsable"]),
        "detalle": lineas,
        "lugar": " ".join((s.get("lugar") or "").split()),
        "estado": estado if estado.lower() in ("cancelada", "celebrada", "suspendida", "postergada") else "",
        "documento": s.get("documento") or "",
    }


def armar_tarjetas(sesiones: list[dict]) -> list[dict]:
    """
    Una tarjeta por sesión, salvo las ligas parlamentarias de amistad: el 10/12
    hubo siete, y en una grilla por hora tapaban las sesiones. Las de un mismo
    día van en una sola tarjeta, a la hora de la primera, con la hora de cada una.
    """
    tarjetas, ligas = [], {}
    for s in sesiones:
        m = _LIGA.match(" ".join((s.get("tema") or "").split()))
        if m:
            ligas.setdefault(s["fecha"], []).append((s, m.group(1).strip(" .")))
        else:
            tarjetas.append(_tarjeta(s))
    for fecha, grupo in ligas.items():
        if len(grupo) == 1:
            tarjetas.append(_tarjeta(grupo[0][0]))
            continue
        grupo.sort(key=lambda x: _hora_min(x[0]["hora"]))
        por_hora: dict[int, list[str]] = {}
        for s, pais in grupo:
            por_hora.setdefault(_hora_min(s["hora"]), []).append(pais)
        quienes = list(dict.fromkeys(
            _quien(partes(s.get("tema") or "", s.get("organiza") or "")["responsable"]) for s, _ in grupo))
        lugares = list(dict.fromkeys(" ".join((s.get("lugar") or "").split()) for s, _ in grupo))
        tarjetas.append({
            "fecha": fecha,
            "min": min(por_hora),
            "categoria": "evento",
            "titulo": f"Ligas parlamentarias de amistad ({len(grupo)})",
            "convoca": "; ".join(q for q in quienes if q),
            "detalle": [" · ".join(f"{', '.join(paises)} ({_hhmm(h)})" for h, paises in por_hora.items())],
            "lugar": " · ".join(lugar for lugar in lugares if lugar),
            "estado": "",
            "documento": "",
        })
    orden = {"congreso": 0, "bicameral": 1, "diputados": 2, "senado": 3, "evento": 4}
    tarjetas.sort(key=lambda t: (t["min"], orden[t["categoria"]]))
    return tarjetas


def conteo(d: dict) -> dict:
    c = {"total": len(d["tarjetas"]), "canceladas": 0}
    for t in d["tarjetas"]:
        c[t["categoria"]] = c.get(t["categoria"], 0) + 1
        c["canceladas"] += t["estado"] == "Cancelada"
    return c


def _actualizado(d: dict) -> str:
    a: datetime = d["actualizado"]
    return f"{nombre_dia(a.date())}, {a:%H:%M} h"


# ── Salidas ──────────────────────────────────────────────────────────────────

def resumen(d: dict) -> str:
    """Texto del mensaje del chat (el calendario va aparte, en el iframe)."""
    if d["error"]:
        return f"No pude armar el calendario: {d['error']} Prueba de nuevo en un rato."
    c = conteo(d)
    fechas = titulo_fechas(d["fechas"])
    if not c["total"]:
        t = f"La agenda oficial no tiene actividades publicadas para el {fechas}."
        if d["avisos"]:
            t += " " + " ".join(a.get("aviso", "") for a in d["avisos"])
        return t
    partes_txt = []
    for k, nombre, singular in (("diputados", "de Diputados", None), ("senado", "del Senado", None),
                                ("congreso", "del Congreso", None), ("bicameral", "bicamerales", "bicameral"),
                                ("evento", "eventos o grupos de trabajo", "evento o grupo de trabajo")):
        if c.get(k):
            partes_txt.append(f"{c[k]} {singular if c[k] == 1 and singular else nombre}")
    t = f"{c['total']} {'actividad' if c['total'] == 1 else 'actividades'}: " + (", ".join(partes_txt[:-1]) + " y " + partes_txt[-1]
                                         if len(partes_txt) > 1 else partes_txt[0]) + "."
    if c["canceladas"]:
        t += f" {c['canceladas']} {'figura cancelada' if c['canceladas'] == 1 else 'figuran canceladas'}."
    if d["aviso_fuentes"]:
        t += f" {d['aviso_fuentes']}"
    return t


def texto(d: dict) -> str:
    """Para pegar en WhatsApp: *negrita* y _cursiva_ son su formato."""
    if d["error"]:
        return f"No se pudo consultar la agenda oficial: {d['error']}"
    lineas = [f"*Agenda del Congreso — {titulo_fechas(d['fechas'])}*",
              f"_Agenda oficial, actualizada al {_actualizado(d)}_"]
    for f in d["fechas"]:
        clave = f.strftime("%d/%m/%Y")
        del_dia = [t for t in d["tarjetas"] if t["fecha"] == clave]
        if len(d["fechas"]) > 1:
            lineas += ["", f"*{nombre_dia(f).upper()}*"]
        if not del_dia:
            lineas += ["", "Sin actividades publicadas."]
            continue
        hora = None
        for t in del_dia:
            if t["min"] != hora:
                hora = t["min"]
                lineas += ["", f"*{_hhmm(hora)} h*"]
            etiqueta = CATEGORIAS[t["categoria"]][0].split(" /")[0].capitalize()
            estado = f" ({t['estado'].upper()})" if t["estado"] else ""
            lineas.append(f"• [{etiqueta}] {t['titulo']}{estado}")
            for x in t["detalle"]:
                lineas.append(f"   {x}")
            if t["convoca"]:
                lineas.append(f"   Convoca: {t['convoca']}")
            if t["lugar"]:
                lineas.append(f"   Lugar: {t['lugar']}")
    lineas += ["", "Fuente: comunicaciones.congreso.gob.pe/agenda"]
    return "\n".join(lineas)


def _e(t) -> str:
    return _html.escape(str(t or ""), quote=True)


def _corto(t: str, tope: int) -> str:
    t = " ".join((t or "").split())
    return t if len(t) <= tope else t[:tope].rsplit(" ", 1)[0] + "…"


def _html_tarjeta(t: dict) -> str:
    etiqueta, color, fondo = CATEGORIAS[t["categoria"]]
    estado = (f'<span class="estado estado-{_e(t["estado"].lower())}">{_e(t["estado"])}</span>'
              if t["estado"] else "")
    filas = []
    if t["convoca"]:
        filas.append(f'<div class="fila"><span class="ico">👤</span>Convoca: {_e(_corto(t["convoca"], 160))}</div>')
    for x in t["detalle"]:
        filas.append(f'<div class="fila"><span class="ico">📋</span>{_e(_corto(x, 230))}</div>')
    if t["lugar"]:
        filas.append(f'<div class="fila"><span class="ico">📍</span>{_e(_corto(t["lugar"], 140))}</div>')
    if t["documento"]:
        filas.append(f'<div class="fila"><span class="ico">📄</span><a href="{_e(t["documento"])}" '
                     f'target="_blank" rel="noopener">Citación o agenda (PDF)</a></div>')
    cls = " is-cancelada" if t["estado"] == "Cancelada" else ""
    return (f'<div class="tarjeta{cls}" style="--c:{color};--f:{fondo}">'
            f'<div class="cat">{_e(etiqueta)}{estado}</div>'
            f'<div class="tit">{_e(t["titulo"])}</div>{"".join(filas)}</div>')


def html(d: dict) -> str:
    """Documento autónomo: se ve igual en el chat, impreso y en el PDF."""
    fechas = d["fechas"]
    claves = [f.strftime("%d/%m/%Y") for f in fechas]
    if d["error"]:
        cuerpo = f'<p class="vacio">No se pudo consultar la agenda oficial: {_e(d["error"])}</p>'
    else:
        horas = sorted({t["min"] for t in d["tarjetas"]})
        cab = "".join(f"<th>{_e(nombre_dia(f).capitalize())}</th>" for f in fechas)
        filas = []
        for h in horas:
            celdas = []
            for k in claves:
                tarjetas = [t for t in d["tarjetas"] if t["fecha"] == k and t["min"] == h]
                celdas.append(f"<td>{''.join(_html_tarjeta(t) for t in tarjetas)}</td>")
            filas.append(f'<tr><th class="hora">{_hhmm(h)} h.</th>{"".join(celdas)}</tr>')
        vacios = [nombre_dia(f) for f, k in zip(fechas, claves)
                  if not any(t["fecha"] == k for t in d["tarjetas"])]
        notas = []
        if vacios:
            notas.append(f"Sin actividades publicadas: {', '.join(vacios)}.")
        notas += [a.get("aviso", "") for a in d["avisos"] if a.get("aviso")]
        if d["aviso_fuentes"]:
            notas.append(d["aviso_fuentes"])
        notas_html = "".join(f'<p class="nota">{_e(n)}</p>' for n in notas)
        tabla = (f'<table><thead><tr><th class="hora">Hora</th>{cab}</tr></thead>'
                 f'<tbody>{"".join(filas)}</tbody></table>') if horas else ""
        cuerpo = notas_html + tabla
    apaisado = len(fechas) >= 3
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="UTF-8">
<title>Agenda del Congreso — {_e(titulo_fechas(fechas))}</title>
<style>
@page {{ size: A4 {"landscape" if apaisado else "portrait"}; margin: 10mm; }}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
html {{ background: #fff; }}
body {{ font-family: -apple-system, "Helvetica Neue", Arial, sans-serif; color: #1f2328; font-size: 8.6pt;
       line-height: 1.32; padding: 14px; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
h1 {{ font-size: 15pt; font-weight: 700; color: #111; }}
.sub {{ color: #555; margin: 2px 0 10px; font-size: 8.6pt; }}
.nota {{ background: #fff8e6; border: 1px solid #f0d58c; border-radius: 4px; padding: 5px 8px; margin-bottom: 8px; }}
.vacio {{ padding: 16px; color: #555; }}
table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
thead th {{ background: #111; color: #fff; text-align: left; padding: 6px 8px; font-size: 9pt; }}
th.hora {{ width: 62px; }}
tbody th.hora {{ background: #f3f4f6; color: #111; font-weight: 700; text-align: center; vertical-align: top; padding-top: 8px;
                 border: 1px solid #d9dce1; font-size: 9pt; }}
td {{ border: 1px solid #d9dce1; padding: 4px; vertical-align: top; }}
.tarjeta {{ background: var(--f); border-left: 3px solid var(--c); border-radius: 3px; padding: 5px 7px;
            margin-bottom: 4px; break-inside: avoid; }}
.tarjeta:last-child {{ margin-bottom: 0; }}
.cat {{ color: var(--c); font-size: 6.8pt; font-weight: 700; letter-spacing: .04em; }}
.tit {{ font-weight: 700; font-size: 8.8pt; margin: 1px 0 2px; color: #111; }}
.fila {{ color: #374151; font-size: 7.6pt; display: flex; gap: 4px; margin-top: 1px; }}
.ico {{ flex: none; width: 12px; font-size: 7pt; }}
.fila a {{ color: var(--c); }}
.estado {{ margin-left: 6px; padding: 0 5px; border-radius: 3px; font-size: 6.6pt; color: #fff; background: #6b7280; }}
.estado-celebrada {{ background: #15803d; }}
.is-cancelada {{ opacity: .55; }}
.is-cancelada .tit {{ text-decoration: line-through; }}
.pie {{ margin-top: 8px; color: #6b7280; font-size: 7pt; }}
</style></head><body>
<h1>Agenda del Congreso de la República</h1>
<p class="sub">{_e(titulo_fechas(fechas).capitalize())} · Actualizado al {_e(_actualizado(d))}</p>
{cuerpo}
<p class="pie">Fuente: agenda oficial (comunicaciones.congreso.gob.pe/agenda) y visores de sesiones de
Diputados y Senado. Horas de Lima. Armado por Diana con lo publicado; no incluye lo que el Congreso no publicó.</p>
</body></html>"""


# ── Qué días pide el mensaje ─────────────────────────────────────────────────

_PIDE = re.compile(r"(?<!d[ií]as\s)\bcalendario\b|\bcronograma\b", re.IGNORECASE)
_CONTEXTO = re.compile(r"\b(?:hoy|mañana|d[ií]a|semana|sesi[oó]n|sesiones|agenda|c[aá]mara|congreso|senado"
                       r"|diputados|pleno|comisi[oó]n|comisiones|horas?|actividades|lunes|martes|mi[eé]rcoles"
                       r"|jueves|viernes|s[aá]bado|domingo|\d{1,2}/\d{1,2})\b", re.IGNORECASE)


def pide_calendario(texto: str) -> bool:
    """
    "Dame el calendario de hoy", "calendario del día con horas y agenda".
    No: "30 días calendario" (un plazo) ni "calendario electoral" sin nada de
    la agenda del Congreso alrededor.
    """
    t = texto or ""
    if not _PIDE.search(t):
        return False
    return bool(_CONTEXTO.search(t)) or len(t.split()) <= 6


def dias_pedidos(texto: str, hoy: date) -> tuple[date, int]:
    """
    Desde qué día y cuántos días. Sin fecha: hoy y mañana, como el ejemplo
    que pidieron. "hoy" solo: hoy. "mañana": mañana. "el viernes": el
    próximo viernes (hoy si es viernes). "12/12": ese día. "semana": hasta el
    domingo.
    """
    t = (texto or "").lower()
    t_sin_franja = re.sub(r"\b(?:esta|en la|por la|de la|a la)\s+mañana\b", " ", t)

    fechas = []
    for d, m, a in re.findall(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t):
        anio = int(a) + (2000 if a and int(a) < 100 else 0) if a else hoy.year
        try:
            f = date(anio, int(m), int(d))
        except ValueError:
            continue
        if not a and f < hoy - timedelta(days=60):
            try:
                f = date(anio + 1, int(m), int(d))
            except ValueError:
                continue
        fechas.append(f)
    for i, nombre in enumerate(_DIAS_SEMANA):
        patron = nombre.replace("é", "[eé]").replace("á", "[aá]")
        if re.search(rf"\b{patron}\b", t):
            fechas.append(hoy + timedelta(days=(i - hoy.weekday()) % 7))
    if re.search(r"\bpasado\s+mañana\b", t_sin_franja):
        fechas.append(hoy + timedelta(days=2))
        t_sin_franja = re.sub(r"\bpasado\s+mañana\b", " ", t_sin_franja)
    if re.search(r"\bmañana\b", t_sin_franja):
        fechas.append(hoy + timedelta(days=1))
    if re.search(r"\bhoy\b", t):
        fechas.append(hoy)

    if re.search(r"\bsemana\b", t) and not fechas:
        return hoy, min(DIAS_MAX, 7 - hoy.weekday())
    if not fechas:
        return hoy, 2
    desde, hasta = min(fechas), max(fechas)
    return desde, min(DIAS_MAX, (hasta - desde).days + 1)


MARCA = re.compile(r"^\[\[calendario:(\d{4}-\d{2}-\d{2}):(\d)\]\]$", re.MULTILINE)


def marca(desde: date, dias: int) -> str:
    """Línea que el chat cambia por el calendario (static/app.js, extraerCalendario)."""
    return f"[[calendario:{desde.isoformat()}:{dias}]]"
