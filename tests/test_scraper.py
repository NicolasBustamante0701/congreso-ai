"""
Tests de funciones puras del scraper — sin red, sin VCR.
"""
from datetime import date
from pathlib import Path

import pytest

from scraper import (
    _contar_items_agenda,
    _detectar_camara,
    _parsear_agenda_dia,
    _parsear_indice_comisiones,
    _parsear_tabla_miembros,
    _periodos_de_numero,
    estado_legislativo,
    estado_legislativo_texto,
)


@pytest.mark.parametrize("hoy,en_legislatura,legislatura", [
    # Primera Legislatura Ordinaria: 27 jul → 15 dic
    (date(2026, 7, 27), True, "Primera Legislatura Ordinaria"),   # primer día
    (date(2026, 8, 2), True, "Primera Legislatura Ordinaria"),    # confirmado en vivo
    (date(2026, 12, 15), True, "Primera Legislatura Ordinaria"),  # último día
    # Receso entre legislaturas: 16 dic → último día de feb
    (date(2026, 12, 16), False, None),
    (date(2027, 1, 15), False, None),
    (date(2027, 2, 28), False, None),
    # Segunda Legislatura Ordinaria: 1 mar → 15 jun
    (date(2027, 3, 1), True, "Segunda Legislatura Ordinaria"),
    (date(2027, 6, 15), True, "Segunda Legislatura Ordinaria"),
    # Receso antes del próximo período anual: 16 jun → 26 jul
    (date(2027, 6, 16), False, None),
    (date(2027, 7, 26), False, None),
])
def test_estado_legislativo(hoy, en_legislatura, legislatura):
    e = estado_legislativo(hoy)
    assert e["en_legislatura"] is en_legislatura
    assert e["legislatura"] == legislatura


def test_estado_legislativo_cruza_año_en_diciembre():
    """31 dic sigue perteneciendo al período anual que empezó en julio del mismo año."""
    e = estado_legislativo(date(2026, 12, 31))
    assert e["en_legislatura"] is False
    # La próxima legislatura (segunda) empieza en marzo del año siguiente.
    assert e["proxima_legislatura"] == "01/03/2027"


def test_estado_legislativo_cruza_año_en_enero():
    """1 ene ya pertenece al período anual que empezó en julio del año anterior."""
    e = estado_legislativo(date(2027, 1, 1))
    assert e["en_legislatura"] is False
    assert e["proxima_legislatura"] == "01/03/2027"


def test_estado_legislativo_texto_en_sesion():
    texto = estado_legislativo_texto(date(2026, 8, 2))
    assert "en sesión" in texto
    assert "Primera Legislatura Ordinaria" in texto
    assert "15/12/2026" in texto


def test_estado_legislativo_texto_en_receso():
    texto = estado_legislativo_texto(date(2027, 1, 15))
    assert "receso" in texto
    assert "01/03/2027" in texto


# ── Búsqueda por materia (filtro local sobre títulos) ────────────────────────
from scraper import _coincide_materia, _keywords_materia  # noqa: E402


def test_materia_exige_palabras_completas_no_subcadenas():
    kw = _keywords_materia("salud mental")
    # Títulos reales que antes se colaban en "salud mental".
    assert not _coincide_materia(
        "PROPOSICIÓN LEGISLATIVA QUE FORTALECE LA LUCHA CONTRA EL CRIMEN ORGANIZADO E "
        "INCORPORA LA VIGILANCIA AÉREA Y LA INSTRUMENTALIZACIÓN DE NAVES NO TRIPULADAS", kw)
    assert not _coincide_materia(
        "LEY DE PROMOCIÓN Y DESARROLLO SOSTENIBLE DE LAS ACTIVIDADES CON ROCAS ORNAMENTALES", kw)
    assert not _coincide_materia(
        "LEY QUE PROMUEVE LA SEGURIDAD DEL PACIENTE EN EL SECTOR SALUD", kw)
    assert _coincide_materia("LEY QUE FORTALECE LA ATENCIÓN EN SALUD MENTAL COMUNITARIA", kw)
    assert _coincide_materia("LEY DE SERVICIOS DE SALUD PARA TRASTORNOS MENTALES", kw)


def test_materia_ignora_acentos_y_palabras_vacias():
    assert _keywords_materia("proyectos de ley sobre educación") == ["EDUCACION"]
    assert _coincide_materia("LEY QUE MEJORA LA EDUCACIÓN RURAL", _keywords_materia("educacion"))
    assert _keywords_materia("ley de la") == []


def test_materia_ignora_relleno_de_pregunta():
    # Antes "VER" quedaba como palabra clave y la coincidencia parcial traía
    # el proyecto del "derecho a la VERdad" y el de "VERificación catastral".
    kw = _keywords_materia("dame los proyectos que tienen que ver con transporte aéreo")
    assert kw == ["TRANSPORTE", "AEREO"]
    assert not _coincide_materia(
        "PROPOSICIÓN LEGISLATIVA DE REFORMA CONSTITUCIONAL QUE RECONOCE COMO DERECHO "
        "FUNDAMENTAL EL DERECHO A LA VERDAD", kw)


async def test_materia_con_dias_filtra_por_tema():
    from datetime import datetime
    from unittest.mock import AsyncMock, patch

    import scraper

    hoy = datetime.utcnow().strftime("%Y-%m-%dT00:00:00")
    items = [
        {"pleyNum": 438, "proyectoLey": "00438-2026-2031-CD", "fecPresentacion": hoy, "_perPar": 2026, "_camara": "D",
         "titulo": "LEY QUE RECONOCE EL CESE IRREGULAR EN LA COMPENSACIÓN POR TIEMPO DE SERVICIOS"},
        {"pleyNum": 412, "proyectoLey": "00412-2026-2031-CD", "fecPresentacion": hoy, "_perPar": 2026, "_camara": "D",
         "titulo": "LEY QUE GARANTIZA LA OBSTETRICIA EN LOS ESTABLECIMIENTOS PÚBLICOS DE SALUD"},
    ]
    with patch.object(scraper, "_spley_proyectos", new=AsyncMock(return_value=items)):
        r = await scraper.fetch_proyectos(materia="salud", dias=15)
    assert [i["numero"] for i in r["items"]] == ["00412-2026-2031-CD"]


async def test_lista_de_sinonimos_cae_a_coincidencia_parcial_avisada():
    from unittest.mock import AsyncMock, patch

    import scraper

    items = [{"pleyNum": 1, "proyectoLey": "00001-2026-2031-CD", "_perPar": 2026, "_camara": "D",
              "titulo": "LEY QUE GARANTIZA MEDICAMENTOS GENÉRICOS"}]
    with patch.object(scraper, "_spley_proyectos", new=AsyncMock(return_value=items)):
        r = await scraper._fetch_spley_por_materia("hospitales medicamentos cirugia")
        assert r["criterio"].startswith("COINCIDENCIA PARCIAL")
        assert len(r["items"]) == 1
        # Con dos palabras no hay coincidencia parcial.
        r2 = await scraper._fetch_spley_por_materia("salud medicamentos")
        assert r2.get("sin_datos")


@pytest.mark.parametrize("numero,periodos", [
    # Formato viejo: solo existe en 2021-2026. Sin esto, la búsqueda se
    # conformaba con los 300+ proyectos de 2026-2031 y daba "no encontrado".
    ("14864/2025-CR", [2021]),
    ("00571-2026-2031-CD", [2026]),
    # Sin sufijo de cámara también trae el periodo: antes salía None y se
    # buscaba también en 2021-2026, donde existe otro 00172.
    ("00172-2026-2031", [2026]),
    ("571", None),
])
def test_periodos_de_numero(numero, periodos):
    assert _periodos_de_numero(numero) == periodos


def test_detectar_camara_reconoce_diputada_y_senadora():
    assert _detectar_camara("Presidenta: Diputada Flor Meza Rivera") == "Cámara de Diputados"
    assert _detectar_camara("Senadora Patricia Juárez") == "Senado"


def test_contar_items_agenda_reinicia_por_subseccion():
    estructura = [{"seccion": "Mociones de orden del día", "subsecciones": [
        {"seccion": "Comisiones de investigación"},
        {"seccion": "Comisiones especiales"},
    ]}]
    texto = "\n".join([
        "MOCIONES DE ORDEN DEL DÍA", "COMISIONES DE INVESTIGACIÓN", "1.", "x", "2.",
        "COMISIONES ESPECIALES", "1.", "2.", "3.", "Página 7.", "5.",
    ])
    _contar_items_agenda(texto, estructura)
    subs = estructura[0]["subsecciones"]
    assert subs[0]["asuntos"] == 2
    assert subs[1]["asuntos"] == 3  # "5." no es correlativo
    assert estructura[0]["asuntos"] == 5


def test_contar_items_agenda_asunto_unico_sin_numerar():
    # Agenda de Diputados del 06/10/2026: un solo dictamen y una sola moción
    # de interpelación, sin "1.". Sin texto en el cuerpo no se cuenta nada.
    estructura = [
        {"seccion": "Dictamen"},
        {"seccion": "Mociones de orden del día", "subsecciones": [
            {"seccion": "Moción de interpelación"},
            {"seccion": "Comisiones especiales"},
        ]},
        {"seccion": "Informes finales"},
    ]
    texto = "\n".join([
        "DICTAMEN", "Proyecto de Ley 98. Se propone delegar en el Poder Ejecutivo...",
        "MOCIONES DE ORDEN DEL DÍA", "MOCIÓN DE INTERPELACIÓN",
        "Moción 424, de los diputados Huilca Flores, Colchado Huamani...",
        "COMISIONES ESPECIALES", "1.", "Moción 10 de los diputados ...", "2.",
        "INFORMES FINALES",
    ])
    _contar_items_agenda(texto, estructura)
    assert estructura[0]["asuntos"] == 1
    subs = estructura[1]["subsecciones"]
    assert subs[0]["asuntos"] == 1
    assert subs[1]["asuntos"] == 2
    assert estructura[1]["asuntos"] == 3
    assert "asuntos" not in estructura[2]


def test_parsear_agenda_tema_de_tres_lineas():
    # 15/10/2026: la sesión de Constitución del Senado tiene un tema de tres
    # líneas. Con el tope de 2 líneas salía sin cámara ni lugar, y Diana
    # decía que el Senado no tenía sesiones de comisión ese día.
    html = (Path(__file__).parent / "fixtures" / "agenda-comunicaciones-2026-10-15.html").read_text()
    sesiones, avisos = _parsear_agenda_dia(html, date(2026, 10, 15), "https://x/")
    assert len(sesiones) == 10
    constitucion = next(s for s in sesiones if "Constitución" in s["tema"])
    assert constitucion["camara"] == "Senado"
    assert constitucion["es_comision"]
    assert constitucion["hora"] == "11:00 AM"
    assert constitucion["lugar"] == "Palacio Legislativo. Sala Miguel Grau Seminario"
    assert "00132026-2031-S" in constitucion["tema"]
    assert constitucion["documento"].endswith("COMISION-CONSTITUCION-Y-RREE-151026.pdf")
    # Ninguna sesión arrastra "Descargar" ni texto del pie de página.
    for s in sesiones:
        assert "Descargar" not in s["tema"] + s["lugar"]
        assert s["organiza"] and s["lugar"]
    assert [a["aviso"] for a in avisos] == [
        "Semana de Representación Del lunes 12 al viernes 16 de octubre de 2026."]


@pytest.mark.parametrize("texto,codigo", [
    ("diputados", "D"), ("Cámara de Diputados", "D"), ("SENADO", "S"),
    ("congreso", "C"), ("", None), ("pleno", None),
])
def test_codigo_camara(texto, codigo):
    from scraper import _codigo_camara
    assert _codigo_camara(texto) == codigo


def test_herramienta_ignora_argumentos_inventados():
    from services.tools import _solo

    def f(dias=None, camara=None):
        return None

    assert _solo({"dias": 7, "camara": "senado", "inventado": 1}, f) == {"dias": 7, "camara": "senado"}


def test_mesa_directiva_desde_html_y_agenda():
    from scraper import _mesa_desde_html, _preside_desde_agenda

    html = ("<div><p>Mesa Directiva</p><p>Torres Morales, Miguel Ángel</p><p>Presidente</p>"
            "<p>mtorres@congreso.gob.pe</p><p>Chacón Trujillo, Nilza Merly</p>"
            "<p>Segunda Vicepresidenta</p></div>")
    assert _mesa_desde_html(html) == [
        {"cargo": "Presidente", "nombre": "Torres Morales, Miguel Ángel"},
        {"cargo": "Segunda Vicepresidenta", "nombre": "Chacón Trujillo, Nilza Merly"},
    ]
    portada = "Sesión del martes 6 de octubre de 2026\nPRESIDENCIA DEL SEÑOR  \nOSCAR DE JESÚS RETO OTERO \n"
    assert _preside_desde_agenda(portada) == "Oscar De Jesús Reto Otero"


FIXTURES = Path(__file__).parent / "fixtures"


def test_nomina_comision_permanente():
    miembros = _parsear_tabla_miembros((FIXTURES / "comision-permanente-2026-10-15.html").read_text())
    assert len(miembros) == 28
    assert sum(m["camara"] == "Senado" for m in miembros) == 14
    assert sum(m["camara"] == "Cámara de Diputados" for m in miembros) == 14
    assert miembros[0] == {"nombre": "Aguinaga Recuenco, Alejandro Aurelio", "camara": "Senado",
                           "grupo_parlamentario": "FUERZA POPULAR",
                           "email": "aaguinaga@congreso.gob.pe",
                           "foto": "https://senado.congreso.gob.pe/wp-content/uploads/2026/07/Aguinaga-Recuenco-Alejandro.png",
                           "perfil": "https://senado.congreso.gob.pe/senador/aguinaga-recuenco-alejandro-aurelio/"}


def test_integrantes_comision_del_senado():
    miembros = _parsear_tabla_miembros(
        (FIXTURES / "senado-comision-constitucion-2026-10-15.html").read_text())
    assert len(miembros) == 27   # sin la copia de la tabla para celular
    assert miembros[0]["nombre"] == "Mesía Ramírez, Carlos Fernando"
    assert miembros[0]["cargo"] == "Presidente"
    cargos = [m["cargo"] for m in miembros]
    assert cargos.count("Titular") == 9 and cargos.count("Suplente") == 15


def test_indice_de_comisiones_de_diputados():
    indice = _parsear_indice_comisiones(
        (FIXTURES / "diputados-comisiones-2026-10-15.html").read_text(),
        "https://diputados.congreso.gob.pe/comisiones/")
    assert indice["Comisión de Salud"] == "https://diputados.congreso.gob.pe/salud/"
    assert "Comisión de Acusaciones Constitucionales" in indice
    assert not any(n.lower().startswith("comisión especial") for n in indice)
    # Solo páginas del portal de la cámara: los visores de wb2server quedan afuera.
    assert all(u.startswith("https://diputados.congreso.gob.pe/") for u in indice.values())


def test_parsear_agenda_tema_largo_y_comision_bicameral():
    html = (FIXTURES / "agenda-comunicaciones-2026-10-16.html").read_text()
    sesiones, _ = _parsear_agenda_dia(html, date(2026, 10, 16), "https://x/")
    bicameral = next(s for s in sesiones if "Bicameral" in s["tema"])
    assert bicameral["camara"] == "Bicameral (Senado y Diputados)"
    assert bicameral["lugar"] == "Palacio Legislativo. Hemiciclo de Sesiones"
    assert "Senador José Arista" in bicameral["organiza"]
    assert "Año Fiscal 2027" in bicameral["tema"]
    assert all(s["lugar"] for s in sesiones)


def test_normas_articulo_modificado_queda_con_el_texto_vigente():
    # Constitución compilada: texto original, nota "(*) … modificados" y el
    # texto nuevo entre comillas. Debe quedar el nuevo más lo que sigue vigente.
    from services.normas import separar_articulos
    paginas = [
        "Artículo 131. Es obligatoria la concurrencia del Consejo de Ministros.\n",
        "Artículo 132. El Congreso hace efectiva la responsabilidad política. "
        "Su aprobación requiere del voto de más de la mitad del número legal de miembros del Congreso.(*)\n"
        "(*) Párrafos 1 y 2 modificados por el artículo 1 de la Ley Nº 31988, cuyos textos son los siguientes:\n"
        "“Artículo 132. La Cámara de Diputados hace efectiva la responsabilidad política del Consejo de Ministros.”\n"
        "El ministro censurado debe renunciar. El Presidente acepta la dimisión dentro de las setenta y dos horas.\n",
        "Artículo 133. El Presidente del Consejo de Ministros puede plantear una cuestión de confianza.\n",
    ]
    arts = {a["numero"]: a for a in separar_articulos(paginas)}
    assert list(arts) == ["131", "132", "133"]
    t = arts["132"]["texto"]
    assert "La Cámara de Diputados hace efectiva" in t
    assert "El Congreso hace efectiva" not in t
    assert "setenta y dos horas" in t and "Ley Nº 31988" in t
    assert arts["132"]["pagina"] == 2


def test_normas_decodifica_titulos_con_fuente_corrida():
    # Reglamento de la Cámara de Diputados 2026: "Artículo 43. Definición…"
    from services.normas import separar_articulos
    paginas = ["Artículo 42. Comisiones. Texto del artículo cuarenta y dos.\n"
               "Artículo 43\x11\x03 'H¾QLFLyQ\x03 GH\x03 FRPLVLRQHV\x03\nlegislativas\n"
               "Las comisiones ordinarias legislativas son grupos de trabajo.\n"]
    arts = {a["numero"]: a for a in separar_articulos(paginas)}
    assert arts["43"]["texto"].startswith("Artículo 43. Definición de comisiones")


@pytest.mark.asyncio
async def test_normas_busca_por_tema_y_por_numero(monkeypatch):
    from services import normas
    datos = {
        "constitucion": [
            {"numero": "131", "pagina": 103, "texto": "Artículo 131. Es obligatoria la concurrencia de los ministros cuando el Congreso los llama para interpelarlos."},
            {"numero": "132", "pagina": 104, "texto": "Artículo 132. La Cámara de Diputados hace efectiva la responsabilidad política mediante el voto de censura. El ministro censurado debe renunciar."},
        ],
        "diputados": [
            {"numero": "157", "pagina": 108, "texto": "Artículo 157. Moción de censura. Debe ser presentada por no menos del 25 % del número legal."},
            {"numero": "10", "pagina": 5, "texto": "Artículo 10. Mesa Directiva. La Mesa Directiva conduce los debates."},
        ],
    }
    monkeypatch.setattr(normas, "_cache", normas._indexar(datos))
    r = await normas.buscar("¿qué pasa si censuran a un ministro?")
    arts = [a["articulo"] for a in r["articulos"]]
    assert arts[0] == "132" and "157" in arts and "10" not in arts
    r = await normas.buscar("¿qué dice el artículo 131 de la Constitución?")
    assert [a["articulo"] for a in r["articulos"]] == ["131"]
    assert r["articulos"][0]["norma"] == "Constitución Política del Perú"


class _RespuestaFalsa:
    def __init__(self, text):
        self.status_code = 200
        self.text = text


class _ClienteFalso:
    def __init__(self, html):
        self.html = html

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        return _RespuestaFalsa(self.html)


_WIDGETS_VACIOS = (
    '<div class="widget widget_wc_widget_feature_article"><ul></ul></div>'
    '<div class="widget widget_wc_widget_citation_article"><ul></ul></div>'
)


@pytest.mark.parametrize("html,falla", [
    # Así llega hoy la portada de Diputados: widgets presentes, <ul> vacío,
    # sin el literal "No hay publicaciones". Es vacío, no un fallo.
    (_WIDGETS_VACIOS, False),
    ("<p>No hay publicaciones para mostrar</p>", False),
    # Sin widgets: el HTML cambió de verdad.
    ("<html><body>otra cosa</body></html>", True),
])
async def test_destacados_vacio_vs_html_cambiado(monkeypatch, html, falla):
    import scraper
    monkeypatch.setattr(scraper, "_client", lambda *a, **k: _ClienteFalso(html))
    if falla:
        with pytest.raises(Exception, match="HTML cambió"):
            await scraper._scrape_destacados_camara("https://diputados.congreso.gob.pe/")
    else:
        r = await scraper._scrape_destacados_camara("https://diputados.congreso.gob.pe/")
        assert r["destacados"] == [] and r["citaciones"] == []


# ── Visor de Sesiones: convocatorias que no están en la agenda ──

def _agenda(fecha, camara, organiza, tema="Sesión ordinaria"):
    return {"fecha": fecha, "hora": "3:00 PM", "tema": tema, "organiza": organiza,
            "lugar": "Sala 1", "camara": camara, "es_comision": True, "enlace": "https://x/"}


def test_sesion_visor_formato():
    from scraper import _sesion_visor
    s = _sesion_visor({"estado": "Convocada", "fecha": "30/10/2026", "horaInicio": "10:00AM",
                       "nombreSesion": "TERCERA SESIÓN", "nombreComision": "Ética Parlamentaria",
                       "caracteristicas": "Descentralizada"}, "S")
    assert s["hora"] == "10:00 AM" and s["camara"] == "Senado"
    assert s["tema"] == "TERCERA SESIÓN (Descentralizada)"
    assert s["enlace"].endswith("#/s") and s["estado"] == "Convocada"


def test_unir_visor_agrega_las_que_faltan_y_no_duplica():
    from scraper import _sesion_visor, _unir_visor
    agenda = [_agenda("27/10/2026", "Cámara de Diputados",
                      "Comisión de Desarrollo Agrario Presidente: Diputado X")]
    visor = [
        _sesion_visor({"fecha": "27/10/2026", "horaInicio": "3:00PM", "estado": "Convocada",
                       "nombreComision": "Desarrollo Agrario"}, "D"),
        _sesion_visor({"fecha": "27/10/2026", "horaInicio": "9:00AM", "estado": "Convocada",
                       "nombreComision": "Energía y Minas"}, "D"),
        # Misma comisión pero del Senado: es otra sesión.
        _sesion_visor({"fecha": "27/10/2026", "horaInicio": "4:00PM", "estado": "Convocada",
                       "nombreComision": "Desarrollo Agrario"}, "S"),
    ]
    todas = _unir_visor(agenda, visor)
    assert len(todas) == 3
    assert todas[0]["organiza"] == "Comisión Energía y Minas"      # ordenadas por hora
    assert todas[1]["lugar"] == "Sala 1" and todas[1]["estado"] == "Convocada"
    assert todas[2]["camara"] == "Senado"


# ── Comisiones en la app: ficha de cada integrante ──────────

_FICHA_HTML = """<html><body><header>menú</header><main>
<h1>Huamán Cornejo, Miguel Felix</h1><p>Ficha de Diputado</p>
<p>Partido político</p><p>Partido del Buen Gobierno</p>
<p>Periodo de funciones</p><p>2026 - 2031</p>
<p>Grupo parlamentario</p><p>Partido del Buen Gobierno</p>
<p>Representa a</p><p>Piura</p>
<p>Condición</p><p>No registrada</p>
<p>Votación obtenida</p><p>5,191</p>
<p>Correo institucional</p><p>mhuamanc@congreso.gob.pe</p></main></body></html>"""


def test_parsear_ficha_de_legislador():
    from scraper import _parsear_ficha
    f = _parsear_ficha(_FICHA_HTML)
    assert f["representa_a"] == "Piura" and f["votacion"] == "5,191"
    assert f["partido_politico"] == "Partido del Buen Gobierno"
    assert f["email"] == "mhuamanc@congreso.gob.pe"
    assert "condicion" not in f          # "No registrada" no se muestra


def test_tabla_de_miembros_trae_foto_y_perfil():
    from scraper import _parsear_tabla_miembros
    html = """<table><tr><th>Foto</th><th>Apellidos y Nombres</th><th>Grupo Parlamentario</th>
    <th>Cargo</th><th>e-Mail</th></tr><tr>
    <td><img src="https://diputados.congreso.gob.pe/wp-content/uploads/a.png"></td>
    <td><a href="https://diputados.congreso.gob.pe/diputado/x/">Pérez, Ana</a></td>
    <td>FUERZA POPULAR</td><td>Presidenta</td><td>aperez@congreso.gob.pe</td></tr>
    <tr><td><img src="https://evil.com/a.png"></td><td><a href="https://evil.com/p">Otro, Uno</a></td>
    <td>X</td><td>Titular</td><td>o@congreso.gob.pe</td></tr></table>"""
    m = _parsear_tabla_miembros(html)
    assert m[0]["foto"].endswith("/a.png") and m[0]["perfil"].endswith("/diputado/x/")
    assert m[0]["camara"] == "Cámara de Diputados" and m[0]["cargo"] == "Presidenta"
    assert "foto" not in m[1] and "perfil" not in m[1]     # fuera del dominio del Congreso


async def test_detalle_rechaza_paginas_fuera_del_indice(monkeypatch):
    import scraper

    async def indices(c, camaras):
        return {"Senado": {"Comisión de Salud": "https://senado.congreso.gob.pe/salud/"}}
    monkeypatch.setattr(scraper, "_indices_comisiones", indices)
    r = await scraper.fetch_comision_detalle("https://evil.com/comision/")
    assert "error" in r


def test_materia_acepta_otro_genero_pero_no_otra_palabra():
    from scraper import _palabra_coincide
    assert _coincide_materia("PROMUEVE LA CONECTIVIDAD AÉREA INTERREGIONAL", ["AEREO"])
    assert _coincide_materia("RETRASOS AÉREOS INJUSTIFICADOS", ["AEREO"])
    assert _palabra_coincide("SEGURA", "SEGURO")
    assert not _palabra_coincide("SEGURIDAD", "SEGURO")
    assert not _coincide_materia("DERECHO A LA VERDAD", ["VERDE"])


async def test_busqueda_agrega_relacionados_marcados_y_ordenados():
    from unittest.mock import AsyncMock, patch

    import scraper

    def p(n, titulo):
        return {"pleyNum": n, "proyectoLey": f"{n:05d}-2026-2031-CD", "_perPar": 2026, "_camara": "D",
                "titulo": titulo}
    items = [p(1, "LEY DEL TRANSPORTE PÚBLICO EN BICICLETA"),
             p(2, "LEY QUE PROTEGE A PASAJEROS FRENTE A RETRASOS AÉREOS"),
             p(3, "LEY DE PROMOCIÓN DEL TRANSPORTE AÉREO"),
             p(4, "LEY DE TRANSPORTE URBANO"),
             p(5, "DERECHO FUNDAMENTAL A LA VERDAD")]
    with patch.object(scraper, "_spley_proyectos", new=AsyncMock(return_value=items)):
        r = await scraper._fetch_spley_por_materia(
            "dame los proyectos que tienen que ver con transporte aéreo", relacionados=True)
        # Sin relacionados (lo que usa Diana) sigue siendo estricto.
        r2 = await scraper._fetch_spley_por_materia("transporte aéreo")
    nums = [i["numero"][:5] for i in r["items"]]
    assert nums == ["00003", "00002", "00001", "00004"]   # "aéreo" (más raro) antes que "transporte"
    assert "coincide_solo" not in r["items"][0]
    assert r["items"][1]["coincide_solo"] == ["aéreo"]
    assert [i["numero"][:5] for i in r2["items"]] == ["00003"]


# ── Periodo anterior, número exacto y PDF correcto (19/11/2026) ──────────────

@pytest.mark.parametrize("texto,esperado", [
    ("2021-2026", [2021]), ("2021", [2021]), ("periodo anterior", [2021]),
    ("Congreso unicameral", [2021]), ("2026-2031", [2026]), ("actual", [2026]),
    ("", None), (None, None),
])
def test_periodos_pedidos(texto, esperado):
    import scraper
    assert scraper._periodos_pedidos(texto) == esperado


async def test_busqueda_por_tema_llega_al_periodo_2021_2026(monkeypatch):
    """
    Con min_items=300 se cortaba en 2026-2031 (ya pasa de 300) y "¿hubo
    proyectos sobre la Ley 27037 en 2021-2026?" respondía que no se podía
    consultar el periodo anterior.
    """
    import scraper

    monkeypatch.setattr(scraper, "_periodos_cache", [2026, 2021])

    async def catalogo(c, per, cod):
        if per == 2026:
            return [{"pleyNum": n, "proyectoLey": f"{n:05d}-2026-2031-C{cod}", "_perPar": 2026,
                     "_camara": cod, "fecPresentacion": "2026-11-01", "titulo": "LEY DE SALUD"}
                    for n in range(1, 400)]
        return [{"pleyNum": 5123, "proyectoLey": "05123/2022-CR", "_perPar": 2021, "_camara": "C",
                 "fecPresentacion": "2023-05-02",
                 "titulo": "LEY QUE MODIFICA LA LEY 27037, LEY DE PROMOCIÓN DE LA INVERSIÓN EN LA AMAZONÍA"}]

    monkeypatch.setattr(scraper, "_catalogo", catalogo)
    r = await scraper.fetch_proyectos(materia="Ley 27037")
    assert [i["numero"] for i in r["items"]] == ["05123/2022-CR"]
    assert "2021-2026" in r["criterio"]
    # Y con periodo pedido no se baja el otro.
    r2 = await scraper.fetch_proyectos(materia="salud", periodo="2021-2026")
    assert r2.get("sin_datos")


async def test_numero_se_busca_con_el_filtro_pleynum(monkeypatch):
    import scraper

    monkeypatch.setattr(scraper, "_periodos_cache", [2026, 2021])
    pedidos = []

    class Resp:
        status_code = 200

        def __init__(self, data):
            self._data = data

        def json(self):
            return {"data": {"proyectos": self._data, "rowsTotal": len(self._data)}}

    class Cliente:
        async def post(self, url, json, timeout=None):
            pedidos.append((json["perParId"], json["codTipoParl"], json.get("pleyNum")))
            if (json["perParId"], json["codTipoParl"]) == (2026, "D"):
                return Resp([{"pleyNum": 791, "proyectoLey": "00791-2026-2031-CD",
                              "fecPresentacion": "2026-11-09"}])
            if json["perParId"] == 2021:
                return Resp([{"pleyNum": 791, "proyectoLey": "00791/2021-CR",
                              "fecPresentacion": "2021-11-09"}])
            return Resp([])

    con_periodo = await scraper._proyectos_por_numero(Cliente(), "P.L. 791-2026-2031-CD")
    assert [p["proyectoLey"] for p in con_periodo] == ["00791-2026-2031-CD"]
    assert pedidos == [(2026, "D", 791)]

    # Sin periodo: todos los periodos y cámaras, el más reciente primero.
    sin_periodo = await scraper._proyectos_por_numero(Cliente(), "791")
    assert [p["proyectoLey"] for p in sin_periodo] == ["00791-2026-2031-CD", "00791/2021-CR"]
    assert sin_periodo[1]["_perPar"] == 2021


async def test_lista_spley_pagina_con_rowstart():
    """
    El 10/12/2026 SPLEY pasó a paginar con rowStart/pageSize (máximo 200) y a
    responder 400 al formato page/size: se cayó toda búsqueda de proyectos.
    """
    import scraper

    catalogo = [{"proyectoLey": f"{n:05d}-2026-2031-CD"} for n in range(450, 0, -1)]
    pedidos = []

    class Resp:
        status_code = 200

        def __init__(self, data):
            self._data = data

        def json(self):
            return {"data": self._data}

    class Cliente:
        async def post(self, url, json, timeout=None):
            pedidos.append(json)
            assert "page" not in json and "size" not in json
            assert json["pageSize"] <= 200
            desde = json["rowStart"]
            # Entra un proyecto nuevo mientras se pagina: todo se corre una fila.
            base = catalogo if desde == 0 else [{"proyectoLey": "00451-2026-2031-CD"}] + catalogo
            return Resp({"proyectos": base[desde:desde + json["pageSize"]],
                         "rowsTotal": len(base)})

    items = await scraper._lista_spley(Cliente(), {"perParId": 2026, "codTipoParl": "D"})
    numeros = [p["proyectoLey"] for p in items]
    assert sorted(x["rowStart"] for x in pedidos) == [0, 200, 400]
    assert len(numeros) == len(set(numeros))
    assert set(numeros) >= {p["proyectoLey"] for p in catalogo}

    pedidos.clear()
    primeros = await scraper._lista_spley(Cliente(), {"pleyNum": 7}, tope=20)
    assert len(primeros) == 20 and [x["rowStart"] for x in pedidos] == [0]


def test_formula_legal_lee_el_pdf_del_proyecto_no_el_oficio():
    """El 801-2026-2031-CD trae primero el oficio de la Presidencia (1 página)."""
    import scraper

    def pdf(nombre):
        return {"nombre": nombre, "url": f"https://api.congreso.gob.pe/{nombre}", "tipo": "pdf"}

    adjuntos = [pdf("PL-00801-2026-2031-CD-OFICIO-309.pdf"), pdf("PL-00801-2026-2031-CD-PROYECTO.pdf"),
                pdf("PL-00801-2026-2031-CD-EXP MOT.pdf"), pdf("PL-00801-2026-2031-CD-ACTA.pdf")]
    assert scraper._pdf_del_proyecto(adjuntos)["nombre"].endswith("PROYECTO.pdf")

    adjuntos = [pdf("PL-00791-2026-2031-CD-ACTA.pdf"), pdf("PL-00791-2026-2031-CD.pdf"),
                pdf("PL-00791-2026-2031-CD CARÁCTER URGENTE[R].pdf")]
    assert scraper._pdf_del_proyecto(adjuntos)["nombre"] == "PL-00791-2026-2031-CD.pdf"

    # "PROYECTO DE DICTAMEN" no es el proyecto.
    adjuntos = [pdf("PROYECTO DE DICTAMEN PL 90.pdf"), pdf("PL 00090-2026-2031-CD.pdf")]
    assert scraper._pdf_del_proyecto(adjuntos)["nombre"] == "PL 00090-2026-2031-CD.pdf"
    assert scraper._pdf_del_proyecto([]) is None
