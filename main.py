"""Azure AI Search custom Web API skill. The API process never opens documents."""

import asyncio
import base64
import binascii
import json
import os
import re
import secrets
import signal
import sys
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

MAX_FILE = 200 * 1024 * 1024
MAX_BODY = 268 * 1024 * 1024  # Allow base64 expansion plus Azure JSON fields.
MAX_RECORDS = 8
MAX_RESULT = 500_000
CHUNK_MAX = int(os.getenv("CHUNK_MAX", "2000"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "500"))
TESSDATA = Path(os.getenv("TESSDATA_PREFIX", "/opt/tessdata"))
DOCUMENTS = Path(__file__).with_name("documents.py").resolve()
EXTENSIONS = {
    ".pdf",
    ".docx",
    ".xlsx",
    ".pptx",
    ".csv",
    ".txt",
    ".md",
    ".html",
    ".png",
    ".jpeg",
    ".jpg",
    ".tif",
    ".tiff",
}


class Record(BaseModel):
    recordId: str = Field(min_length=1, max_length=1024)
    data: dict = Field(default_factory=dict)


class Batch(BaseModel):
    values: list[Record] = Field(max_length=MAX_RECORDS)


class RecordError(Exception):
    """Only predefined, document-independent messages may be sent to Azure."""


def validate_config():
    if not (256 <= CHUNK_MAX <= 8192 and 0 <= CHUNK_OVERLAP <= CHUNK_MAX // 2):
        raise RuntimeError("Invalid chunk limits")
    for language in ("deu", "eng"):
        if not (TESSDATA / f"{language}.traineddata").is_file():
            raise RuntimeError("Missing German or English OCR data")


def decode_document(data):
    field = data.pop("file_data", None)
    if isinstance(field, dict):
        field = next(
            (
                field[k]
                for k in ("$content", "data", "content", "base64")
                if isinstance(field.get(k), str)
            ),
            None,
        )
    if not isinstance(field, str) or not field:
        raise RecordError("Missing document content")
    if len(field) > 4 * ((MAX_FILE + 2) // 3):
        raise RecordError("Document exceeds the file limit")
    try:
        raw = base64.b64decode(field, validate=True)
    except ValueError, binascii.Error:
        raise RecordError("Invalid base64 document") from None
    if not raw or len(raw) > MAX_FILE:
        raise RecordError("Invalid document size")
    return raw


def chunks(text):
    """Prefer paragraph and line boundaries. Always advance, even with overlap."""
    start = 0
    result = []
    while start < len(text):
        end = min(start + CHUNK_MAX, len(text))
        if end < len(text):
            for separator in ("\n## ", "\n### ", "\n\n", "\n|", "\n", ". ", " "):
                pos = text.rfind(separator, start + CHUNK_MAX * 3 // 4, end)
                if pos >= 0:
                    end = pos + (1 if separator == ". " else 0)
                    break
        piece = text[start:end].strip()
        if piece:
            result.append({"text": piece})
        if end == len(text):
            break
        start = end - CHUNK_OVERLAP
    return result


async def extract(raw, suffix):
    if suffix not in EXTENSIONS:
        raise RecordError("Unsupported document type")
    # A seekable, anonymous file avoids copying a large PDF through a pipe.
    with tempfile.TemporaryFile() as document:
        document.write(raw)
        document.seek(0)
        return await run_worker(document, suffix)


async def run_worker(document, suffix):
    # Keep the application secret, request fields and user-supplied paths out of the child.
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        str(DOCUMENTS),
        suffix,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "TESSDATA_PREFIX": str(TESSDATA),
            "OMP_THREAD_LIMIT": "1",
        },
        stdin=document,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        output, _ = await proc.communicate()
    finally:
        # A timed-out worker may still have a running Tesseract child.
        if proc.returncode != 0:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
    if proc.returncode:
        reason = {
            2: "Invalid or unsupported document",
            3: "Document exceeds processing limits",
            4: "OCR timed out",
        }.get(proc.returncode, "Document processing failed")
        raise RecordError(reason)
    return output.decode("utf-8")


async def process(batch, deadline):
    result = []
    remaining = MAX_RESULT
    loop = asyncio.get_running_loop()
    for record in batch.values:
        item = {"recordId": record.recordId, "data": {"chunks": []}, "errors": [], "warnings": []}
        try:
            raw = decode_document(record.data)
            name = record.data.get("file_name") or (
                "document.pdf" if raw.startswith(b"%PDF-") else ""
            )
            if not isinstance(name, str) or len(name) > 1024:
                raise RecordError("Missing or invalid filename")
            if loop.time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                text = await extract(raw, Path(name).suffix.lower())
            if len(text) > remaining:
                raise RecordError("Batch exceeds the output limit")
            remaining -= len(text)
            item["data"]["chunks"] = chunks(text)
            if not item["data"]["chunks"]:
                item["warnings"].append({"message": "No text recognized"})
        except RecordError as exc:
            item["errors"].append({"message": str(exc)})
        except TimeoutError:
            item["errors"].append({"message": "Document processing timed out"})
        except OSError, UnicodeError:
            item["errors"].append({"message": "Document processing failed"})
        result.append(item)
    return {"values": result}


@asynccontextmanager
async def lifespan(app):
    key = os.environ.get("WRAPPER_SECRET", "")
    if not re.fullmatch(r"[!-~]{32,256}", key):
        raise RuntimeError(
            "Configure a random WRAPPER_SECRET of 32 to 256 printable ASCII characters"
        )
    validate_config()
    app.state.key = key.encode()
    app.state.available = 2
    yield


app = FastAPI(
    lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
)


@app.get("/health")
async def health():
    return {"status": "ok", "env": os.getenv("ENV", "prod")}


async def read_batch(request: Request):
    # Authenticate before any parsing, including malformed JSON and chunked uploads.
    mime = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if mime != "application/json" or "content-encoding" in request.headers:
        raise HTTPException(415, "Expected uncompressed JSON")
    body = bytearray()
    try:
        async with asyncio.timeout(90):
            async for part in request.stream():
                if len(body) + len(part) > MAX_BODY:
                    raise HTTPException(413, "Request too large")
                body.extend(part)
        return Batch.model_validate_json(body, strict=True)
    except TimeoutError:
        raise HTTPException(408, "Request timed out") from None
    except ValidationError:
        raise HTTPException(422, "Invalid Azure skill request") from None


@app.post("/azure-search/docling")  # Preserve the URL configured in Azure AI Search.
async def skill(request: Request):
    keys = request.headers.getlist("x-api-key")
    if len(keys) != 1 or not secrets.compare_digest(keys[0].encode("latin-1"), app.state.key):
        raise HTTPException(401, "Unauthorized")
    size = request.headers.get("content-length")
    if size and (not size.isdecimal() or len(size) > 10 or int(size) > MAX_BODY):
        raise HTTPException(413, "Request too large")
    # Normal Azure requests can run in pairs. Reserve both slots for large or streamed bodies.
    slots = 1 if size and int(size) <= 24 * 1024**2 else 2
    if slots > app.state.available:
        raise HTTPException(429, "Busy", headers={"Retry-After": "5"})
    app.state.available -= slots
    try:
        deadline = asyncio.get_running_loop().time() + 215
        return await process(await read_batch(request), deadline)
    finally:
        app.state.available += slots


async def batch_files():
    """Explicit local mode. It never starts an HTTP server."""
    validate_config()
    src = Path(os.getenv("INPUT_DIR", "/data/docs/in"))
    dest = Path(os.getenv("OUTPUT_DIR", "/data/docs/out"))
    dest.mkdir(parents=True, exist_ok=True)
    failed = 0
    for path in sorted(src.iterdir()):
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in EXTENSIONS:
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_FILE + 1)
            if not 0 < len(raw) <= MAX_FILE:
                raise RecordError("Invalid document size")
            async with asyncio.timeout(200):
                text = await extract(raw, path.suffix.lower())
            (dest / f"{path.stem}.md").write_text(text, encoding="utf-8")
            (dest / f"{path.stem}.chunks.json").write_text(
                json.dumps(chunks(text), ensure_ascii=False), encoding="utf-8"
            )
        except OSError, RecordError, TimeoutError:
            failed += 1
    return int(bool(failed))


if __name__ == "__main__":
    if sys.argv[1:] == ["--batch"] or os.getenv("ENV") == "dev":
        sys.exit(asyncio.run(batch_files()))
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        workers=1,
        access_log=False,
        proxy_headers=False,
        server_header=False,
        limit_concurrency=24,
    )
