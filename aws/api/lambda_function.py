"""DubCue's API Gateway HTTP API integration (payload format 2.0)."""

import base64
import hmac
import json
import logging
import os
from pathlib import PurePosixPath
import re
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


LOGGER = logging.getLogger(__name__)
BUCKET = os.environ.get("MEDIA_BUCKET", "")
DEMO_CODE = os.environ.get("DEMO_CODE", "")
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
UPLOAD_TTL = 300
DOWNLOAD_TTL = 120
MEDIA_TYPES = {".mp3": "audio/mpeg", ".mp4": "video/mp4"}
NEW_JOB = "POST /jobs"
JOB_STATUS = "GET /jobs/{job_id}"
JOB_ID = re.compile(r"[0-9a-f]{32}")
S3 = boto3.client("s3", config=Config(signature_version="s3v4"))


def lambda_handler(event, context):
    route = event.get("routeKey")
    if route not in {NEW_JOB, JOB_STATUS}:
        return json_response(404, {"message": "Route not found."})
    if not BUCKET or not DEMO_CODE:
        LOGGER.error("Set MEDIA_BUCKET and DEMO_CODE on the DubCue API Lambda.")
        return json_response(503, {"message": "DubCue API needs configuration."})

    headers = {key.lower(): value for key, value in (event.get("headers") or {}).items()}
    supplied_code = headers.get("x-demo-code", "")
    if not isinstance(supplied_code, str) or not hmac.compare_digest(supplied_code.encode(), DEMO_CODE.encode()):
        return json_response(403, {"message": "Check your demo code."})

    try:
        if route == NEW_JOB:
            return json_response(201, create_job(event))
        return json_response(200, get_job(event))
    except ValueError as error:
        return json_response(400, {"message": str(error)})
    except ClientError:
        LOGGER.exception("DubCue API S3 request failed for %s", route)
        return json_response(502, {"message": "Could not access the media bucket. Check the API Lambda logs."})


def create_job(event):
    body = event.get("body") or ""
    if not isinstance(body, str) or len(body) > 4096:
        raise ValueError("Send a JSON object with the filename, media type, and language.")
    try:
        payload = json.loads(base64.b64decode(body, validate=True) if event.get("isBase64Encoded") else body)
    except ValueError:
        raise ValueError("Send a valid JSON request body.") from None
    if not isinstance(payload, dict) or payload.get("language") != "hi":
        raise ValueError("Use hi as the output language.")

    filename = payload.get("filename")
    extension = PurePosixPath(filename).suffix.lower() if isinstance(filename, str) else ""
    media_type = MEDIA_TYPES.get(extension)
    if not media_type or payload.get("content_type") != media_type:
        raise ValueError("Choose an English MP3 or MP4 clip.")

    job_id = uuid4().hex
    upload = S3.generate_presigned_post(
        Bucket=BUCKET,
        Key=f"input/hi/{job_id}{extension}",
        Fields={"Content-Type": media_type},
        Conditions=[{"Content-Type": media_type}, ["content-length-range", 1, MAX_UPLOAD_BYTES]],
        ExpiresIn=UPLOAD_TTL,
    )
    return {"job_id": job_id, "upload_url": upload["url"], "upload_fields": upload["fields"]}


def get_job(event):
    job_id = (event.get("pathParameters") or {}).get("job_id", "")
    language = (event.get("queryStringParameters") or {}).get("language")
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id) or language != "hi":
        raise ValueError("Use a DubCue job ID and the language code hi.")

    prefix = f"output/subtitle-demo-hi_{job_id}-"
    output_key = re.compile(rf"{re.escape(prefix)}[0-9a-f]{{16}}_hi\.(srt|mp3)")
    versions = {}
    paginator = S3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            match = output_key.fullmatch(key)
            if match:
                stem, _, extension = key.rpartition(".")
                versions.setdefault(stem, {})[extension] = item

    # Pair artifacts from the same worker job if the same upload URL was reused.
    complete = max(
        (pair for pair in versions.values() if pair.keys() == {"srt", "mp3"}),
        key=lambda pair: pair["mp3"]["LastModified"],
        default=None,
    )
    if complete is None:
        return {"status": "processing"}
    return {
        "status": "completed",
        "subtitle_url": sign_download(complete["srt"]["Key"]),
        "audio_url": sign_download(complete["mp3"]["Key"]),
    }


def sign_download(key):
    return S3.generate_presigned_url(
        "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=DOWNLOAD_TTL
    )


def json_response(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(body),
    }
