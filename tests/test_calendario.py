"""Calendario del día (services/calendario.py): pedido, días, tarjetas y salidas."""
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from services import calendario

JUEVES = date(2026, 12, 10)


def _s(hora, tema, organiza="", camara="Cámara de Diputados", es_comision=False, fecha="10/12/2026", **kw):
    return {"fecha": fecha, "hora": hora, "tema": tema, "organiza": organiza, "camara": camara,
            "es_comision": es_comision, "lugar": "Palacio Legislativo Sala Grau", **kw}


@pytest.mark.parametrize("texto", [
    "Dame el calendario de hoy",
    "que sesiones hay hoy dia en cada camara? dame un calendario con horas y agenda",
    "calendario del viernes",
    "calendario",
    "cronograma de sesiones de mañana",
])
def test_pide_calendario(texto):
    assert calendario.pide_calendario(texto)


@pytest.mark.parametrize("texto", [
    "¿el plazo es de 30 días calendario?",
    "proyectos sobre salud mental",
    "dame la agenda de hoy",          # agenda sin calendario: sigue yendo al modelo
])
def test_no_pide_calendario(texto):
    assert not calendario.pide_calendario(texto)


@pytest.mark.parametrize("texto,esperado", [
    ("dame el calendario", (JUEVES, 2)),                      # como el ejemplo: hoy y mañana
    ("calendario de hoy", (JUEVES, 1)),
    ("calendario de mañana", (date(2026, 12, 11), 1)),
    ("calendario de hoy y mañana", (JUEVES, 2)),
    ("calendario del lunes", (date(2026, 12, 14), 1)),
    ("calendario del jueves", (JUEVES, 1)),                   # hoy es jueves
    ("calendario del 12/12", (date(2026, 12, 12), 1)),
    ("calendario de esta semana", (JUEVES, 4)),               # hasta el domingo
    ("calendario de hoy en la mañana", (JUEVES, 1)),          # franja, no el día
])
def test_dias_pedidos(texto, esperado):
    assert calendario.dias_pedidos(texto, JUEVES) == esperado


def test_tarjetas_categoria_ligas_y_canceladas():
    sesiones = [
        _s("8:00 AM", "Sesión de la Comisión de Educación Primera sesión",
           "Comisión de Educación Presidente: Diputado Juan Pérez (Grupo Parlamentario Ahora Nación)",
           es_comision=True),
        _s("8:00 AM", "Liga Parlamentaria de Amistad Perú-Irlanda Primera sesión", "Presidenta: Diputada Ana Ruiz"),
        _s("9:30 AM", "Liga Parlamentaria de Amistad Perú-Bélgica Sesión de instalación", "Coordinador: Diputado Luis Paz"),
        _s("10:00 AM", "Sesión del Pleno Primera Legislatura Ordinaria", "Diputado Oscar Reto"),
        _s("10:00 AM", "Junta de Portavoces del Senado", "Senador Miguel Torres", camara="Senado"),
        _s("9:00 AM", "Sesión del Grupo de Trabajo X Elección de los miembros de la Mesa Directiva",
           "Grupo de trabajo X - Comisión Agraria Coordinador: Diputado Royser Castro", es_comision=True),
        _s("3:00 PM", "Mesa de trabajo (Cancelada) Residentado Médico", "Senador Segundo Tapia", camara="Senado"),
        _s("6:00 PM", "Sesión del Pleno del Congreso", "Senador Miguel Torres", camara="Senado", fecha="11/12/2026"),
    ]
    t = calendario.armar_tarjetas(sesiones)
    por_titulo = {x["titulo"]: x for x in t}

    assert por_titulo["Comisión de Educación"]["categoria"] == "diputados"
    assert por_titulo["Comisión de Educación"]["convoca"] == "Dip. Juan Pérez (Ahora Nación), presidente"
    ligas = por_titulo["Ligas parlamentarias de amistad (2)"]
    assert ligas["categoria"] == "evento" and ligas["min"] == 8 * 60
    assert ligas["detalle"] == ["Irlanda (08:00) · Bélgica (09:30)"]
    assert por_titulo["Sesión del Pleno Primera Legislatura Ordinaria"]["categoria"] == "diputados"
    assert por_titulo["Junta de Portavoces del Senado"]["categoria"] == "senado"
    # El tema nombra la Mesa Directiva, pero es un grupo de trabajo.
    assert por_titulo["Grupo de trabajo X"]["categoria"] == "evento"
    cancelada = next(x for x in t if x["estado"] == "Cancelada")
    assert "Cancelada" not in cancelada["titulo"]
    assert por_titulo["Sesión del Pleno del Congreso"]["categoria"] == "congreso"
    assert [x["min"] for x in t] == sorted(x["min"] for x in t)


def _datos(sesiones, error=None):
    from datetime import datetime
    return {"fechas": [JUEVES, date(2026, 12, 11)], "actualizado": datetime(2026, 12, 10, 8, 25),
            "tarjetas": calendario.armar_tarjetas(sesiones), "avisos": [], "aviso_fuentes": None,
            "error": error}


def test_html_escapa_y_marca_dias_vacios():
    d = _datos([_s("8:00 AM", 'Evento <script>alert(1)</script>', "Diputado X",
                   documento="https://comunicaciones.congreso.gob.pe/a.pdf")])
    h = calendario.html(d)
    assert "<script>alert" not in h and "&lt;script&gt;" in h
    assert "Jueves 10 de diciembre" in h and "Viernes 11 de diciembre" in h
    assert "Sin actividades publicadas: viernes 11 de diciembre." in h
    assert 'target="_blank"' in h
    assert "portrait" in h


def test_texto_para_whatsapp_y_resumen():
    d = _datos([_s("8:00 AM", "Sesión de la Comisión de Educación", "Comisión de Educación Presidente: Diputado Juan Pérez",
                   es_comision=True),
                _s("3:00 PM", "Mesa de trabajo (Cancelada) Residentado", "Senador Tapia", camara="Senado")])
    t = calendario.texto(d)
    assert t.startswith("*Agenda del Congreso — jueves 10 de diciembre y viernes 11 de diciembre de 2026*")
    assert "*08:00 h*" in t and "• [Diputados] Comisión de Educación" in t
    assert "(CANCELADA)" in t and "Sin actividades publicadas." in t
    r = calendario.resumen(d)
    assert r.startswith("2 actividades: 1 de Diputados y 1 evento o grupo de trabajo.") and "1 figura cancelada" in r
    assert calendario.resumen(_datos([], error="Sin red.")).startswith("No pude armar el calendario")


async def test_ruta_y_chat_usan_la_agenda_oficial():
    from httpx import ASGITransport, AsyncClient

    from server import app

    calendario._CACHE.clear()
    agenda = {"sesiones": [_s("10:00 AM", "Sesión del Pleno", "Diputado Oscar Reto")]}
    with patch("scraper.fetch_agenda_camaras", new=AsyncMock(return_value=agenda)) as f, \
         patch("services.orchestrator.llm") as llm, patch("routers.chat.LLM_API_KEY", "k"):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/agenda/calendario?desde=2026-12-10&dias=1")
            assert r.status_code == 200 and "Sesión del Pleno" in r.text
            assert f.await_args.kwargs["desde"] == JUEVES
            r = await c.get("/agenda/calendario?desde=2026-12-10&dias=1&formato=texto")
            assert r.text.startswith("*Agenda del Congreso")

            # Con fecha fija: "de hoy" hacía fallar el test cualquier día que no
            # fuera el 10/12/2026, y con él el release de cada push a main.
            r = await c.post("/chat", json={"messages": [{"role": "user", "content": "dame el calendario del día 10/12/2026"}]})
        assert "[[calendario:" in r.text and "1 actividad: 1 de Diputados" in r.text
        assert not llm.method_calls, "el calendario no pasa por el modelo"
    calendario._CACHE.clear()
