"""Run the DubCue frontend on this computer with 'python app.py'."""

import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


WEB = Path(__file__).resolve().parent / "web"
MAX_CLIP = 20 * 1024 * 1024
MAX_SRT = 512 * 1024
MAX_JSON = 128 * 1024
FORMATS = {".mp3": "audio/mpeg", ".mp4": "video/mp4"}
JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,59}")
JOB_ROUTE = re.compile(r"/api/jobs/([a-z0-9][a-z0-9-]{0,59})")
S3_HOST = re.compile(r"(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/studio.css": ("studio.css", "text/css; charset=utf-8"),
    "/studio.js": ("studio.js", "text/javascript; charset=utf-8"),
}
API_URL = os.environ.get("DUBCUE_API_URL", "").strip().rstrip("/")


class AppError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    # Signed URLs and demo codes belong to the original destination.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


NETWORK = build_opener(NoRedirect())


def is_local(url):
    parts = urlsplit(url)
    return parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost"}


def read_upstream(request, limit, service):
    try:
        with NETWORK.open(request, timeout=30) as response:
            data = response.read(limit + 1)
    except HTTPError as error:
        if service == "AWS API" and error.code in {401, 403}:
            raise AppError(error.code, "AWS denied the request. Check the demo code and API permissions.") from None
        if service == "AWS API" and error.code == 404:
            raise AppError(404, "AWS could not find this API route or job. Check the API URL and routes.") from None
        raise AppError(502, f"{service} returned HTTP {error.code}. Check the backend setup and logs.") from None
    except (OSError, ValueError):
        raise AppError(502, f"Could not reach {service}. Check the connection and try again.") from None
    if len(data) > limit:
        raise AppError(502, f"{service} returned more data than this demo can display.")
    return data


def call_api(path, demo_code, body=None):
    if not API_URL:
        raise AppError(503, "Set DUBCUE_API_URL and restart DubCue to connect AWS.")
    headers = {"Accept": "application/json", "X-Demo-Code": demo_code}
    if body is not None:
        headers["Content-Type"] = "application/json"
    encoded = json.dumps(body).encode("utf-8") if body is not None else None
    response = read_upstream(Request(API_URL + path, data=encoded, headers=headers), MAX_JSON, "AWS API")
    try:
        result = json.loads(response)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AppError(502, "AWS API returned an invalid JSON response.") from None
    if not isinstance(result, dict):
        raise AppError(502, "AWS API must return a JSON object.")
    return result


def signed_request(url, **kwargs):
    if not isinstance(url, str):
        raise AppError(502, "AWS API did not return a signed S3 link.")
    parts = urlsplit(url)
    aws_link = parts.scheme == "https" and S3_HOST.fullmatch(parts.hostname or "")
    local_test_link = is_local(API_URL) and is_local(url)
    if parts.username or parts.password or not (aws_link or local_test_link):
        raise AppError(502, "AWS API returned a link outside the expected S3 address.")
    return Request(url, **kwargs)


def upload_clip(job, clip, extension):
    url = job.get("upload_url")
    fields = job.get("upload_fields")
    if fields is None:
        headers = job.get("upload_headers", {})
        if not isinstance(headers, dict) or any(not isinstance(v, str) for v in headers.values()):
            raise AppError(502, "AWS API returned invalid upload headers.")
        headers = {"Content-Type": FORMATS[extension], **headers}
        request = signed_request(url, method="PUT", data=clip, headers=headers)
    else:
        if not isinstance(fields, dict) or any(
            not re.fullmatch(r"[a-zA-Z0-9_.-]+", key) or not isinstance(value, str)
            for key, value in fields.items()
        ):
            raise AppError(502, "AWS API returned invalid S3 upload fields.")
        boundary = uuid4().hex
        form = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode("utf-8")
            for key, value in fields.items()
        ]
        form.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="clip{extension}"\r\n'
            f'Content-Type: {FORMATS[extension]}\r\n\r\n'.encode("ascii")
        )
        form.extend((clip, f"\r\n--{boundary}--\r\n".encode("ascii")))
        request = signed_request(
            url, method="POST", data=b"".join(form),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
    read_upstream(request, MAX_JSON, "S3 upload")


def get_results(job_id, language, demo_code):
    path = f"/jobs/{job_id}?{urlencode({'language': language})}"
    job = call_api(path, demo_code)
    status = str(job.get("status", "")).lower()
    if status in {"queued", "pending", "processing", "in_progress"}:
        return {"status": "processing"}
    if status == "failed":
        return {"status": "failed", "message": str(job.get("message") or "AWS reported that this job failed.")[:400]}
    if status not in {"complete", "completed"}:
        raise AppError(502, "AWS API returned an unexpected job status.")

    srt = read_upstream(signed_request(job.get("subtitle_url")), MAX_SRT, "S3 subtitles")
    mp3 = read_upstream(signed_request(job.get("audio_url")), MAX_CLIP, "S3 voiceover")
    if not srt or not mp3:
        raise AppError(502, "AWS returned an empty result file.")
    try:
        subtitle_text = srt.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AppError(502, "The subtitle file must be UTF-8 text.") from None
    return {
        "status": "completed",
        "subtitles": subtitle_text,
        "audio": base64.b64encode(mp3).decode("ascii"),
    }


class DubCueHandler(BaseHTTPRequestHandler):
    def send_data(self, status, body, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, payload):
        self.send_data(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def get_input(self, query):
        language = parse_qs(query).get("language", [""])[0]
        if language != "hi":
            raise AppError(400, "The output language must be Hindi.")
        return language, self.headers.get("X-Demo-Code", "")[:256]

    def do_GET(self):
        parts = urlsplit(self.path)
        if parts.path in ASSETS:
            filename, mime = ASSETS[parts.path]
            self.send_data(200, (WEB / filename).read_bytes(), mime)
            return
        if parts.path == "/api/config":
            self.send_json(200, {"configured": bool(API_URL), "max_upload_bytes": MAX_CLIP})
            return
        route = JOB_ROUTE.fullmatch(parts.path)
        try:
            if not route:
                raise AppError(404, "Page not found.")
            language, demo_code = self.get_input(parts.query)
            self.send_json(200, get_results(route.group(1), language, demo_code))
        except AppError as error:
            self.send_json(error.status, {"message": str(error)})

    def do_POST(self):
        parts = urlsplit(self.path)
        try:
            if parts.path != "/api/jobs":
                raise AppError(404, "Page not found.")
            size = self.headers.get("Content-Length", "")
            if len(size) > 8 or not size.isdecimal() or not 0 < int(size) <= MAX_CLIP:
                raise AppError(413, "Choose a non-empty clip up to 20 MB.")
            clip = self.rfile.read(int(size))
            if len(clip) != int(size):
                raise AppError(400, "The clip upload ended early. Try again.")

            # A website on a different origin cannot start a job in this local app.
            origin = self.headers.get("Origin")
            if origin and (not is_local(origin) or origin != f"http://{self.headers.get('Host')}"):
                raise AppError(403, "Open DubCue in its local browser tab to upload.")
            language, demo_code = self.get_input(parts.query)
            filename = unquote(self.headers.get("X-Filename", ""))
            extension = Path(filename).suffix.lower()
            if extension not in FORMATS:
                raise AppError(400, "Choose an MP3 or MP4 file.")
            job = call_api("/jobs", demo_code, {
                "language": language, "filename": filename, "content_type": FORMATS[extension],
            })
            job_id = job.get("job_id")
            if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
                raise AppError(502, "AWS API must return a lowercase job_id using letters, digits or hyphens.")
            upload_clip(job, clip, extension)
            self.send_json(HTTPStatus.ACCEPTED, {"job_id": job_id, "status": "processing"})
        except AppError as error:
            self.send_json(error.status, {"message": str(error)})


if __name__ == "__main__":
    parts = urlsplit(API_URL)
    if API_URL and (not parts.hostname or parts.query or parts.fragment or parts.username or parts.password
                    or not (parts.scheme == "https" or is_local(API_URL))):
        raise SystemExit("DUBCUE_API_URL must be your HTTPS API Gateway Invoke URL.")
    port = int(os.environ.get("DUBCUE_PORT", "8501"))
    with ThreadingHTTPServer(("127.0.0.1", port), DubCueHandler) as server:
        print(f"DubCue is running at http://127.0.0.1:{port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
