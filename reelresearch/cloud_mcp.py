from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hmac import compare_digest, digest
import json
import os
from pathlib import Path
import re
import sys
from threading import Event, Thread
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

from mcp.server import MCPServer
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
import uvicorn

from .cloud_content import ContentAnalyzer, DEFAULT_LOCAL_MODEL, DEFAULT_MODEL, OllamaAnalyzer
from .cloud_jobs import ReportJobs
from .common import ReelError, failure, integer


LINK_SECONDS = 900
MAX_UPLOAD_BYTES = 128 * 1024 * 1024
MAX_LINK_BYTES = 64 * 1024


@dataclass(frozen=True)
class CloudSettings:
    root: Path
    public_url: str
    token: str = field(repr=False)
    analysis_key: str = field(repr=False)
    model: str = DEFAULT_MODEL
    analysis_provider: str = "openai"
    ollama_host: str = "127.0.0.1"

    @classmethod
    def from_environment(cls):
        token = os.environ.get("REEL_MCP_TOKEN", "")
        if not re.fullmatch(r"[A-Za-z0-9._~-]{32,}", token):
            raise ReelError("missing_mcp_token", "Set REEL_MCP_TOKEN to a random URL-safe token of at least 32 characters.")
        provider = os.environ.get("REEL_MCP_ANALYSIS_PROVIDER", "openai")
        if provider not in {"ollama", "openai"}:
            raise ReelError("invalid_analysis_provider", "Use ollama or openai for REEL_MCP_ANALYSIS_PROVIDER.")
        analysis_key = ""
        ollama_host = os.environ.get("REEL_MCP_OLLAMA_HOST", "127.0.0.1")
        model = os.environ.get("REEL_MCP_ANALYSIS_MODEL", DEFAULT_LOCAL_MODEL if provider == "ollama" else DEFAULT_MODEL)
        if provider == "ollama":
            if ollama_host not in {"127.0.0.1", "localhost", "ollama"}:
                raise ReelError("invalid_ollama_host", "Use a local Ollama server or the private Docker Compose service.")
            if model.lower().endswith((":cloud", "-cloud")):
                raise ReelError("invalid_ollama_model", "Use a downloaded Ollama model to generate reports locally.")
        else:
            analysis_key = os.environ.get("OPENAI_API_KEY", "").strip()
            if not analysis_key:
                raise ReelError("missing_analysis_key", "Set OPENAI_API_KEY for OpenAI report analysis, or select Ollama.")
        url = os.environ.get("REEL_MCP_PUBLIC_URL", "http://127.0.0.1:8787").rstrip("/")
        parsed = urlsplit(url)
        https_or_loopback = parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        )
        if not https_or_loopback or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment:
            raise ReelError("invalid_public_url", "Set REEL_MCP_PUBLIC_URL to the HTTPS origin, without a path.")
        return cls(
            Path(os.environ.get("REEL_MCP_DATA_DIR", ".reelresearch-cloud")).resolve(), url, token,
            analysis_key, model, provider, ollama_host,
        )


def signature(token, job_id, expires):
    return digest(token.encode(), f"reel-report:{job_id}:{expires}".encode(), "sha256").hex()


def create_app(settings, *, analyzer=None):
    local = settings.analysis_provider == "ollama"
    if analyzer is None:
        analyzer = OllamaAnalyzer(settings.ollama_host, settings.model) if local else ContentAnalyzer(
            settings.analysis_key, settings.model,
        )
    use_local_stt = local and os.environ.get("REEL_STT_PROVIDER") != "xai"
    delay = integer(os.environ.get("REEL_MCP_INBOX_DELAY", "1800"), "REEL_MCP_INBOX_DELAY", 0, 7 * 86400)
    kind = os.environ.get("REEL_MCP_INBOX_KIND", "content")
    language = os.environ.get("REEL_MCP_INBOX_LANGUAGE", "English")
    if kind not in {"content", "audit"} or not re.fullmatch(r"[\w -]{1,48}", language):
        raise ReelError("invalid_inbox_setting", "Use content or audit for REEL_MCP_INBOX_KIND and a plain language name.")
    jobs = ReportJobs(
        settings.root, analyzer, local_transcription=use_local_stt, inbox_delay=delay or None,
        inbox_kind=kind, inbox_language=language,
    )
    mcp = MCPServer(
        "Reel Research", log_level="WARNING",
        instructions=(
            "Submit authorized reels for a content report or a hook audit, check the shared-link inbox, "
            "and retrieve a private download when a job completes."
        ),
    )

    @mcp.tool()
    def submit_report(
        urls: list[str] | None = None, export_html: str | None = None,
        upload_ids: list[str] | None = None, report_language: str = "English",
    ) -> dict:
        """Queue a content report for authorized Instagram links, an Instagram export, or uploaded MP4 IDs."""
        try:
            return jobs.enqueue(jobs.inputs(urls, export_html, upload_ids), report_language)
        except ReelError as error:
            return failure(error)

    @mcp.tool()
    def submit_audit(
        urls: list[str] | None = None, export_html: str | None = None,
        upload_ids: list[str] | None = None, report_language: str = "English",
    ) -> dict:
        """Queue hook, editing and spoken/visual alignment audits for authorized reels or uploaded MP4 IDs."""
        try:
            return jobs.enqueue(jobs.inputs(urls, export_html, upload_ids), report_language, "audit")
        except ReelError as error:
            return failure(error)

    @mcp.tool()
    def inbox_status() -> dict:
        """Show how many shared links wait in the inbox and which jobs recent inbox links went into."""
        return jobs.inbox_status()

    @mcp.tool()
    def flush_inbox(report_language: str | None = None, kind: str | None = None) -> dict:
        """Queue the pending shared links now as one content or audit job."""
        try:
            return jobs.flush_inbox(report_language, kind)
        except ReelError as error:
            return failure(error)

    @mcp.tool()
    def list_reports(limit: int = 10) -> dict:
        """List recent report jobs, newest first. Use get_report for a download link."""
        try:
            return jobs.recent(integer(limit, "limit", 1, 50))
        except ReelError as error:
            return failure(error)

    @mcp.tool()
    def get_report(job_id: str) -> dict:
        """Return progress, or a private download link to the Markdown report and useful screenshots."""
        try:
            result = jobs.get(job_id)
        except ReelError as error:
            return failure(error)
        if result["state"] == "completed":
            expires = int(time()) + LINK_SECONDS
            signed = signature(settings.token, job_id, expires)
            result.update(
                download_url=f"{settings.public_url}/reports/{job_id}?expires={expires}&signature={signed}",
                expires_in_seconds=LINK_SECONDS,
            )
        return result

    transport = mcp.streamable_http_app(
        json_response=True, stateless_http=True, max_request_body_size=1024 * 1024,
        host=urlsplit(settings.public_url).hostname,
    )

    @asynccontextmanager
    async def lifespan(_app):
        async with mcp.session_manager.run():
            # The private deployment uses one service process per persistent volume.
            jobs.recover()
            stop = Event()
            worker = Thread(target=jobs.run, args=(stop,), daemon=True, name="reel-report-worker")
            worker.start()
            try:
                yield
            finally:
                stop.set()
                jobs.wakeup.set()
                worker.join(timeout=2)

    async def health(_request):
        return JSONResponse({"status": "ok"})

    async def upload(request):
        if request.headers.get("content-type", "").split(";", 1)[0].strip() not in {"video/mp4", "application/octet-stream"}:
            return JSONResponse({"error": "Use a raw MP4 body with Content-Type video/mp4."}, status_code=415)
        length = request.headers.get("content-length", "")
        if length.isdecimal() and int(length) > MAX_UPLOAD_BYTES:
            return JSONResponse({"error": "The MP4 exceeds 128 MiB."}, status_code=413)
        upload_id = uuid4().hex
        path = settings.root / "uploads" / f"{upload_id}.mp4"
        staged = path.with_suffix(".part")
        size = 0
        try:
            with staged.open("xb") as file:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        return JSONResponse({"error": "The MP4 exceeds 128 MiB."}, status_code=413)
                    file.write(chunk)
            if not size:
                return JSONResponse({"error": "The request body is empty."}, status_code=400)
            staged.replace(path)
        except ClientDisconnect:
            return JSONResponse({"error": "The upload was interrupted."}, status_code=400)
        finally:
            staged.unlink(missing_ok=True)
        return JSONResponse({"upload_id": upload_id}, status_code=201)

    async def links(request):
        kind = request.headers.get("content-type", "").split(";", 1)[0].strip()
        body = b""
        try:
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_LINK_BYTES:
                    return JSONResponse({"error": "Send at most 64 KiB of shared text."}, status_code=413)
        except ClientDisconnect:
            return JSONResponse({"error": "The request was interrupted."}, status_code=400)
        try:
            text = body.decode("utf-8")
            if kind == "application/json":
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise ValueError
                parts = [data.get("text") or "", *(data.get("urls") or [])]
                if not all(isinstance(part, str) for part in parts):
                    raise ValueError
                text = "\n".join(parts)
            elif kind not in {"text/plain", "text/uri-list", ""}:
                return JSONResponse({"error": "Send text/plain or JSON with text or urls."}, status_code=415)
        except ValueError:
            return JSONResponse({"error": "Send UTF-8 text/plain or JSON with text or urls."}, status_code=400)
        try:
            result = jobs.add_links(text)
        except ReelError as error:
            return JSONResponse(failure(error), status_code=422)
        return JSONResponse(result, status_code=202)

    async def download(request):
        job_id = request.path_params["job_id"]
        expires = request.query_params.get("expires", "")
        supplied = request.query_params.get("signature", "")
        valid = re.fullmatch(r"[0-9]{1,12}", expires) and re.fullmatch(r"[0-9a-f]{64}", supplied)
        if not valid or int(expires) <= int(time()) or not compare_digest(
            supplied, signature(settings.token, job_id, expires),
        ):
            return JSONResponse({"error": "The report link is invalid or expired."}, status_code=403)
        try:
            archive = jobs.archive(job_id)
            if jobs.get(job_id)["state"] != "completed" or not archive.is_file():
                raise ReelError("report_unavailable", "The report bundle is not available.")
        except ReelError:
            return JSONResponse({"error": "The report bundle is not available."}, status_code=404)
        return FileResponse(
            archive, filename="reel-report.zip", media_type="application/zip",
            headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
        )

    async def require_auth(request, call_next):
        path = request.url.path
        if path != "/healthz" and not path.startswith("/reports/"):
            header = request.headers.get("authorization", "")
            if not compare_digest(header.encode(), f"Bearer {settings.token}".encode()):
                return JSONResponse({"error": "Authentication required."}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    return Starlette(
        lifespan=lifespan, middleware=[Middleware(BaseHTTPMiddleware, dispatch=require_auth)],
        routes=[
            Route("/healthz", health), Route("/uploads", upload, methods=["POST"]),
            Route("/links", links, methods=["POST"]),
            Route("/reports/{job_id}", download), Mount("/", transport),
        ],
    )


def main():
    try:
        settings = CloudSettings.from_environment()
        port = integer(os.environ.get("PORT", "8787"), "PORT", 1, 65535)
        app = create_app(settings)
    except (ReelError, ValueError) as error:
        print(failure(error)["error"]["message"], file=sys.stderr)
        return 1
    uvicorn.run(
        app, host=os.environ.get("REEL_MCP_HOST", "127.0.0.1"), port=port, access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
