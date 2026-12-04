"""Rutas de sesiones: listado de videos, transcripción y resumen."""
import asyncio
import functools
import threading

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from config import GROQ_API_KEY, LLM_API_KEY, logger
from scraper import (
    CANAL_DEFAULT,
    CANALES_YT,
    fetch_videos_youtube,
    get_yt_captions,
    resolver_video,
    transcribe_with_whisper,
)
from services import llm, sse
from services.prompt_registry import build_sesion_prompt

router = APIRouter()

SESION_SYSTEM = (
    "Eres Diana, experta en análisis parlamentario del Congreso del Perú. "
    "Analizas transcripts de sesiones y los conviertes en resúmenes ejecutivos con tablas."
)


@router.get("/sesiones/cookies-status")
async def sesiones_cookies_status():
    from scraper import COOKIE_PATHS, _get_cookie_path

    path = _get_cookie_path()
    return {"ok": bool(path), "path": path, "search_paths": COOKIE_PATHS}


@router.get("/sesiones/canales")
async def sesiones_canales():
    """Canales de YouTube que se pueden elegir en la pantalla Live."""
    return {"canales": [{"id": k, "nombre": v["nombre"]} for k, v in CANALES_YT.items()],
            "default": CANAL_DEFAULT}


@router.get("/sesiones/videos")
async def sesiones_videos(canal: str = Query(CANAL_DEFAULT, max_length=40)):
    return await fetch_videos_youtube(limit=15, canal=canal)


@router.get("/sesiones/resolver")
async def sesiones_resolver(url: str = Query(..., max_length=500)):
    """Datos de un video suelto a partir de un link pegado (cualquier canal)."""
    return await resolver_video(url)


async def _stream_resumen(titulo: str, texto: str):
    """Genera el resumen de un transcript y lo emite como SSE."""
    messages = [
        {"role": "system", "content": SESION_SYSTEM},
        {"role": "user", "content": build_sesion_prompt(titulo, texto)},
    ]
    async for kind, payload in llm.stream(messages, max_tokens=3000, temperature=0.3):
        if kind == "text":
            yield sse.text(payload)
        elif kind == "status":
            yield sse.status(payload)
        else:
            yield sse.error(payload)
            return
    yield sse.DONE


@router.post("/sesiones/resumir")
async def sesiones_resumir(request: Request):
    body = await request.json()
    video_id = body.get("video_id", "")
    titulo = body.get("titulo", "este video")
    en_vivo = body.get("en_vivo", False)

    async def generate():
        if not video_id:
            yield sse.error("Falta el ID del video")
            return

        # ── Fase 1: subtítulos de YouTube ─────────────────────────
        yield sse.status("Buscando subtítulos en YouTube...")
        loop = asyncio.get_running_loop()
        tr = await loop.run_in_executor(None, get_yt_captions, video_id)

        # ── Fase 2: Whisper si no hay subtítulos ──────────────────
        if not tr:
            if not GROQ_API_KEY:
                yield sse.error("No hay subtítulos disponibles para este video.")
                return

            minutes = 5 if en_vivo else 10
            label = (f"los próximos {minutes} min del stream en vivo" if en_vivo
                     else f"los primeros {minutes} min")
            yield sse.status(
                f"No hay subtítulos. Descargando audio ({label})... esto toma ~2 minutos."
            )

            cancelado = threading.Event()
            try:
                tr = await loop.run_in_executor(
                    None, functools.partial(transcribe_with_whisper, video_id, GROQ_API_KEY,
                                            minutes, en_vivo=en_vivo, cancelado=cancelado)
                )
            except (asyncio.CancelledError, GeneratorExit):
                cancelado.set()   # el cliente se fue: que ffmpeg no siga capturando
                raise
            except Exception as e:
                logger.exception("Whisper falló para %s", video_id)
                yield sse.error(f"No se pudo transcribir el audio: {str(e)[:200]}")
                return
            if not tr.get("ok"):
                yield sse.error(tr.get("error", "No se pudo transcribir el audio."))
                return
            yield sse.status(f"Audio transcrito. Analizando ({tr.get('nota', '')})...")
        else:
            yield sse.status("Subtítulos obtenidos. Analizando sesión...")

        # El frontend usa esto para ofrecer la descarga del transcript crudo.
        yield sse.event({
            "transcript_raw": tr["text"],
            "video_url": f"https://www.youtube.com/watch?v={video_id}",
            "video_titulo": titulo,
        })

        async for ev in _stream_resumen(titulo, tr["text"]):
            yield ev

    return StreamingResponse(sse.vigilar_desconexion(request, generate()),
                             media_type="text/event-stream")


@router.post("/sesiones/resumir-texto")
async def sesiones_resumir_texto(request: Request):
    """Resume un transcript que el usuario pegó manualmente."""
    body = await request.json()
    texto = body.get("texto", "").strip()
    titulo = body.get("titulo", "esta sesión")

    async def generate():
        if not texto:
            yield sse.error("No hay texto para resumir.")
            return
        if not LLM_API_KEY:
            yield sse.error("Falta la API key del proveedor de chat activo.")
            return

        yield sse.status("Analizando transcripción...")
        async for ev in _stream_resumen(titulo, texto):
            yield ev

    return StreamingResponse(sse.ocupando(generate()), media_type="text/event-stream")
