"""
GreatDeal · Backend FastAPI (v0.2 — secciones)
Endpoints:
  GET  /                          → sirve el frontend HTML
  GET  /api/voices                → lista de voces curadas
  POST /api/jobs                  → crea un job (clips + secciones + cta + logo)
  GET  /api/jobs/{job_id}         → estado de un job
  GET  /api/jobs/{job_id}/download → descarga el MP4 final
  POST /api/jobs/{job_id}/reprocess → re-procesa el job con nuevos sections/cta_data
"""
import os
import shutil
import threading
import uuid
import json
from pathlib import Path
from typing import Optional
from datetime import datetime

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Body
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from editor import build_reel, MUSIC_PRESETS
from voice import list_voices, generate_voiceover, build_voiceover_script
from runway_ai import (
    enhance_clip_with_runway, STYLE_PRESETS as RUNWAY_PRESETS,
    estimate_cost_usd, combine_preset_prompts,
)

# Paths
ROOT = Path(__file__).parent.parent
UPLOAD_DIR = ROOT / "uploads"
OUTPUT_DIR = ROOT / "outputs"
FRONTEND_DIR = ROOT / "frontend"
WORK_DIR = ROOT / "work"

for p in [UPLOAD_DIR, OUTPUT_DIR, WORK_DIR]:
    p.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="GreatDeal Editor API", version="0.2")

# CORS: solo los frontends de c2cprops (override con ALLOWED_ORIGINS en env, coma-separado).
# Se permite localhost para desarrollo. Antes era allow_origins=["*"], que dejaba a
# cualquier sitio llamar a los endpoints que gastan saldo de OpenAI/ElevenLabs/Runway.
_default_origins = (
    "https://c2cprops.com,https://www.c2cprops.com,"
    "https://vender.c2cprops.com,https://comprar.c2cprops.com,https://tasar.c2cprops.com,"
    "http://localhost:3000,http://localhost:5173"
)
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", _default_origins).split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS, allow_methods=["*"], allow_headers=["*"])

# In-memory job store
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def set_job(job_id: str, **updates):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(updates)
            JOBS[job_id]["updated"] = datetime.utcnow().isoformat()


@app.get("/")
async def root():
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return JSONResponse({"error": "frontend/index.html not found"}, status_code=404)


@app.head("/")
async def root_head():
    """Health check HEAD endpoint for Render."""
    return JSONResponse({})


@app.get("/health")
async def health():
    """Lightweight health endpoint."""
    return {"status": "ok"}


@app.head("/health")
async def health_head():
    return JSONResponse({})


# ─── UPLOAD READY-MADE REEL ──────────────────────────────────────────────
# El user puede subir un MP4 YA EDITADO (evita el wizard). El video se guarda
# en outputs/ como cualquier reel procesado y devolvemos la URL persistente
# para que después se publique en el marketplace.
@app.post("/api/upload-ready-reel")
async def upload_ready_reel(file: UploadFile = File(...)):
    """Sube un reel ya editado (MP4) a Supabase Storage (persistente). Devuelve URL pública."""
    import requests
    if not file.filename:
        raise HTTPException(400, "Archivo sin nombre")
    # Validación mínima de tipo
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in [".mp4", ".mov", ".m4v", ".webm"]:
        raise HTTPException(400, f"Formato no soportado ({ext}). Usar MP4/MOV/WEBM.")

    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    bucket = os.environ.get("SUPABASE_BUCKET_REELS", "reels")

    # Guardar el archivo a DISCO por chunks — nunca entero en RAM: los videos
    # de 100-300 MB reventaban la memoria del server (512 MB en Render free),
    # FFmpeg moría por OOM y el fallback intentaba subir el original gigante
    # (eso era el 500 "Internal" de Supabase). Ahora todo es streaming.
    import subprocess, tempfile, shutil
    tmp_in = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
    size = 0
    try:
        while True:
            chunk = file.file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > 300 * 1024 * 1024:
                raise HTTPException(400, "Archivo muy grande. Máx 300 MB.")
            tmp_in.write(chunk)
    except HTTPException:
        tmp_in.close()
        os.unlink(tmp_in.name)
        raise
    except Exception as e:
        tmp_in.close()
        os.unlink(tmp_in.name)
        raise HTTPException(500, f"No se pudo leer el archivo: {e}")
    tmp_in.close()
    return _procesar_reel_guardado(tmp_in.name, size, file.content_type or "video/mp4")


def _thumb_desde_video(video_url):
    """El uploader deja la portada al lado del reel con el mismo hash
    (ready_<hash>.mp4 → ready_<hash>.jpg). Si el publicador no mandó
    thumbnail_url, la derivamos del nombre en vez de dejar la card negra.
    Solo aplica a los reels que subimos nosotros."""
    u = (video_url or "").strip()
    if not u or not u.endswith(".mp4"):
        return None
    if "/ready_" not in u:
        return None
    return u[:-4] + ".jpg"


def _r2_cfg():
    """Config de Cloudflare R2 (S3-compatible, egress gratis). Si faltan env vars
    devuelve None y el flujo cae a Supabase Storage como siempre."""
    acc = os.environ.get("R2_ACCOUNT_ID", "").strip()
    key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    sec = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    pub = os.environ.get("R2_PUBLIC_BASE", "").strip().rstrip("/")
    bucket = os.environ.get("R2_BUCKET", "reels").strip()
    if acc and key and sec and pub:
        return {"account": acc, "key": key, "secret": sec, "bucket": bucket, "public": pub}
    return None


def _subir_a_r2(cfg, local_path, out_name, content_type="video/mp4"):
    """Sube el archivo a R2 vía API S3. Devuelve la URL pública o None si falla."""
    try:
        import boto3
        from botocore.config import Config as _BotoCfg
        s3 = boto3.client(
            "s3",
            endpoint_url=f"https://{cfg['account']}.r2.cloudflarestorage.com",
            aws_access_key_id=cfg["key"],
            aws_secret_access_key=cfg["secret"],
            config=_BotoCfg(signature_version="s3v4", retries={"max_attempts": 3}),
            region_name="auto",
        )
        s3.upload_file(
            local_path,
            cfg["bucket"],
            out_name,
            ExtraArgs={
                "ContentType": content_type,
                # Nombres inmutables (hash en el filename) → cachear 1 año.
                "CacheControl": "max-age=31536000, immutable",
            },
        )
        return f"{cfg['public']}/{out_name}"
    except Exception as e:
        print(f"[r2] upload falló: {e}", flush=True)
        return None


def _procesar_reel_guardado(tmp_path, size, content_type="video/mp4"):
    """Comprime si hace falta y sube el reel a Supabase Storage (o disco local).
    Compartido por /api/upload-ready-reel y /api/upload-chunk/finish."""
    import requests, subprocess, shutil
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    bucket = os.environ.get("SUPABASE_BUCKET_REELS", "reels")
    size_mb = size / (1024 * 1024)
    upload_path = tmp_path
    tmp_out = tmp_path + "_opt.mp4"

    # ── NORMALIZACIÓN WEB (siempre) ───────────────────────────────────────
    # Antes solo comprimíamos si el reel superaba el límite de Storage (~48 MB),
    # así que un reel de 30 MB subía crudo tal como salía del editor: medidos en
    # producción, 6,8–8,4 Mbps para 1080x1920. Para feed móvil eso es 3–4x de lo
    # necesario y, sin cache, se re-descarga en cada visita.
    # Ahora todo reel pasa por un encode con techo de bitrate. Verificado sobre
    # un clip 1080x1920/30s/7,6 Mbps: 27,2 MB → 9,5 MB (-65%), misma resolución.
    tmp_norm = tmp_path + "_norm.mp4"
    if os.environ.get("REEL_NORMALIZAR", "1") != "0":
        _crf = os.environ.get("REEL_CRF", "26")
        _maxrate = os.environ.get("REEL_MAXRATE", "2500k")
        cmd_norm = [
            "ffmpeg", "-y", "-i", tmp_path,
            "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
            "-preset", "veryfast", "-crf", _crf,
            "-maxrate", _maxrate, "-bufsize", "5000k",
            "-vf", "scale='min(1080,iw)':-2,fps=30",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart",
            "-threads", "2",
            tmp_norm,
        ]
        try:
            proc = subprocess.run(cmd_norm, capture_output=True, timeout=480)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or b"").decode(errors="ignore")[-400:])
            norm_size = os.path.getsize(tmp_norm)
            # Solo lo usamos si de verdad achica: si el fuente ya venía bien
            # comprimido, re-encodear solo perdería calidad.
            if 50_000 < norm_size < size:
                upload_path = tmp_norm
                size_mb = norm_size / (1024 * 1024)
                content_type = "video/mp4"
                print(f"[upload-ready] Normalizado {size / 1048576:.1f} MB → {size_mb:.1f} MB", flush=True)
            else:
                print(f"[upload-ready] Normalización descartada ({norm_size / 1048576:.1f} MB ≥ original)", flush=True)
        except Exception as e:
            # Nunca bloquear la publicación por esto: si falla, sube el original.
            print(f"[upload-ready] Normalización falló, subo el original: {e}", flush=True)

    # Supabase Storage (plan free) corta los uploads en ~50 MB. Si el reel pesa
    # más, lo comprimimos con FFmpeg (H.264 720p + audio AAC intacto).
    _r2 = _r2_cfg()
    if _r2:
        SUPABASE_MAX_MB = float(os.environ.get("R2_MAX_MB", "80"))
    else:
        SUPABASE_MAX_MB = float(os.environ.get("SUPABASE_MAX_MB", "48"))
    if size_mb > SUPABASE_MAX_MB:
        # ESCALERA DE CALIDAD: el video es la vitrina de la propiedad — se parte
        # en 1080p alta calidad y solo se baja lo mínimo para caber en el límite
        # de Storage. (La receta vieja 720p/CRF26 dejaba los reels borrosos.)
        intentos = ([(1080, 19, "fast"), (1080, 21, "fast"), (1080, 24, "fast"), (720, 24, "veryfast")]
                    if _r2 else
                    [(1080, 20, "fast"), (1080, 23, "fast"), (720, 23, "veryfast"), (720, 27, "veryfast")])
        print(f"[upload-ready] {size_mb:.1f} MB > {SUPABASE_MAX_MB:.0f} MB → comprimiendo con FFmpeg (escalera de calidad)…", flush=True)
        for _res, _crf, _preset in intentos:
            cmd = [
                "ffmpeg", "-y", "-i", tmp_path,
                "-vf", f"scale='min({_res},iw)':-2",
                "-c:v", "libx264", "-preset", _preset, "-crf", str(_crf),
                "-c:a", "aac", "-b:a", "160k",
                "-movflags", "+faststart",
                "-threads", "2",
                tmp_out,
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=480)
                if proc.returncode != 0:
                    raise RuntimeError((proc.stderr or b"").decode(errors="ignore")[-400:])
                comp_size = os.path.getsize(tmp_out)
                comp_mb = comp_size / (1024 * 1024)
                print(f"[upload-ready] intento {_res}p CRF{_crf} → {comp_mb:.1f} MB", flush=True)
                if comp_size > 50_000 and comp_mb <= SUPABASE_MAX_MB:
                    upload_path = tmp_out
                    size_mb = comp_mb
                    content_type = "video/mp4"
                    print(f"[upload-ready] Comprimido a {size_mb:.1f} MB ({_res}p CRF{_crf})", flush=True)
                    break
            except Exception as e:
                print(f"[upload-ready] FFmpeg falló en {_res}p CRF{_crf}: {e}", flush=True)
        if size_mb > SUPABASE_MAX_MB:
            for _pth in (tmp_path, tmp_out, tmp_norm):
                try:
                    os.unlink(_pth)
                except Exception:
                    pass
            raise HTTPException(400, f"No pude comprimir el video en el servidor (queda en {size_mb:.0f} MB y el almacenamiento acepta {SUPABASE_MAX_MB:.0f} MB). Expórtalo en 720p o más corto e intenta de nuevo.")

    _hash = uuid.uuid4().hex[:12]
    out_name = f"ready_{_hash}.mp4"

    # ── PORTADA AUTOMÁTICA ────────────────────────────────────────────────
    # Si el publicador no sube foto de portada, `thumbnail_url` queda en null y
    # la card del feed cae al truco <video src="...#t=0.5">, que en iOS Safari
    # muchas veces no pinta frame: la card se ve negra. Sacamos un JPG del
    # segundo 1 (el 0 suele ser negro o fade-in) y lo subimos al lado del reel.
    thumb_name = f"ready_{_hash}.jpg"
    tmp_thumb = tmp_path + "_thumb.jpg"
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-ss", "1", "-i", upload_path, "-frames:v", "1",
             "-vf", "scale='min(540,iw)':-2", "-q:v", "4", tmp_thumb],
            capture_output=True, timeout=60,
        )
        if proc.returncode != 0 or not os.path.exists(tmp_thumb):
            tmp_thumb = None
    except Exception as e:
        print(f"[upload-ready] No pude generar la portada: {e}", flush=True)
        tmp_thumb = None

    def _cleanup():
        for _pth in (tmp_path, tmp_out, tmp_norm, tmp_thumb):
            if not _pth:
                continue
            try:
                os.unlink(_pth)
            except Exception:
                pass

    def _subir_thumb_supabase():
        """Sube la portada al mismo bucket. Nunca revienta la publicación."""
        if not (tmp_thumb and supabase_url and supabase_key):
            return None
        try:
            with open(tmp_thumb, "rb") as fh:
                r = requests.post(
                    f"{supabase_url}/storage/v1/object/{bucket}/{thumb_name}",
                    headers={
                        "apikey": supabase_key,
                        "Authorization": f"Bearer {supabase_key}",
                        "Content-Type": "image/jpeg",
                        "x-upsert": "true",
                        "cache-control": "max-age=31536000, immutable",
                    },
                    data=fh,
                    timeout=60,
                )
            if r.status_code in (200, 201):
                return f"{supabase_url}/storage/v1/object/public/{bucket}/{thumb_name}"
            print(f"[upload-ready] Portada rechazada: {r.status_code}", flush=True)
        except Exception as e:
            print(f"[upload-ready] Error subiendo portada: {e}", flush=True)
        return None

    # Destino preferido: Cloudflare R2 (egress gratis, sin límite de 50 MB)
    if _r2:
        public_url = _subir_a_r2(_r2, upload_path, out_name, content_type)
        if public_url:
            thumb_url = None
            if tmp_thumb:
                thumb_url = _subir_a_r2(_r2, tmp_thumb, thumb_name, "image/jpeg")
            print(f"[upload-ready] Subido a R2 → {public_url}", flush=True)
            _cleanup()
            return {"ok": True, "file_url": public_url, "thumb_url": thumb_url,
                    "size_mb": round(size_mb, 2), "storage": "r2"}
        print("[upload-ready] R2 falló — cayendo a Supabase Storage", flush=True)

    # Si hay Supabase configurada → subir a Storage por STREAMING desde disco
    if supabase_url and supabase_key:
        try:
            upload_url = f"{supabase_url}/storage/v1/object/{bucket}/{out_name}"
            with open(upload_path, "rb") as fh:
                r = requests.post(
                    upload_url,
                    headers={
                        "apikey": supabase_key,
                        "Authorization": f"Bearer {supabase_key}",
                        "Content-Type": content_type,
                        "x-upsert": "true",
                        # Los nombres son hashes inmutables (ready_<hash>.mp4):
                        # si el video cambia, cambia el nombre. Cachear 1 año es
                        # seguro y evita re-bajar 10-30 MB en cada visita al feed.
                        "cache-control": "max-age=31536000, immutable",
                    },
                    data=fh,
                    timeout=180,
                )
            if r.status_code not in (200, 201):
                print(f"[upload-ready] Supabase Storage rechazó: {r.status_code} {r.text[:400]}", flush=True)
                _cleanup()
                raise HTTPException(500, f"Supabase Storage rechazó el upload ({r.status_code}): {r.text[:300]}")
            public_url = f"{supabase_url}/storage/v1/object/public/{bucket}/{out_name}"
            thumb_url = _subir_thumb_supabase()
            print(f"[upload-ready] Subido a Supabase Storage → {public_url}", flush=True)
            _cleanup()
            return {"ok": True, "file_url": public_url, "thumb_url": thumb_url,
                    "size_mb": round(size_mb, 2), "storage": "supabase"}
        except HTTPException:
            raise
        except Exception as e:
            print(f"[upload-ready] Error subiendo a Supabase Storage: {e}", flush=True)
            # Fallback a disco local si falla Supabase
            pass

    # Fallback: guardar en disco local (efímero en Render — se pierde en redeploy)
    out_path = OUTPUT_DIR / out_name
    try:
        shutil.move(upload_path, out_path)
    except Exception as e:
        _cleanup()
        raise HTTPException(500, f"No se pudo guardar el archivo: {e}")
    _cleanup()
    file_url = f"/api/files/{out_name}"
    return {"ok": True, "file_url": file_url, "size_mb": round(size_mb, 2), "storage": "local", "warning": "guardado en disco efímero — se pierde en redeploy"}


# ─── UPLOAD POR TROZOS (móvil) ───────────────────────────────────────────
# Los teléfonos fallaban subiendo el reel de una pieza ("Failed to fetch" en 0%):
# conexiones móviles inestables y el bug de Android/Chrome con archivos de Drive
# (ERR_UPLOAD_FILE_CHANGED aborta el POST entero). El frontend ahora sube trozos
# de 4 MB (leídos a memoria) con reintento por trozo, y al final llama a finish
# que ensambla y procesa igual que /api/upload-ready-reel.
CHUNKS_DIR = UPLOAD_DIR / "chunks"
CHUNKS_DIR.mkdir(parents=True, exist_ok=True)


def _upload_id_valido(v: str) -> bool:
    import re as _re
    return bool(_re.fullmatch(r"[a-f0-9]{16,40}", v or ""))


@app.post("/api/upload-chunk")
async def upload_chunk(
    chunk: UploadFile = File(...),
    upload_id: str = Form(...),
    index: int = Form(...),
):
    """Recibe un trozo del video. Idempotente: re-enviar un index lo sobreescribe."""
    if not _upload_id_valido(upload_id):
        raise HTTPException(400, "upload_id inválido")
    if index < 0 or index > 200:
        raise HTTPException(400, "index fuera de rango")
    d = CHUNKS_DIR / upload_id
    d.mkdir(parents=True, exist_ok=True)
    data = chunk.file.read(9 * 1024 * 1024)
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(400, "Trozo muy grande (máx 8 MB)")
    with open(d / f"part_{index:04d}", "wb") as f:
        f.write(data)
    return {"ok": True, "index": index, "bytes": len(data)}


@app.post("/api/upload-chunk/finish")
async def upload_chunk_finish(
    upload_id: str = Form(...),
    total: int = Form(...),
    filename: str = Form("video.mp4"),
):
    """Ensambla los trozos y procesa el reel (compresión + Supabase Storage)."""
    import shutil as _sh, tempfile
    if not _upload_id_valido(upload_id):
        raise HTTPException(400, "upload_id inválido")
    if total <= 0 or total > 200:
        raise HTTPException(400, "total inválido")
    ext = os.path.splitext(filename)[1].lower() or ".mp4"
    if ext not in [".mp4", ".mov", ".m4v", ".webm"]:
        raise HTTPException(400, f"Formato no soportado ({ext}). Usar MP4/MOV/WEBM.")
    d = CHUNKS_DIR / upload_id
    faltan = [i for i in range(total) if not (d / f"part_{i:04d}").exists()]
    if faltan:
        raise HTTPException(409, f"Faltan trozos: {faltan[:10]} — reintenta la subida")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
    tmp.close()
    size = 0
    try:
        with open(tmp.name, "wb") as out:
            for i in range(total):
                p = d / f"part_{i:04d}"
                with open(p, "rb") as f_in:
                    _sh.copyfileobj(f_in, out)
                size += p.stat().st_size
    except Exception as e:
        os.unlink(tmp.name)
        raise HTTPException(500, f"No pude ensamblar el video: {e}")
    _sh.rmtree(d, ignore_errors=True)
    if size > 300 * 1024 * 1024:
        os.unlink(tmp.name)
        raise HTTPException(400, "Archivo muy grande. Máx 300 MB.")
    if size < 50_000:
        os.unlink(tmp.name)
        raise HTTPException(400, "El archivo llegó vacío o incompleto. Vuelve a elegir el video (si está en Drive, prueba bajarlo al teléfono primero).")
    print(f"[upload-chunk] ensamblado {upload_id}: {total} trozos, {size/1024/1024:.1f} MB", flush=True)
    return _procesar_reel_guardado(tmp.name, size, "video/mp4")


# ─── CONTENT MODERATION (frames del video) ───────────────────────────────
# Recibe hasta 5 frames del video en base64 y usa OpenAI GPT-4o-mini con
# visión para decidir si el contenido es apropiado para el marketplace.
# Bloquea: desnudos, violencia, contenido explícito, ilegal.
@app.post("/api/moderate")
async def moderate_content(payload: dict = Body(...)):
    """Modera frames de un video con OpenAI Vision. Devuelve {safe, reason}."""
    import requests as reqs
    openai_key = os.environ.get("OPENAI_API_KEY", "")
    if not openai_key:
        # Si no hay OpenAI configurada, permitir por default (fail-open) pero avisar
        return {"safe": True, "reason": "moderación no configurada (OPENAI_API_KEY faltante)"}

    frames = payload.get("frames", [])
    if not frames or not isinstance(frames, list):
        raise HTTPException(400, "Falta array de frames en base64")
    if len(frames) > 6:
        frames = frames[:6]

    # Construir mensaje para GPT-4o-mini con visión
    content = [
        {
            "type": "text",
            "text": (
                "Analiza estos frames de un video para un marketplace inmobiliario chileno "
                "(C2C, público general incluyendo familias). Es SEGURO publicar SOLO si:\n"
                "- No hay desnudos ni contenido sexual\n"
                "- No hay violencia gráfica ni armas apuntando\n"
                "- No hay drogas ilegales\n"
                "- No hay incitación al odio ni discriminación\n"
                "- No hay contenido claramente ilegal\n\n"
                "Es OK: casas, departamentos, muebles, gente vestida caminando, mascotas, "
                "vistas, paisajes, planos arquitectónicos.\n\n"
                "Responde SOLO con JSON en este formato exacto:\n"
                '{"safe": true} si es OK, o {"safe": false, "reason": "razón corta"} si no.'
            ),
        }
    ]
    for b64 in frames:
        # Aceptar data URL o base64 pelado
        url = b64 if b64.startswith("data:") else f"data:image/jpeg;base64,{b64}"
        content.append({"type": "image_url", "image_url": {"url": url, "detail": "low"}})

    try:
        res = reqs.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {openai_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": content}],
                "max_tokens": 100,
                "response_format": {"type": "json_object"},
            },
            timeout=25,
        )
    except Exception as e:
        # Fail-open ante error de red (no bloquear al user)
        return {"safe": True, "reason": f"error contactando moderación: {e}"}

    if res.status_code != 200:
        return {"safe": True, "reason": f"moderación respondió {res.status_code}"}

    try:
        out = res.json()
        text = out["choices"][0]["message"]["content"]
        parsed = json.loads(text)
        return {
            "safe": bool(parsed.get("safe", True)),
            "reason": parsed.get("reason", ""),
        }
    except Exception:
        return {"safe": True, "reason": "moderación no pudo parsear respuesta"}


# ─── PUBLISH TO C2C MARKETPLACE ──────────────────────────────────────────
# Inserta una propiedad en la tabla `properties` de Supabase (de properties-app)
# para que aparezca automáticamente en el feed de /comprar.
#
# Requiere env vars en Render:
#   SUPABASE_URL                   ej: https://xxxx.supabase.co
#   SUPABASE_SERVICE_ROLE_KEY      key 'service_role' (NO la anon — bypassa RLS)
#
# Schema esperado (tabla properties en properties-app):
#   type, operacion, price, currency, comuna, beds, baths, area,
#   title, description, video_url, thumbnail_url
@app.post("/api/publish")
async def publish_to_marketplace(payload: dict = Body(...)):
    """Publica la propiedad recién generada en el feed de C2C properties."""
    import requests
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not supabase_url or not supabase_key:
        raise HTTPException(
            500,
            "Supabase no configurada — falta SUPABASE_URL o SUPABASE_SERVICE_ROLE_KEY en Render env vars",
        )

    video_url = payload.get("video_url")
    if not video_url:
        raise HTTPException(400, "Falta video_url en el payload")

    # ─── Si el video vive en el disco EFÍMERO de este backend, migrarlo a Supabase Storage ──
    # Esto asegura que la publicación no se rompa cuando Render redeployee (borra outputs/).
    _bucket = os.environ.get("SUPABASE_BUCKET_REELS", "reels")

    def _is_local_video(url: str) -> bool:
        """True si la URL apunta a un archivo servido por este backend (relativo o absoluto)."""
        if not url: return False
        u = url.strip()
        if u.startswith("/api/files/"): return True
        try:
            from urllib.parse import urlparse
            host = urlparse(u).netloc
            return "greatdeal-api" in host or "onrender.com" in host
        except Exception:
            return False

    def _migrate_video_to_storage(url: str) -> str | None:
        """Descarga el video del backend local y lo sube a Supabase Storage. Devuelve URL pública."""
        import requests as _req
        sb_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
        sb_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
        if not sb_url or not sb_key:
            return None
        # Reconstruir URL absoluta si vino como path relativo
        abs_url = url
        if url.startswith("/"):
            # Usar host de este backend (leído del payload o env)
            base = os.environ.get("BACKEND_PUBLIC_URL", "https://greatdeal-api.onrender.com").rstrip("/")
            abs_url = f"{base}{url}"
        # Descargar
        try:
            resp = _req.get(abs_url, stream=True, timeout=120)
            if resp.status_code != 200:
                print(f"[publish][migrate] no se pudo descargar {abs_url}: {resp.status_code}", flush=True)
                return None
            data = resp.content
        except Exception as e:
            print(f"[publish][migrate] error descargando {abs_url}: {e}", flush=True)
            return None
        # Subir a Supabase Storage
        new_name = f"pub_{uuid.uuid4().hex[:12]}.mp4"
        try:
            up = _req.post(
                f"{sb_url}/storage/v1/object/{_bucket}/{new_name}",
                headers={
                    "apikey": sb_key,
                    "Authorization": f"Bearer {sb_key}",
                    "Content-Type": "video/mp4",
                    "x-upsert": "true",
                },
                data=data,
                timeout=120,
            )
            if up.status_code not in (200, 201):
                print(f"[publish][migrate] Storage rechazó ({up.status_code}): {up.text[:300]}", flush=True)
                return None
            public = f"{sb_url}/storage/v1/object/public/{_bucket}/{new_name}"
            print(f"[publish][migrate] {url} → {public}", flush=True)
            return public
        except Exception as e:
            print(f"[publish][migrate] error subiendo a Storage: {e}", flush=True)
            return None

    if _is_local_video(video_url):
        migrated = _migrate_video_to_storage(video_url)
        if migrated:
            video_url = migrated
        # Si falla la migración, seguimos con la URL original (mejor publicar roto que no publicar)

    # Helpers de coerción segura
    def _f(v):
        try:
            return float(v) if v not in (None, "", "null") else None
        except (TypeError, ValueError):
            return None

    def _i(v):
        try:
            return int(float(v)) if v not in (None, "", "null") else None
        except (TypeError, ValueError):
            return None

    def _norm_wa(v):
        """Normaliza número de WhatsApp: solo dígitos (así +56 9 1234 y 56912344 son iguales)."""
        if not v: return ""
        return "".join(ch for ch in str(v) if ch.isdigit())

    # ─── UPSERT PROFILE por WhatsApp (cada número = un usuario único) ──────
    # Si ya hay un profile con ese WA, usamos su owner_id. Si no, lo creamos.
    contact_wa_raw = (payload.get("contact_wa") or "").strip()[:30]
    contact_wa_norm = _norm_wa(contact_wa_raw)

    # ─── Verificación OBLIGATORIA del contacto (si el canal está configurado) ──
    # El frontend manda contact_verify_token (emitido por /api/verify/check).
    # Sin canal configurado (faltan env vars Twilio/Resend), no se exige nada.
    _metodo_contacto = (payload.get("contact_method") or "whatsapp").lower().strip()
    _verify_token = (payload.get("contact_verify_token") or "").strip()
    _email_contacto = (payload.get("contact_email") or "").strip().lower()[:120]
    contact_verified = False
    if _metodo_contacto == "email":
        if _email_verify_disponible():
            if not (_email_contacto and _token_valido("email:" + _email_contacto, _verify_token)):
                raise HTTPException(403, "El mail no está verificado. Vuelve al formulario, pide el código y confírmalo antes de publicar.")
            contact_verified = True
    else:
        if _twilio_cfg() is not None:
            _tel_e164 = _norm_phone_e164(contact_wa_raw)
            if not (_tel_e164 and _token_valido("phone:" + _tel_e164, _verify_token)):
                raise HTTPException(403, "El teléfono no está verificado. Vuelve al formulario, pide el código y confírmalo antes de publicar.")
            contact_verified = True
    owner_name = (payload.get("owner_name") or "").strip()[:80] or "Vendedor"
    owner_id_resolved = None
    profile_debug = {"wa_norm": contact_wa_norm, "name": owner_name, "found": None, "created": None, "error": None}

    supabase_headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Content-Type": "application/json",
    }

    if contact_wa_norm:
        import uuid as _uuid
        try:
            # Buscar profile con ese WA (normalizado)
            search_url = f"{supabase_url}/rest/v1/profiles?wa=eq.{contact_wa_norm}&select=id,name&limit=1"
            r_find = requests.get(search_url, headers=supabase_headers, timeout=10)
            print(f"[publish][profile] SEARCH status={r_find.status_code} body={r_find.text[:300]}", flush=True)
            found = r_find.json() if r_find.ok else []
            if found and len(found) > 0:
                owner_id_resolved = found[0].get("id")
                profile_debug["found"] = owner_id_resolved
                print(f"[publish] reusing profile {owner_id_resolved} for wa {contact_wa_norm}", flush=True)
            else:
                # Crear profile nuevo. `profiles.id` normalmente es un UUID FK a auth.users.
                # Como acá no tenemos auth, generamos uno nuevo (Supabase acepta cualquier UUID válido).
                new_id = str(_uuid.uuid4())
                new_profile = {
                    "id": new_id,
                    "wa": contact_wa_norm,
                    "name": owner_name,
                    "verified": bool(contact_verified and _metodo_contacto != "email"),
                }
                r_new = requests.post(
                    f"{supabase_url}/rest/v1/profiles",
                    headers={**supabase_headers, "Prefer": "return=representation"},
                    json=new_profile,
                    timeout=10,
                )
                print(f"[publish][profile] CREATE status={r_new.status_code} body={r_new.text[:400]} sent={new_profile}", flush=True)
                if r_new.ok:
                    created = r_new.json()
                    if isinstance(created, list) and created:
                        owner_id_resolved = created[0].get("id")
                    elif isinstance(created, dict):
                        owner_id_resolved = created.get("id")
                    else:
                        # Fallback: use el UUID que generamos
                        owner_id_resolved = new_id
                    profile_debug["created"] = owner_id_resolved
                    print(f"[publish] created profile {owner_id_resolved} for wa {contact_wa_norm} name={owner_name}", flush=True)
                else:
                    profile_debug["error"] = f"HTTP {r_new.status_code}: {r_new.text[:200]}"
                    print(f"[publish] profile create failed ({r_new.status_code}): {r_new.text[:400]}", flush=True)
        except Exception as e:
            profile_debug["error"] = str(e)
            print(f"[publish] profile upsert failed: {e}", flush=True)
            # No es fatal — seguimos sin owner_id (nullable)

    # Sanitize features (array de strings validados POR TIPO de propiedad —
    # cada tipo tiene su propio catálogo, igual que los filtros del comprador
    # en properties-app.jsx / FILTER_CATALOGS. Evita que se cuelen keys de un
    # tipo en otro, ej. "piscina_edif" en una Parcela.)
    _tipo_prop = (payload.get("type") or "Casa").strip()[:40]
    _valid_features_por_tipo = {
        "Casa": {"piscina", "quincho", "jardin", "sala_estar", "condominio", "dorm_servicio", "calefaccion", "guardia", "amoblada", "cerco_electrico"},
        "Departamento": {"terraza", "jardin", "dorm_servicio", "calefaccion", "bodega", "conserje_24", "piscina_edif", "quincho_edif", "gimnasio", "salon_eventos", "amoblado"},
        "Sitio": {"urbanizado", "plano", "uso_habitacional", "uso_industrial", "uso_comercial", "uso_agricola", "construc_altura"},
        "Parcela": {"ganadero", "forestal", "agricola", "conservacion", "derechos_agua", "frutal"},
        "Oficina": {"planta_libre", "amoblada_ofi", "conserje_24", "cocina", "terraza", "jardin", "bodega"},
        "Industrial": {"conserje_24", "bodega", "oficinas_ind"},
    }
    # Fallback: unión de todos los catálogos si el tipo no matchea ninguno de los 6
    _valid_features = _valid_features_por_tipo.get(_tipo_prop) or set().union(*_valid_features_por_tipo.values())
    _raw_features = payload.get("features") or []
    features_clean = [f for f in _raw_features if isinstance(f, str) and f in _valid_features]

    # Sanitize condition
    _cond_raw = (payload.get("condition") or "").lower().strip()
    condition_clean = _cond_raw if _cond_raw in ("nuevo", "usado") else None

    row = {
        "type":            _tipo_prop,
        "operacion":       (payload.get("operacion") or "venta").lower().strip(),
        "price":           _f(payload.get("price")),
        "currency":        (payload.get("currency") or "UF").strip()[:8],
        "comuna":          (payload.get("comuna") or "").strip()[:80],
        "beds":            _i(payload.get("beds")),
        "baths":           _i(payload.get("baths")),
        "area":            _f(payload.get("area")),
        # Nuevos campos para que los filtros del feed comprador funcionen
        "terreno_m2":      _f(payload.get("terreno_m2")),
        "terraza_m2":      _f(payload.get("terraza_m2")),
        "parking":         _i(payload.get("parking")),
        "condition":       condition_clean,       # "nuevo" | "usado" | null
        "features":        features_clean,        # array (jsonb en Supabase)
        "title":           (payload.get("title") or "").strip()[:140],
        "description":     (payload.get("description") or "").strip(),
        "video_url":       video_url,
        "thumbnail_url":   payload.get("thumbnail_url") or _thumb_desde_video(video_url),
        # NUEVOS campos para ubicación en Google Maps + contacto
        "loc":             (payload.get("loc") or "").strip()[:200],         # dirección completa
        "vanity_location": (payload.get("vanity_location") or "").strip()[:120],  # nombre amigable
        "lat":             _f(payload.get("lat")),
        "lng":             _f(payload.get("lng")),
        "contact_wa":      contact_wa_norm,   # número normalizado (solo dígitos)
        # Método de contacto elegido: whatsapp | telefono | email | ejecutivo
        "contact_method":  (payload.get("contact_method") or "whatsapp").lower().strip()[:20],
        "contact_email":   ((payload.get("contact_email") or "").strip()[:120] or None),
        "contact_verified": contact_verified,  # bool — si falta la columna, el retry la omite
        "owner_id":        owner_id_resolved, # linkeado por WA (o null si falló)
        "status":          "published",       # explícito para asegurar que salga en el feed
    }
    # Saca claves con valor None para no pisar defaults de la DB
    row = {k: v for k, v in row.items() if v is not None}

    # Insert RESILIENTE al esquema: si la tabla 'properties' aún no tiene alguna
    # columna nueva (PGRST204 "Could not find the 'X' column"), la quitamos del
    # row y reintentamos — así publicar nunca se cae por desalineación de schema.
    # Cuando se agreguen las columnas en Supabase, los campos entran solos.
    import re as _re
    res = None
    dropped = []
    for _intento in range(6):
        try:
            res = requests.post(
                f"{supabase_url}/rest/v1/properties",
                headers={
                    "apikey": supabase_key,
                    "Authorization": f"Bearer {supabase_key}",
                    "Content-Type": "application/json",
                    "Prefer": "return=representation",
                },
                json=row,
                timeout=15,
            )
        except Exception as e:
            raise HTTPException(502, f"No se pudo contactar Supabase: {e}")
        if res.status_code in (200, 201):
            break
        m = _re.search(r"Could not find the '([^']+)' column", res.text or "")
        if m and m.group(1) in row:
            dropped.append(m.group(1))
            row.pop(m.group(1), None)
            print(f"[publish] Columna '{m.group(1)}' no existe en 'properties' — se omite y reintenta (falta migrar el schema en Supabase)", flush=True)
            continue
        break
    if dropped:
        print(f"[publish] AVISO: campos omitidos por schema desactualizado: {dropped}. Agregar columnas en Supabase (SQL: alter table properties add column ...).", flush=True)

    if res is None or res.status_code not in (200, 201):
        raise HTTPException(
            500,
            f"Supabase rechazó el insert ({res.status_code if res is not None else '?'}): {(res.text if res is not None else '')[:1500]}",
        )

    inserted = res.json()
    prop_id = None
    if isinstance(inserted, list) and inserted:
        prop_id = inserted[0].get("id")
    elif isinstance(inserted, dict):
        prop_id = inserted.get("id")

    # Feed URL incluye el ID de la propiedad recién publicada + owner_id para que
    # properties-app (a) muestre toast de bienvenida (b) reconozca al vendedor sin auth.
    feed_url = "https://c2cprops.com/comprar?tab=reels&guest=1"
    if prop_id:
        feed_url += f"&justPublished={prop_id}"
    if owner_id_resolved:
        feed_url += f"&owner={owner_id_resolved}"
    return {
        "ok": True,
        "id": prop_id,
        "owner_id": owner_id_resolved,
        "owner_name": owner_name,
        "feed_url": feed_url,
        "_profile_debug": profile_debug,  # temporal para debuggear el upsert de profile
    }



# ─── Verificación de contacto por código (OTP) ────────────────────────────
# Objetivo: que teléfono y mail del vendedor sean REALES antes de publicar.
#   · Email    → código propio de 6 dígitos, enviado vía Resend (RESEND_API_KEY)
#                o, si no hay Resend, por SMTP (SMTP_HOST/USER/PASS, ya usados
#                por /api/hire-request).
#   · Teléfono → Twilio Verify (TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN /
#                TWILIO_VERIFY_SERVICE_SID). Canal WhatsApp con respaldo SMS.
#                Twilio genera y valida el código (no lo guardamos nosotros).
# Al validar, firmamos un token HMAC (24 h) que /api/publish EXIGE cuando el
# canal correspondiente está configurado. Si el canal NO está configurado
# (faltan env vars), la verificación se desactiva sola y publicar sigue
# funcionando como hoy — así el deploy es seguro antes de crear las cuentas.
import hmac as _hmac
import hashlib as _hashlib
import time as _time
import secrets as _secrets

_VERIFY_CODES: dict[str, dict] = {}   # "email:x@y.cl" → {hash, expires, attempts}
_VERIFY_SENDS: dict[str, list] = {}   # dest → [timestamps de envíos] (rate limit)
_VERIFY_LOCK = threading.Lock()


def _verify_secret() -> bytes:
    return (
        os.environ.get("VERIFY_TOKEN_SECRET")
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or "dev-secret-cambiar"
    ).encode()


def _sign_verified(dest: str) -> str:
    """Token firmado que certifica que `dest` fue verificado ahora."""
    ts = str(int(_time.time()))
    mac = _hmac.new(_verify_secret(), f"{dest}|{ts}".encode(), _hashlib.sha256).hexdigest()
    return f"{ts}.{mac}"


def _token_valido(dest: str, token: str, max_age_s: int = 86400) -> bool:
    try:
        ts, mac = (token or "").split(".", 1)
        if _time.time() - int(ts) > max_age_s:
            return False
        esperado = _hmac.new(_verify_secret(), f"{dest}|{ts}".encode(), _hashlib.sha256).hexdigest()
        return _hmac.compare_digest(mac, esperado)
    except Exception:
        return False


def _norm_phone_e164(v) -> str:
    """Normaliza a E.164 chileno: '9 1234 5678' → '+56912345678'.
    MISMA regla que normPhoneE164 del frontend — si cambia una, cambiar la otra."""
    s = str(v or "").strip()
    d = "".join(ch for ch in s if ch.isdigit())
    if not d:
        return ""
    if s.startswith("+"):
        return "+" + d
    if d.startswith("56") and len(d) >= 11:
        return "+" + d
    if len(d) == 9:
        return "+56" + d
    return "+" + d


def _twilio_cfg():
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
    tok = os.environ.get("TWILIO_AUTH_TOKEN", "")
    vsid = os.environ.get("TWILIO_VERIFY_SERVICE_SID", "")
    return (sid, tok, vsid) if (sid and tok and vsid) else None


def _email_verify_disponible() -> bool:
    if os.environ.get("RESEND_API_KEY"):
        return True
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASS"))


def _rate_limit_ok(dest: str) -> tuple[bool, str]:
    """Máx 4 envíos por hora y 1 por minuto por destino."""
    now = _time.time()
    with _VERIFY_LOCK:
        sends = [t for t in _VERIFY_SENDS.get(dest, []) if now - t < 3600]
        if sends and now - sends[-1] < 60:
            return False, "Espera un minuto antes de pedir otro código."
        if len(sends) >= 4:
            return False, "Demasiados intentos. Prueba de nuevo en una hora."
        sends.append(now)
        _VERIFY_SENDS[dest] = sends
    return True, ""


def _enviar_codigo_email(email: str, codigo: str) -> tuple[bool, str]:
    """Envía el código por Resend (preferido) o SMTP. Devuelve (ok, error)."""
    import requests as _req
    asunto = f"{codigo} es tu código de verificación · C2C props"
    html = f"""
    <html><body style="font-family: Arial, sans-serif; color:#222; background:#faf8f4; padding:24px;">
      <div style="max-width:420px; margin:0 auto; background:#fff; border-radius:14px; padding:28px; border:1px solid #eee;">
        <h2 style="color:#A6601C; margin:0 0 6px; font-size:19px;">Verifica tu correo</h2>
        <p style="font-size:14px; color:#555; margin:0 0 18px;">Usa este código para confirmar tu contacto en la publicación de tu propiedad:</p>
        <div style="font-size:34px; letter-spacing:10px; font-weight:700; text-align:center; padding:14px 0; background:#faf5ec; border-radius:10px; color:#222;">{codigo}</div>
        <p style="font-size:12px; color:#999; margin:18px 0 0;">El código vence en 10 minutos. Si no fuiste tú, ignora este mail.</p>
      </div>
    </body></html>"""

    resend_key = os.environ.get("RESEND_API_KEY", "")
    if resend_key:
        remitente = os.environ.get("VERIFY_FROM_EMAIL", "C2C props <verificacion@c2cprops.com>")
        try:
            r = _req.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json={"from": remitente, "to": [email], "subject": asunto, "html": html},
                timeout=15,
            )
            if r.status_code in (200, 201):
                return True, ""
            print(f"[verify][resend] fallo {r.status_code}: {r.text[:300]}", flush=True)
            # cae al respaldo SMTP si existe
        except Exception as e:
            print(f"[verify][resend] error: {e}", flush=True)

    smtp_host = os.environ.get("SMTP_HOST", "")
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    if smtp_host and smtp_user and smtp_pass:
        try:
            import smtplib
            from email.mime.text import MIMEText
            from email.mime.multipart import MIMEMultipart
            msg = MIMEMultipart("alternative")
            msg["Subject"] = asunto
            msg["From"] = smtp_user
            msg["To"] = email
            msg.attach(MIMEText(html, "html"))
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as s:
                s.starttls()
                s.login(smtp_user, smtp_pass)
                s.sendmail(smtp_user, [email], msg.as_string())
            return True, ""
        except Exception as e:
            print(f"[verify][smtp] error: {e}", flush=True)
            return False, "No se pudo enviar el mail. Intenta de nuevo en unos minutos."
    return False, "El envío de mails no está configurado."


@app.get("/api/verify/config")
async def verify_config():
    """Qué canales de verificación están operativos (el frontend se adapta)."""
    return {"phone": _twilio_cfg() is not None, "email": _email_verify_disponible()}


@app.post("/api/verify/start")
async def verify_start(payload: dict = Body(...)):
    """Envía un código de verificación al teléfono (WhatsApp→SMS) o al mail."""
    import requests as _req
    channel = (payload.get("channel") or "").lower().strip()

    if channel == "email":
        email = (payload.get("destination") or "").strip().lower()[:120]
        if not email or "@" not in email or "." not in email.split("@")[-1]:
            raise HTTPException(400, "Email inválido")
        if not _email_verify_disponible():
            raise HTTPException(503, "Verificación por mail no configurada")
        ok, msg = _rate_limit_ok("email:" + email)
        if not ok:
            raise HTTPException(429, msg)
        codigo = f"{_secrets.randbelow(1000000):06d}"
        with _VERIFY_LOCK:
            _VERIFY_CODES["email:" + email] = {
                "hash": _hashlib.sha256((codigo + email).encode()).hexdigest(),
                "expires": _time.time() + 600,
                "attempts": 0,
            }
        enviado, err = _enviar_codigo_email(email, codigo)
        if not enviado:
            raise HTTPException(502, err or "No se pudo enviar el código")
        print(f"[verify] código email enviado a {email}", flush=True)
        return {"ok": True, "channel": "email"}

    if channel == "phone":
        cfg = _twilio_cfg()
        if not cfg:
            raise HTTPException(503, "Verificación de teléfono no configurada")
        sid, tok, vsid = cfg
        dest = _norm_phone_e164(payload.get("destination"))
        if not dest or len(dest) < 11:
            raise HTTPException(400, "Número de teléfono inválido")
        ok, msg = _rate_limit_ok("phone:" + dest)
        if not ok:
            raise HTTPException(429, msg)
        via = None
        errores = []
        for canal_twilio in ("whatsapp", "sms"):
            try:
                r = _req.post(
                    f"https://verify.twilio.com/v2/Services/{vsid}/Verifications",
                    auth=(sid, tok),
                    data={"To": dest, "Channel": canal_twilio, "Locale": "es"},
                    timeout=15,
                )
                if r.status_code in (200, 201):
                    via = canal_twilio
                    break
                try:
                    _tw = r.json()
                except Exception:
                    _tw = {}
                # código de error Twilio (p.ej. 21408 = región SMS deshabilitada,
                # 20003 = credenciales inválidas, 60xxx = Verify) — clave para diagnosticar
                errores.append(f"{canal_twilio} {r.status_code}/{_tw.get('code', '?')}")
                print(f"[verify][twilio][{canal_twilio}] fallo {r.status_code}: {r.text[:300]}", flush=True)
            except Exception as e:
                errores.append(f"{canal_twilio} error-red")
                print(f"[verify][twilio][{canal_twilio}] error: {e}", flush=True)
        if not via:
            raise HTTPException(502, f"No se pudo enviar el código al teléfono [{'; '.join(errores)}]. Revisa el número e intenta de nuevo.")
        print(f"[verify] código enviado a {dest} vía {via}", flush=True)
        return {"ok": True, "channel": "phone", "via": via}

    raise HTTPException(400, "channel debe ser 'phone' o 'email'")


@app.post("/api/verify/check")
async def verify_check(payload: dict = Body(...)):
    """Valida el código. Si es correcto devuelve un token que /api/publish exige."""
    import requests as _req
    channel = (payload.get("channel") or "").lower().strip()
    codigo = "".join(ch for ch in str(payload.get("code") or "") if ch.isdigit())[:10]
    if len(codigo) < 4:
        raise HTTPException(400, "Código inválido")

    if channel == "email":
        email = (payload.get("destination") or "").strip().lower()[:120]
        key = "email:" + email
        with _VERIFY_LOCK:
            reg = _VERIFY_CODES.get(key)
            if not reg or _time.time() > reg["expires"]:
                raise HTTPException(410, "El código venció o no existe. Pide uno nuevo.")
            if reg["attempts"] >= 5:
                _VERIFY_CODES.pop(key, None)
                raise HTTPException(429, "Demasiados intentos. Pide un código nuevo.")
            reg["attempts"] += 1
            ok = _hmac.compare_digest(reg["hash"], _hashlib.sha256((codigo + email).encode()).hexdigest())
            if ok:
                _VERIFY_CODES.pop(key, None)
        if not ok:
            raise HTTPException(400, "Código incorrecto")
        return {"ok": True, "token": _sign_verified(key)}

    if channel == "phone":
        cfg = _twilio_cfg()
        if not cfg:
            raise HTTPException(503, "Verificación de teléfono no configurada")
        sid, tok, vsid = cfg
        dest = _norm_phone_e164(payload.get("destination"))
        try:
            r = _req.post(
                f"https://verify.twilio.com/v2/Services/{vsid}/VerificationCheck",
                auth=(sid, tok),
                data={"To": dest, "Code": codigo},
                timeout=15,
            )
        except Exception as e:
            raise HTTPException(502, f"Error consultando Twilio: {e}")
        if r.status_code == 404:
            raise HTTPException(410, "El código venció. Pide uno nuevo.")
        data = r.json() if r.ok else {}
        if data.get("status") == "approved":
            return {"ok": True, "token": _sign_verified("phone:" + dest)}
        raise HTTPException(400, "Código incorrecto")

    raise HTTPException(400, "channel debe ser 'phone' o 'email'")


# ─── Hire request (contratar servicio de grabación profesional) ──────────
# Cuando el vendedor elige "Contratar grabación" en el paso 2 del wizard,
# esto guarda el pedido en Supabase (tabla `hire_requests`) y — si tenemos
# SMTP configurado — dispara un mail al equipo (Foco). Sin SMTP igual guarda
# la fila para que Vale/Foco lo vean en el dashboard.
@app.post("/api/hire-request")
async def hire_request(payload: dict = Body(...)):
    """Guarda una solicitud de grabación profesional + notifica por email."""
    import requests, uuid as _uuid
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")

    name = (payload.get("name") or "").strip()[:120]
    wa_raw = (payload.get("wa") or "").strip()[:30]
    wa = "".join(ch for ch in wa_raw if ch.isdigit())
    email = (payload.get("email") or "").strip().lower()[:120]
    loc = (payload.get("loc") or "").strip()[:300]
    when = (payload.get("when") or "").strip()[:200]
    notes = (payload.get("notes") or "").strip()[:800]
    property_data = payload.get("property") or {}

    # Validación mínima
    if not name or not wa or not email or not loc or not when:
        raise HTTPException(400, "Faltan campos: nombre, WhatsApp, email, dirección o fecha")

    new_id = str(_uuid.uuid4())

    # Guardar en Supabase (tabla `hire_requests` — Vale debe crearla con el SQL de abajo)
    if supabase_url and supabase_key:
        try:
            row = {
                "id": new_id,
                "name": name, "wa": wa, "email": email,
                "loc": loc, "preferred_time": when,
                "notes": notes,
                "property_data": property_data,
                "status": "new",
            }
            r = requests.post(
                f"{supabase_url}/rest/v1/hire_requests",
                headers={
                    "apikey": supabase_key,
                    "Authorization": f"Bearer {supabase_key}",
                    "Content-Type": "application/json",
                    "Prefer": "return=representation",
                },
                json=row, timeout=10,
            )
            print(f"[hire] insert status={r.status_code} body={r.text[:300]}", flush=True)
            # No fallamos si Supabase rechaza — igual mandamos el mail (fallback)
        except Exception as e:
            print(f"[hire] insert error: {e}", flush=True)

    # Enviar email al equipo (Foco). SMTP se configura por env vars.
    smtp_host = os.environ.get("SMTP_HOST", "")
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    to_email = os.environ.get("HIRE_NOTIFY_EMAIL", "foco@mktandgrowth.com")
    email_sent = False

    if smtp_host and smtp_user and smtp_pass:
        try:
            import smtplib
            from email.mime.text import MIMEText
            from email.mime.multipart import MIMEMultipart

            subject = f"[C2C] Nueva solicitud de grabación — {name}"
            body_html = f"""
            <html><body style="font-family: Arial, sans-serif; color: #222;">
              <h2 style="color: #A6601C;">📸 Nueva solicitud de grabación C2C</h2>
              <table style="border-collapse: collapse; width: 100%; max-width: 600px;">
                <tr><td style="padding: 8px; font-weight: bold; width: 130px;">Nombre:</td><td style="padding: 8px;">{name}</td></tr>
                <tr><td style="padding: 8px; font-weight: bold;">WhatsApp:</td><td style="padding: 8px;"><a href="https://wa.me/{wa}">+{wa}</a></td></tr>
                <tr><td style="padding: 8px; font-weight: bold;">Email:</td><td style="padding: 8px;">{email}</td></tr>
                <tr><td style="padding: 8px; font-weight: bold;">Dirección:</td><td style="padding: 8px;">{loc}</td></tr>
                <tr><td style="padding: 8px; font-weight: bold;">Cuándo:</td><td style="padding: 8px;">{when}</td></tr>
                {"<tr><td style='padding:8px; font-weight:bold;'>Notas:</td><td style='padding:8px;'>"+notes+"</td></tr>" if notes else ""}
              </table>
              {"<h3 style='margin-top:20px;'>Datos de la propiedad</h3><pre style='background:#f5f5f5; padding:10px; border-radius:6px;'>"+str(property_data)+"</pre>" if property_data else ""}
              <p style="margin-top: 20px; color: #888; font-size: 12px;">ID: {new_id}</p>
            </body></html>
            """
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = smtp_user
            msg["To"] = to_email
            msg["Reply-To"] = email
            msg.attach(MIMEText(body_html, "html"))

            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as s:
                s.starttls()
                s.login(smtp_user, smtp_pass)
                s.sendmail(smtp_user, [to_email], msg.as_string())
            email_sent = True
            print(f"[hire] email enviado a {to_email}", flush=True)
        except Exception as e:
            print(f"[hire] error enviando email: {e}", flush=True)

    return {"ok": True, "id": new_id, "email_sent": email_sent}


# ─── Lead capture (marketing: "Tasa tu propiedad gratis") ─────────────────
# Guarda un lead en la tabla `leads` de Supabase. Usado por el shell C2C
# cuando alguien clickea la tarjeta "Tasa tu propiedad gratis" en el home.
# El lead deja email + WA antes de entrar al tasador → estrategia de MKT.
@app.post("/api/lead/capture")
async def lead_capture(payload: dict = Body(...)):
    """Guarda un lead en la tabla `leads` de Supabase."""
    import requests, uuid as _uuid
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not supabase_url or not supabase_key:
        raise HTTPException(500, "Supabase no configurada")

    email = (payload.get("email") or "").strip().lower()[:120]
    wa_raw = (payload.get("wa") or payload.get("phone") or "").strip()[:30]
    wa = "".join(ch for ch in wa_raw if ch.isdigit())
    source = (payload.get("source") or "unknown").strip()[:80]
    intent = (payload.get("intent") or "").strip()[:40]
    metadata = payload.get("metadata") or {}

    # Validación básica
    if not email or "@" not in email:
        raise HTTPException(400, "Email inválido")
    if not wa or len(wa) < 8:
        raise HTTPException(400, "WhatsApp inválido")

    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Content-Type": "application/json",
    }

    new_id = str(_uuid.uuid4())
    row = {
        "id": new_id,
        "email": email,
        "wa": wa,
        "source": source,
        "intent": intent,
        "metadata": metadata if isinstance(metadata, dict) else {},
    }
    try:
        r = requests.post(
            f"{supabase_url}/rest/v1/leads",
            headers={**headers, "Prefer": "return=representation"},
            json=row,
            timeout=10,
        )
        print(f"[lead/capture] status={r.status_code} body={r.text[:300]}", flush=True)
        if r.status_code not in (200, 201):
            raise HTTPException(500, f"Supabase rechazó el insert ({r.status_code}): {r.text[:300]}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Error contactando Supabase: {e}")

    return {"ok": True, "id": new_id, "email": email, "wa": wa, "source": source}


# ─── Buyer / signup profile upsert ─────────────────────────────────────────
# Endpoint minimal para crear/encontrar un profile a partir del WA + nombre.
# Usado por properties-app cuando un comprador quiere "crear cuenta" (nombre + WA + código skippable).
@app.post("/api/profile/upsert")
async def profile_upsert(payload: dict = Body(...)):
    """Upsert profile por WhatsApp. Retorna owner_id (para guardar como guestOwnerId en el cliente)."""
    import requests, uuid as _uuid
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    supabase_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not supabase_url or not supabase_key:
        raise HTTPException(500, "Supabase no configurada")

    def _norm_wa(v):
        if not v: return ""
        return "".join(ch for ch in str(v) if ch.isdigit())

    wa_raw = (payload.get("wa") or payload.get("phone") or "").strip()[:30]
    wa_norm = _norm_wa(wa_raw)
    name = (payload.get("name") or "").strip()[:80] or "Usuario"
    # code es opcional / skippable por ahora — cuando activemos SMS lo validamos acá
    code = (payload.get("code") or "").strip()[:10]

    if not wa_norm:
        raise HTTPException(400, "Falta el número de WhatsApp")

    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Content-Type": "application/json",
    }

    owner_id = None
    debug = {"wa_norm": wa_norm, "name": name, "found": None, "created": None, "error": None, "code_provided": bool(code)}

    try:
        # Buscar
        r_find = requests.get(
            f"{supabase_url}/rest/v1/profiles?wa=eq.{wa_norm}&select=id,name&limit=1",
            headers=headers, timeout=10,
        )
        found = r_find.json() if r_find.ok else []
        if found and len(found) > 0:
            owner_id = found[0].get("id")
            debug["found"] = owner_id
            # Actualizar nombre si vino distinto (silencioso)
            try:
                requests.patch(
                    f"{supabase_url}/rest/v1/profiles?id=eq.{owner_id}",
                    headers=headers, json={"name": name}, timeout=8,
                )
            except Exception:
                pass
        else:
            new_id = str(_uuid.uuid4())
            r_new = requests.post(
                f"{supabase_url}/rest/v1/profiles",
                headers={**headers, "Prefer": "return=representation"},
                json={"id": new_id, "wa": wa_norm, "name": name, "verified": False},
                timeout=10,
            )
            if r_new.ok:
                created = r_new.json()
                if isinstance(created, list) and created:
                    owner_id = created[0].get("id")
                elif isinstance(created, dict):
                    owner_id = created.get("id")
                else:
                    owner_id = new_id
                debug["created"] = owner_id
            else:
                debug["error"] = f"HTTP {r_new.status_code}: {r_new.text[:200]}"
                raise HTTPException(500, f"No se pudo crear el profile: {r_new.text[:200]}")
    except HTTPException:
        raise
    except Exception as e:
        debug["error"] = str(e)
        raise HTTPException(502, f"Error contactando Supabase: {e}")

    return {"ok": True, "owner_id": owner_id, "name": name, "wa": wa_norm, "_debug": debug}


@app.get("/api/voices")
async def voices():
    return {"voices": list_voices()}


@app.get("/api/music-presets")
async def music_presets():
    """Lista de presets de música sintetizada disponibles."""
    return {
        "presets": [
            {"key": k, "label": v["label"], "description": v["description"]}
            for k, v in MUSIC_PRESETS.items()
        ]
    }


@app.get("/api/cinematic-filters")
async def cinematic_filters():
    """Lista de filtros cinematográficos profesionales disponibles."""
    from editor import CINEMATIC_FILTERS
    return {
        "filters": [
            {"key": k, "label": v["label"], "description": v["description"]}
            for k, v in CINEMATIC_FILTERS.items()
        ]
    }


@app.get("/api/music-preview/{preset_key}")
async def music_preview(preset_key: str):
    """Sirve un preview del preset. Intenta primero el mp3 real (Mixkit);
    si la CDN bloquea (403 hotlinking) o falla, genera un AAC sintetizado
    como fallback para que la app siga funcionando."""
    from editor import download_music_track, synth_music_preset, MUSIC_PRESETS as _MP
    if preset_key not in _MP:
        raise HTTPException(404, f"Preset '{preset_key}' no encontrado")

    # 1) Intentar mp3 real (rápido si está cacheado)
    ok, result = download_music_track(preset_key)
    if ok:
        return FileResponse(result, media_type="audio/mpeg",
                            headers={"Cache-Control": "public, max-age=86400",
                                     "Access-Control-Allow-Origin": "*"})

    # 2) Fallback: sintetizar un AAC de 8s
    print(f"[music-preview] mp3 falló ({result}), usando synth fallback", flush=True)
    preview_dir = OUTPUT_DIR / "music_previews"
    preview_dir.mkdir(exist_ok=True)
    preview_path = preview_dir / f"{preset_key}.aac"
    if not preview_path.exists() or preview_path.stat().st_size < 100:
        if preview_path.exists():
            preview_path.unlink()
        ok2, err = synth_music_preset(preset_key, str(preview_path), 8.0)
        if not ok2 or not preview_path.exists():
            raise HTTPException(500, f"Preview falló: {err[:300]}")
    return FileResponse(str(preview_path), media_type="audio/aac",
                        headers={"Cache-Control": "public, max-age=3600",
                                 "Access-Control-Allow-Origin": "*"})


# ──────────────────────────────────────────────────────────────────────
#  RUNWAY AI — Video-to-video regeneration por toma
# ──────────────────────────────────────────────────────────────────────

@app.get("/api/runway/presets")
async def runway_presets():
    """Lista de presets de estilo rápido para Runway.
    Devuelve el prompt CORTO en español (lo que se muestra al usuario).
    El prompt LARGO en inglés se mantiene server-side y se usa al llamar a Runway."""
    return {
        "presets": [
            {
                "key": k,
                "label": v["label"],
                "description": v.get("description", ""),
                "prompt": v.get("prompt_es") or v.get("prompt", ""),
            }
            for k, v in RUNWAY_PRESETS.items()
        ],
        "available": bool(os.environ.get("RUNWAY_API_KEY", "").strip()),
    }


# In-memory store of Runway tasks
RUNWAY_TASKS: dict[str, dict] = {}
RUNWAY_LOCK = threading.Lock()


def set_runway_task(task_id: str, **updates):
    with RUNWAY_LOCK:
        if task_id in RUNWAY_TASKS:
            RUNWAY_TASKS[task_id].update(updates)
            RUNWAY_TASKS[task_id]["updated"] = datetime.utcnow().isoformat()


@app.post("/api/runway/enhance-clip")
async def runway_enhance_clip(
    clip: UploadFile = File(...),
    prompt: str = Form(...),
    model: str = Form("gen3a_turbo"),
    duration: int = Form(5),
    target_duration: Optional[float] = Form(None),
    preset_key: Optional[str] = Form(None),
    preset_keys: Optional[str] = Form(None),  # CSV de múltiples presets
):
    """Inicia una tarea de regeneración con Runway.
    - preset_keys (CSV): si vienen varios presets, COMBINA sus prompt_core en uno.
    - preset_key (single): si solo viene uno y el prompt no fue editado, expande a prompt_full.
    - Si el usuario editó el prompt, se manda tal cual.
    """
    if not os.environ.get("RUNWAY_API_KEY", "").strip():
        raise HTTPException(503, "RUNWAY_API_KEY no configurada en el server")
    if not prompt.strip():
        raise HTTPException(400, "Prompt vacío")
    # Runway Gen-3 Turbo SOLO acepta 5 o 10 segundos
    if duration not in (5, 10):
        duration = 5 if duration <= 7 else 10

    # Parse multiple preset keys (CSV → list)
    keys_list = []
    if preset_keys:
        keys_list = [k.strip() for k in preset_keys.split(",") if k.strip() in RUNWAY_PRESETS]
    elif preset_key and preset_key in RUNWAY_PRESETS:
        keys_list = [preset_key]

    effective_prompt = prompt
    if keys_list:
        # Si hay 2+ presets activos: combinar sus prompt_core
        if len(keys_list) >= 2:
            combined = combine_preset_prompts(keys_list)
            if combined:
                effective_prompt = combined
        else:
            # Solo un preset: si el usuario no editó el prompt_es, expandir a prompt_full
            preset = RUNWAY_PRESETS[keys_list[0]]
            prompt_es = (preset.get("prompt_es") or "").strip()
            prompt_full = (preset.get("prompt_full") or preset.get("prompt") or "").strip()
            norm_user = " ".join(prompt.split())
            norm_preset_es = " ".join(prompt_es.split())
            if norm_user == norm_preset_es and prompt_full:
                effective_prompt = prompt_full

    task_id = uuid.uuid4().hex[:12]
    upload_dir = UPLOAD_DIR / f"runway_{task_id}"
    upload_dir.mkdir(parents=True, exist_ok=True)

    # Save uploaded clip
    ext = Path(clip.filename or "").suffix or ".mp4"
    clip_path = upload_dir / f"input{ext}"
    with open(clip_path, "wb") as f:
        shutil.copyfileobj(clip.file, f)

    output_path = OUTPUT_DIR / f"runway_{task_id}.mp4"
    work_dir = WORK_DIR / f"runway_{task_id}"

    task = {
        "id": task_id,
        "status": "pending",
        "created": datetime.utcnow().isoformat(),
        "prompt": prompt,
        "effective_prompt": effective_prompt,  # lo que realmente se manda a Runway
        "preset_key": preset_key,
        "model": model,
        "duration": duration,
        "target_duration": target_duration,
        "input_path": str(clip_path),
        "output_path": str(output_path),
        "work_dir": str(work_dir),
        "cost_usd": estimate_cost_usd(duration, model),
        "error": None,
    }
    with RUNWAY_LOCK:
        RUNWAY_TASKS[task_id] = task

    threading.Thread(
        target=_runway_process,
        args=(task_id, str(clip_path), effective_prompt, str(output_path),
              str(work_dir), model, duration, target_duration),
        daemon=True,
    ).start()

    return {
        "task_id": task_id,
        "status": "pending",
        "cost_estimate_usd": task["cost_usd"],
        "expected_wait_seconds": 60 if model == "gen3a_turbo" else 120,
    }


def _runway_process(task_id, input_path, prompt, output_path,
                     work_dir, model, duration, target_duration=None):
    set_runway_task(task_id, status="processing")
    try:
        ok, err = enhance_clip_with_runway(
            input_video=input_path,
            prompt=prompt,
            output_video=output_path,
            work_dir=work_dir,
            model=model,
            duration=duration,
            target_duration=target_duration,
        )
        if ok:
            set_runway_task(task_id, status="done")
        else:
            set_runway_task(task_id, status="error", error=err)
    except Exception as e:
        set_runway_task(task_id, status="error", error=f"unexpected: {str(e)[:300]}")


@app.get("/api/runway/tasks/{task_id}")
async def runway_task_status(task_id: str):
    with RUNWAY_LOCK:
        task = RUNWAY_TASKS.get(task_id)
    if not task:
        raise HTTPException(404, "Runway task not found")
    return {
        "id": task["id"],
        "status": task["status"],
        "created": task["created"],
        "updated": task.get("updated"),
        "prompt": task["prompt"],
        "model": task["model"],
        "duration": task["duration"],
        "cost_usd": task["cost_usd"],
        "error": task.get("error"),
        "download_url": f"/api/runway/tasks/{task_id}/download" if task["status"] == "done" else None,
    }


@app.get("/api/runway/tasks/{task_id}/download")
async def runway_task_download(task_id: str):
    with RUNWAY_LOCK:
        task = RUNWAY_TASKS.get(task_id)
    if not task:
        raise HTTPException(404, "Runway task not found")
    if task["status"] != "done":
        raise HTTPException(409, f"Task not done (status={task['status']})")
    path = task["output_path"]
    if not Path(path).exists():
        raise HTTPException(500, "Output file missing")
    return FileResponse(path, media_type="video/mp4",
                        filename=f"runway_{task_id}.mp4")


@app.post("/api/jobs")
async def create_job(
    sections: str = Form(...),
    cta_data: str = Form(...),
    clips: list[UploadFile] = File(...),
    logo: Optional[UploadFile] = File(None),
    music: Optional[UploadFile] = File(None),
    music_preset: str = Form("cinematic_view"),
    voice_audio: Optional[UploadFile] = File(None),
    voice_key: Optional[str] = Form(None),
    generate_voice: bool = Form(False),
    enhance_ai: str = Form("false"),
    cinematic_filter: str = Form(""),
    auto_subtitles: str = Form("false"),
    voice_segments_json: str = Form(""),  # transcripción pre-corregida por usuario
):
    """
    Create a new editing job with section-based structure.

    Multipart form:
      - sections: JSON string. Array of {name, clips: [{file_index, trim_start, trim_duration, headline, subline, speed}]}
                  file_index refers to the index in the `clips` array (0-based)
      - cta_data: JSON string {info, precio, tagline}
      - clips: list of MP4 files (all videos for all sections, in order)
      - logo: optional PNG/JPG of corredor logo
      - music: optional MP3
      - voice_audio: optional MP3 voiceover
      - voice_key: optional ElevenLabs voice ID
      - generate_voice: bool, generate voice from cta_data via ElevenLabs
    """
    try:
        sections_data = json.loads(sections)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"Invalid sections JSON: {e}")
    try:
        cta = json.loads(cta_data)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"Invalid cta_data JSON: {e}")

    job_id = uuid.uuid4().hex[:12]
    job_upload = UPLOAD_DIR / job_id
    job_upload.mkdir(parents=True, exist_ok=True)

    # Save clips (preserve order — important for file_index lookup)
    clip_paths = []
    for i, c in enumerate(clips):
        ext = Path(c.filename or "").suffix or ".mp4"
        path = job_upload / f"clip_{i:03d}{ext}"
        with open(path, "wb") as f:
            shutil.copyfileobj(c.file, f)
        clip_paths.append(str(path))

    # Modo "Tengo solo fotos": validar las fotos acá (rápido). La conversión
    # foto → clip se hace en el thread del job (puede tardar ~2-4 s por foto).
    from photos import is_image_file, photo_is_vertical
    photo_indexes = [i for i, pth in enumerate(clip_paths) if is_image_file(pth)]
    if photo_indexes:
        if len(photo_indexes) > 20:
            shutil.rmtree(job_upload, ignore_errors=True)
            raise HTTPException(400, "Máximo 20 fotos por reel.")
        for i in photo_indexes:
            if os.path.getsize(clip_paths[i]) > 15 * 1024 * 1024:
                shutil.rmtree(job_upload, ignore_errors=True)
                raise HTTPException(400, f"La foto {i + 1} pesa más de 15 MB.")
        # C2C exige fotos en horizontal. El navegador ya las filtra al elegirlas;
        # esto es el respaldo para las que el navegador no pudo leer (ej. HEIC en
        # Chrome) y para llamadas directas a la API.
        for i in photo_indexes:
            if photo_is_vertical(clip_paths[i]):
                shutil.rmtree(job_upload, ignore_errors=True)
                raise HTTPException(400, f"La foto {i + 1} está en vertical. Gira el teléfono y sácala en horizontal.")

    # Save logo (optional)
    logo_path = None
    if logo:
        ext = Path(logo.filename or "").suffix or ".png"
        logo_path = job_upload / f"logo{ext}"
        with open(logo_path, "wb") as f:
            shutil.copyfileobj(logo.file, f)
        logo_path = str(logo_path)

    # Save music (optional)
    music_path = None
    if music:
        ext = Path(music.filename or "").suffix or ".mp3"
        music_path = job_upload / f"music{ext}"
        with open(music_path, "wb") as f:
            shutil.copyfileobj(music.file, f)
        music_path = str(music_path)

    # Save voice audio (optional)
    voice_audio_path = None
    if voice_audio:
        ext = Path(voice_audio.filename or "").suffix or ".mp3"
        voice_audio_path = job_upload / f"voice{ext}"
        with open(voice_audio_path, "wb") as f:
            shutil.copyfileobj(voice_audio.file, f)
        voice_audio_path = str(voice_audio_path)

    # Resolve file_index → input_path in each section's clips
    resolved_sections = _resolve_sections(sections_data, clip_paths)
    if isinstance(resolved_sections, dict) and "error" in resolved_sections:
        raise HTTPException(400, resolved_sections["error"])

    output_path = OUTPUT_DIR / f"reel_{job_id}.mp4"
    work_dir = WORK_DIR / job_id

    enhance_flag = (enhance_ai or "").strip().lower() in ("true", "1", "yes", "on")
    auto_subs_flag = (auto_subtitles or "").strip().lower() in ("true", "1", "yes", "on")

    # Parsear voice_segments_json (transcripción pre-corregida por el user)
    pre_segments = None
    if voice_segments_json:
        try:
            pre_segments = json.loads(voice_segments_json)
            if not isinstance(pre_segments, list):
                pre_segments = None
        except Exception:
            pre_segments = None

    job = {
        "id": job_id,
        "status": "pending",
        "created": datetime.utcnow().isoformat(),
        "sections": resolved_sections,
        "cta_data": cta,
        "clip_paths": clip_paths,
        "logo_path": logo_path,
        "voice_key": voice_key,
        "voice_audio_path": voice_audio_path,
        "voice_pre_segments": pre_segments,
        "music_path": music_path,
        "music_preset": music_preset,
        "enhance_ai": enhance_flag,
        "cinematic_filter": cinematic_filter or "",
        "auto_subtitles": auto_subs_flag,
        "output_path": str(output_path),
        "work_dir": str(work_dir),
        "log": [],
        "error": None,
    }
    with JOBS_LOCK:
        JOBS[job_id] = job

    threading.Thread(
        target=_process_job_with_photos if photo_indexes else process_job,
        args=(job_id, resolved_sections, cta, str(work_dir),
              voice_audio_path, music_path, music_preset, logo_path,
              enhance_flag, auto_subs_flag, str(output_path),
              voice_key, generate_voice, cinematic_filter or "",
              pre_segments),
        daemon=True,
    ).start()

    return {"job_id": job_id, "status": "pending"}


def _process_job_with_photos(job_id, sections, *rest):
    """Convierte las fotos del job en clips MP4 y después corre process_job normal.
    Actualiza job["clip_paths"] para que /reprocess reutilice los clips ya convertidos."""
    from photos import convert_photos_in_place
    set_job(job_id, status="processing")
    with JOBS_LOCK:
        clip_paths = list(JOBS[job_id]["clip_paths"])
    original = list(clip_paths)
    # Duración que necesita cada foto = el recorte más largo pedido para ella
    durations: dict[int, float] = {}
    index_by_path = {pth: i for i, pth in enumerate(original)}
    for sec in sections:
        for c in sec.get("clips", []):
            i = index_by_path.get(c.get("input_path"))
            if i is not None:
                need = float(c.get("trim_start", 0) or 0) + float(c.get("trim_duration", 3) or 3) / max(0.1, float(c.get("speed", 1) or 1))
                durations[i] = max(durations.get(i, 0.0), need)
    try:
        ok, err = convert_photos_in_place(clip_paths, durations)
    except Exception as e:
        ok, err = False, f"error inesperado convirtiendo fotos: {str(e)[:300]}"
    if not ok:
        set_job(job_id, status="error", error=err)
        return
    remap = dict(zip(original, clip_paths))
    for sec in sections:
        for c in sec.get("clips", []):
            c["input_path"] = remap.get(c.get("input_path"), c.get("input_path"))
    set_job(job_id, clip_paths=clip_paths, sections=sections)
    process_job(job_id, sections, *rest)


def _resolve_sections(sections_data, clip_paths):
    """Replace file_index in each clip with actual input_path."""
    resolved = []
    for section in sections_data:
        s = {"name": section.get("name", "custom"), "clips": []}
        for c in section.get("clips", []):
            idx = c.get("file_index")
            if idx is None or idx < 0 or idx >= len(clip_paths):
                return {"error": f"Invalid file_index {idx} in section {section.get('name')}"}
            s["clips"].append({
                "input_path": clip_paths[idx],
                "trim_start": c.get("trim_start", 0),
                "trim_duration": c.get("trim_duration", 3),
                "headline": c.get("headline", ""),
                "subline": c.get("subline", ""),
                "speed": c.get("speed", 1.0),
            })
        resolved.append(s)
    return resolved


def process_job(job_id, sections, cta_data, work_dir,
                voice_audio_path, music_path, music_preset, logo_path,
                enhance_ai, auto_subtitles, output_path,
                voice_key, generate_voice, cinematic_filter="",
                pre_segments=None):
    set_job(job_id, status="processing")

    # If user wants ElevenLabs voice generation
    if not voice_audio_path and generate_voice and voice_key:
        # Build minimal property dict for script generation
        script_data = {
            "comuna": cta_data.get("info", ""),
            "precio_uf": cta_data.get("precio", ""),
            "diferenciador": cta_data.get("tagline", ""),
        }
        script = build_voiceover_script(script_data)
        gen_path = Path(work_dir) / "voiceover.mp3"
        gen_path.parent.mkdir(parents=True, exist_ok=True)
        ok, err = generate_voiceover(script, voice_key, str(gen_path))
        if not ok:
            set_job(job_id, status="error", error=f"voiceover gen: {err}")
            return
        voice_audio_path = str(gen_path)
        set_job(job_id, voice_audio_path=voice_audio_path)

    result = build_reel(
        sections=sections,
        cta_data=cta_data,
        work_dir=work_dir,
        voice_audio_path=voice_audio_path,
        music_path=music_path,
        music_preset=music_preset,
        logo_path=logo_path,
        enhance_ai=enhance_ai,
        cinematic_filter=cinematic_filter,
        auto_subtitles=auto_subtitles,
        voice_pre_segments=pre_segments,
        output_path=output_path,
    )

    if result.get("success"):
        set_job(job_id, status="done", log=result.get("log", []),
                duration=result.get("duration"))
    else:
        set_job(job_id, status="error", error=result.get("error", "unknown"),
                log=result.get("log", []))


@app.post("/api/jobs/{job_id}/reprocess")
async def reprocess_job(
    job_id: str,
    sections: str = Form(...),
    cta_data: str = Form(...),
    music_preset: Optional[str] = Form(None),
    enhance_ai: Optional[str] = Form(None),
    cinematic_filter: Optional[str] = Form(None),
    auto_subtitles: Optional[str] = Form(None),
    voice_segments_json: Optional[str] = Form(None),
    voice_audio: Optional[UploadFile] = File(None),
    music: Optional[UploadFile] = File(None),
):
    """Re-process an existing job with new sections/cta_data (re-edit feature).
    Reuses the original clips, logo, music, voice. Only re-applies trim/text/CTA.
    Optionally change music_preset."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")

    try:
        sections_data = json.loads(sections)
        cta = json.loads(cta_data)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"Invalid JSON: {e}")

    resolved = _resolve_sections(sections_data, job["clip_paths"])
    if isinstance(resolved, dict) and "error" in resolved:
        raise HTTPException(400, resolved["error"])

    # New work dir for the reprocess (avoid stale intermediates)
    new_work = WORK_DIR / f"{job_id}_v{uuid.uuid4().hex[:4]}"
    new_output = OUTPUT_DIR / f"reel_{job_id}_{new_work.name.split('_v')[-1]}.mp4"

    effective_preset = music_preset or job.get("music_preset", "cinematic_view")
    effective_enhance = (
        (enhance_ai or "").strip().lower() in ("true", "1", "yes", "on")
        if enhance_ai is not None
        else bool(job.get("enhance_ai", False))
    )
    effective_subs = (
        (auto_subtitles or "").strip().lower() in ("true", "1", "yes", "on")
        if auto_subtitles is not None
        else bool(job.get("auto_subtitles", False))
    )

    # Si llega un voice_audio nuevo, guardarlo y reemplazar
    effective_voice_path = job.get("voice_audio_path")
    if voice_audio is not None:
        upload_dir = UPLOAD_DIR / job_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        ext = Path(voice_audio.filename or "").suffix or ".mp3"
        new_voice_path = upload_dir / f"voice_v{uuid.uuid4().hex[:4]}{ext}"
        with open(new_voice_path, "wb") as f:
            shutil.copyfileobj(voice_audio.file, f)
        effective_voice_path = str(new_voice_path)

    # Si llega música nueva, igual
    effective_music_path = job.get("music_path")
    if music is not None:
        upload_dir = UPLOAD_DIR / job_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        ext = Path(music.filename or "").suffix or ".mp3"
        new_music_path = upload_dir / f"music_v{uuid.uuid4().hex[:4]}{ext}"
        with open(new_music_path, "wb") as f:
            shutil.copyfileobj(music.file, f)
        effective_music_path = str(new_music_path)

    # Parsear voice_segments_json — transcripción editada por el usuario
    effective_pre_segments = job.get("voice_pre_segments")  # default: del job original
    if voice_segments_json:
        try:
            parsed = json.loads(voice_segments_json)
            if isinstance(parsed, list) and parsed:
                effective_pre_segments = parsed
        except Exception:
            pass

    effective_cinematic = (
        cinematic_filter if cinematic_filter is not None
        else job.get("cinematic_filter", "")
    )

    set_job(job_id, status="processing", sections=resolved, cta_data=cta,
            output_path=str(new_output), work_dir=str(new_work),
            music_preset=effective_preset, enhance_ai=effective_enhance,
            cinematic_filter=effective_cinematic,
            auto_subtitles=effective_subs,
            voice_audio_path=effective_voice_path,
            voice_pre_segments=effective_pre_segments,
            music_path=effective_music_path,
            log=[], error=None)

    threading.Thread(
        target=process_job,
        args=(job_id, resolved, cta, str(new_work),
              effective_voice_path, effective_music_path,
              effective_preset, job.get("logo_path"),
              effective_enhance, effective_subs,
              str(new_output), None, False,
              effective_cinematic or "",
              effective_pre_segments),
        daemon=True,
    ).start()

    return {"job_id": job_id, "status": "pending"}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    output_filename = None
    if job["status"] == "done":
        op = job.get("output_path", "")
        if op:
            output_filename = Path(op).name
    return {
        "id": job["id"],
        "status": job["status"],
        "created": job["created"],
        "updated": job.get("updated"),
        "log": job.get("log", []),
        "error": job.get("error"),
        "duration": job.get("duration"),
        "sections": job.get("sections"),
        "cta_data": job.get("cta_data"),
        "download_url": f"/api/jobs/{job_id}/download" if job["status"] == "done" else None,
        # URL persistente al archivo específico (para versionado / "volver al anterior")
        "output_filename": output_filename,
        "file_url": f"/api/files/{output_filename}" if output_filename else None,
    }


@app.get("/api/jobs/{job_id}/download")
async def download(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["status"] != "done":
        raise HTTPException(409, f"Job not done (status={job['status']})")
    path = job["output_path"]
    if not Path(path).exists():
        raise HTTPException(500, "Output file missing")
    return FileResponse(path, media_type="video/mp4",
                        filename=f"greatdeal_reel_{job_id}.mp4")


@app.get("/api/files/{filename}")
async def download_file_by_name(filename: str):
    """Sirve un archivo MP4 por su nombre exacto. Usado para acceder a
    versiones anteriores de reels (cuando reprocess genera un archivo nuevo
    y el viejo sigue en disco). Validación: solo nombres simples (sin path)."""
    # Sanity check para prevenir path traversal
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "Invalid filename")
    if not filename.endswith(".mp4"):
        raise HTTPException(400, "Only .mp4 files allowed")
    path = OUTPUT_DIR / filename
    if not path.exists():
        raise HTTPException(404, f"File not found: {filename}")
    return FileResponse(str(path), media_type="video/mp4", filename=filename)


@app.get("/api/jobs/{job_id}/subtitles")
async def get_job_subtitles(job_id: str):
    """Devuelve los segments transcritos por Whisper para edición.
    Si el job no está en memoria (restart de Render), buscamos por path en disk."""
    import json as _json
    job = JOBS.get(job_id)
    if job:
        work_dir = Path(job.get("work_dir", ""))
    else:
        # Fallback: buscar work_dir por convención
        work_dir = WORK_DIR / job_id
    segs_path = work_dir / "subs_segments.json"
    if not segs_path.exists():
        return {"segments": [], "available": False,
                "reason": "no-segments-file",
                "hint": "Regenera el reel con voz para tener subs editables"}
    try:
        segments = _json.loads(segs_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(500, f"No pude leer subs: {e}")
    return {"segments": segments, "available": True}


@app.post("/api/jobs/{job_id}/subtitles")
async def reapply_job_subtitles(job_id: str, payload: dict = Body(...)):
    """Re-aplica subtítulos con el texto editado.
    payload: {"segments": [{"start": float, "end": float, "text": str}, ...]}
    Usa el video pre-subs guardado en work_dir y reescribe el output del job.
    """
    from subtitles import reapply_edited_subtitles
    job = JOBS.get(job_id)
    segments = payload.get("segments") or []
    if not isinstance(segments, list) or not segments:
        raise HTTPException(400, "Falta lista de segments")

    if job:
        work_dir = Path(job.get("work_dir", ""))
        output_path = Path(job.get("output_path", ""))
    else:
        # Fallback por convención (mismo path que process_job)
        work_dir = WORK_DIR / job_id
        output_path = OUTPUT_DIR / f"reel_{job_id}.mp4"
    pre_subs = work_dir / "_pre_subs.mp4"
    if not pre_subs.exists():
        raise HTTPException(
            409,
            "El video pre-subs no está disponible (regenera el reel primero)."
        )
    if not output_path:
        raise HTTPException(500, "Falta output_path en el job")

    ok, err = reapply_edited_subtitles(
        pre_subs_video=str(pre_subs),
        edited_segments=segments,
        work_dir=str(work_dir),
        output_path=str(output_path),
    )
    if not ok:
        raise HTTPException(500, f"Re-aplicar subs falló: {err[:300]}")

    return {
        "ok": True,
        "download_url": f"/api/jobs/{job_id}/download?v={uuid.uuid4().hex[:6]}",
    }


# ══════════════════════════════════════════════════════════════════════
# IA FEATURES — auto-caption, visión por toma, feedback de calidad
# ══════════════════════════════════════════════════════════════════════

@app.post("/api/generate-caption")
async def generate_caption_endpoint(payload: dict = Body(...)):
    """Genera un caption profesional para Instagram listo para publicar.
    Body: {property: {tipo, comuna, m2, dorms, banos, precio_uf, diferenciador}, description: str}
    """
    from ai_features import generate_instagram_caption
    prop = payload.get("property") or {}
    desc = (payload.get("description") or "").strip()
    if not prop:
        raise HTTPException(400, "Falta property data")
    ok, result = generate_instagram_caption(prop, desc)
    if not ok:
        raise HTTPException(500, f"Caption gen failed: {result[:300]}")
    return {"caption": result}


@app.post("/api/analyze-clip")
async def analyze_clip_endpoint(clip: UploadFile = File(...)):
    """Analiza un clip con GPT-4o Vision: categoriza espacio, sugiere
    título/subtítulo, evalúa calidad y detecta issues.
    Multipart con 'clip' (UploadFile).
    """
    from ai_features import analyze_clip
    task_id = uuid.uuid4().hex[:8]
    work_dir = WORK_DIR / f"analyze_{task_id}"
    work_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(clip.filename or "").suffix or ".mp4"
    clip_path = work_dir / f"input{ext}"
    with open(clip_path, "wb") as f:
        shutil.copyfileobj(clip.file, f)

    ok, result = analyze_clip(str(clip_path), str(work_dir))
    try:
        clip_path.unlink()
        (work_dir / "analyze_frame.jpg").unlink(missing_ok=True)
        work_dir.rmdir()
    except Exception:
        pass

    if not ok:
        raise HTTPException(500, f"Analysis failed: {result}")
    return result


@app.post("/api/analyze-quality")
async def analyze_quality_endpoint(payload: dict = Body(...)):
    """Toma una lista de análisis de clips (output de /api/analyze-clip)
    y genera reporte de calidad global del reel.
    Body: {analyses: [...], property: {...}}
    """
    from ai_features import generate_quality_report
    analyses = payload.get("analyses") or []
    prop = payload.get("property") or {}
    if not isinstance(analyses, list) or not analyses:
        raise HTTPException(400, "Falta lista de analyses")
    ok, report = generate_quality_report(analyses, prop)
    if not ok:
        raise HTTPException(500, f"Report failed: {report.get('error', 'unknown')}")
    return report


@app.post("/api/transcribe-audio")
async def transcribe_audio(audio: UploadFile = File(...)):
    """Transcribe un audio con Whisper y devuelve text + segments con timing.
    Se usa para que Vale revise/corrija la transcripción ANTES de quemarla
    en el video como subtítulos."""
    from subtitles import transcribe_with_whisper
    upload_dir = UPLOAD_DIR / "transcribes"
    upload_dir.mkdir(exist_ok=True)
    ext = Path(audio.filename or "").suffix or ".webm"
    tmp_path = upload_dir / f"desc_{uuid.uuid4().hex[:8]}{ext}"
    with open(tmp_path, "wb") as f:
        shutil.copyfileobj(audio.file, f)
    ok, result = transcribe_with_whisper(str(tmp_path), language="es")
    try:
        tmp_path.unlink()
    except Exception:
        pass
    if not ok:
        raise HTTPException(500, f"Transcribe failed: {result}")
    if not isinstance(result, dict):
        return {"text": "", "segments": []}
    raw_segments = result.get("segments") or []
    # Limpiar segments para serialización (solo lo que nos importa)
    segments = []
    for i, s in enumerate(raw_segments):
        segments.append({
            "id": i,
            "start": float(s.get("start", 0)),
            "end": float(s.get("end", 0)),
            "text": (s.get("text") or "").strip(),
        })
    return {
        "text": result.get("text", ""),
        "segments": segments,
    }


@app.post("/api/generate-voice")
async def generate_voice_standalone(
    script: str = Form(...),
    voice_key: str = Form(...),
):
    """Genera voz con ElevenLabs y devuelve el MP3 directamente.
    El frontend puede usar el blob como un archivo de voz para el reel."""
    if not script.strip():
        raise HTTPException(400, "Script vacío")
    voice_id = uuid.uuid4().hex[:12]
    out_path = OUTPUT_DIR / f"voice_{voice_id}.mp3"
    ok, err = generate_voiceover(script, voice_key, str(out_path))
    if not ok:
        raise HTTPException(500, f"Voice gen failed: {err[:300]}")
    if not out_path.exists():
        raise HTTPException(500, "Audio file not generated")
    return FileResponse(
        str(out_path),
        media_type="audio/mpeg",
        filename=f"voice_{voice_id}.mp3",
        headers={"X-Voice-Id": voice_id},
    )


@app.get("/api/script-preview")
async def script_preview(comuna: str = "", m2: str = "", dorms: str = "",
                          banos: str = "", precio_uf: str = "",
                          diferenciador: str = "", tipo: str = "casa"):
    data = {
        "tipo": tipo, "comuna": comuna, "m2": m2, "dorms": dorms,
        "banos": banos, "precio_uf": precio_uf, "diferenciador": diferenciador,
    }
    return {"script": build_voiceover_script(data)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
