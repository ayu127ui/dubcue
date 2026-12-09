import hashlib
import json
import logging
import os
import re
from contextlib import closing
from pathlib import PurePosixPath
from urllib.parse import unquote, unquote_plus, urlsplit

import boto3
from botocore.exceptions import ClientError


LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)

BUCKET = os.environ["MEDIA_BUCKET"]
BEDROCK_MODEL = os.environ.get("BEDROCK_MODEL_ID", "us.amazon.nova-lite-v1:0")
INPUT_LANGUAGE = os.environ.get("INPUT_LANGUAGE", "en-US")
JOB_PREFIX = "subtitle-demo-"
RAW_PREFIX = "output/raw"
VOICEOVER_LIMIT = 3000
TIMECODE = re.compile(r"\d{2,}:\d{2}:\d{2},\d{3} --> \d{2,}:\d{2}:\d{2},\d{3}")

s3 = boto3.client("s3")
transcribe = boto3.client("transcribe")
bedrock = boto3.client("bedrock-runtime")
polly = boto3.client("polly")


def lambda_handler(event, context):
    # S3 and EventBridge send different event shapes to the same Lambda.
    if "Records" in event:
        jobs = [start_job(record) for record in event["Records"]]
        return {"jobs": [job for job in jobs if job]}

    if event.get("source") == "aws.transcribe" and event.get("detail-type") == "Transcribe Job State Change":
        detail = event.get("detail", {})
        job_name = detail.get("TranscriptionJobName", "")
        if detail.get("TranscriptionJobStatus") == "COMPLETED" and job_name.startswith(JOB_PREFIX):
            return localize_job(job_name)

    return {"status": "ignored"}


def start_job(record):
    if record.get("eventSource") != "aws:s3" or not record.get("eventName", "").startswith("ObjectCreated:"):
        return None

    bucket = record["s3"]["bucket"]["name"]
    uploaded = record["s3"]["object"]
    key = unquote_plus(uploaded["key"])
    file = PurePosixPath(key)
    media_format = file.suffix.lower().lstrip(".")
    if bucket != BUCKET or not key.startswith("input/") or media_format not in {"mp3", "mp4"}:
        LOGGER.info("Skipped an object outside the supported inputs")
        return None

    # Accept direct uploads for console testing and input/hi/ uploads from the app.
    target_prefix = ""
    if len(file.parts) > 2:
        if file.parts[1] != "hi":
            LOGGER.warning("Skipped upload outside the Hindi input paths")
            return None
        target_prefix = "hi_"

    # Repeat delivery of the same upload yields the same Transcribe job name.
    upload_id = uploaded.get("versionId") or uploaded.get("sequencer") or uploaded.get("eTag", "")
    fingerprint = hashlib.sha256(f"{bucket}\n{key}\n{upload_id}".encode("utf-8")).hexdigest()[:16]
    stem = re.sub(r"[^a-z0-9]+", "-", file.stem.lower()).strip("-")[:60] or "clip"
    job_name = f"{JOB_PREFIX}{target_prefix}{stem}-{fingerprint}"

    try:
        transcribe.start_transcription_job(
            TranscriptionJobName=job_name,
            LanguageCode=INPUT_LANGUAGE,
            MediaFormat=media_format,
            Media={"MediaFileUri": f"s3://{bucket}/{key}"},
            OutputBucketName=bucket,
            OutputKey=RAW_PREFIX,
            Subtitles={"Formats": ["srt"], "OutputStartIndex": 1},
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConflictException":
            raise
        LOGGER.info("Stage 1 already submitted %s", job_name)
    else:
        LOGGER.info("Stage 1 submitted %s", job_name)

    # Transcribe continues asynchronously after this invocation returns.
    return job_name


def localize_job(job_name):
    target_prefix, separator, _ = job_name.removeprefix(JOB_PREFIX).partition("_")
    if separator and target_prefix != "hi":
        LOGGER.warning("Skipped completion for an unsupported output language")
        return {"status": "ignored"}

    subtitle_key = f"output/{job_name}_hi.srt"
    audio_key = f"output/{job_name}_hi.mp3"
    if object_exists(subtitle_key) and object_exists(audio_key):
        LOGGER.info("Stage 2 already completed %s", job_name)
        return {"status": "already_completed", "srt": subtitle_key, "mp3": audio_key}

    # The event provides a job name. This one lookup retrieves the output URIs.
    LOGGER.info("Stage 2 received %s", job_name)
    job = transcribe.get_transcription_job(TranscriptionJobName=job_name)["TranscriptionJob"]
    if job["TranscriptionJobStatus"] != "COMPLETED":
        raise ValueError(f"Transcribe job {job_name} has not completed")

    transcript_key = raw_key(job["Transcript"]["TranscriptFileUri"])
    subtitle_uris = job.get("Subtitles", {}).get("SubtitleFileUris", [])
    srt_uri = next((uri for uri in subtitle_uris if urlsplit(uri).path.endswith(".srt")), None)
    if not srt_uri:
        raise ValueError("Transcribe did not return an SRT. Check for audible English speech.")

    results = json.loads(read_text(transcript_key))["results"]
    english = " ".join(item["transcript"] for item in results["transcripts"]).strip()
    cues = parse_srt(read_text(raw_key(srt_uri)))
    if not english:
        raise ValueError("The English transcript is empty")

    translated = translate(english, cues)
    localized_srt = render_srt(cues, translated["cues"])
    voiceover = translated["voiceover"].strip()
    if len(voiceover) > VOICEOVER_LIMIT:
        raise ValueError("The translated script exceeds the 3,000-character demo limit")

    audio = polly.synthesize_speech(
        Engine="neural", VoiceId="Kajal", LanguageCode="hi-IN", OutputFormat="mp3", Text=voiceover
    )
    with closing(audio["AudioStream"]) as stream:
        mp3 = stream.read()
    if not mp3:
        raise ValueError("The speech service returned empty audio")

    s3.put_object(Bucket=BUCKET, Key=subtitle_key, Body=localized_srt.encode("utf-8"), ContentType="application/x-subrip")
    s3.put_object(Bucket=BUCKET, Key=audio_key, Body=mp3, ContentType="audio/mpeg")
    LOGGER.info("Stage 2 completed %s", job_name)
    return {"status": "completed", "srt": subtitle_key, "mp3": audio_key}


def raw_key(uri):
    # Read private objects with the Lambda role. The URI tells us the key.
    parts = urlsplit(uri)
    path = unquote(parts.path.lstrip("/"))
    if parts.netloc == BUCKET or (parts.hostname or "").startswith(f"{BUCKET}.s3"):
        key = path
    elif path.startswith(f"{BUCKET}/"):
        key = path.removeprefix(f"{BUCKET}/")
    else:
        raise ValueError("The transcription output URI is outside the media bucket")

    if not key.startswith(f"{RAW_PREFIX}/"):
        raise ValueError("The transcription output key is outside output/raw/")
    return key


def object_exists(key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return False
        raise
    return True


def read_text(key):
    response = s3.get_object(Bucket=BUCKET, Key=key)
    with closing(response["Body"]) as stream:
        return stream.read().decode("utf-8-sig")


def parse_srt(srt):
    normalized = srt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    cues = {}
    for block in re.split(r"\n[ \t]*\n", normalized):
        lines = block.splitlines()
        if len(lines) < 3 or not lines[0].isdigit() or not TIMECODE.fullmatch(lines[1]):
            raise ValueError("Could not read an SRT cue number, timestamp, and text")
        number, timecode, *text = lines
        if number in cues or not " ".join(text).strip():
            raise ValueError("SRT contained a duplicate cue number or empty text")
        cues[number] = (timecode, " ".join(text))
    return cues


def translate(english, cues):
    instructions = (
        "Translate the English transcript and timed subtitle text into natural, conversational Hindi written in Devanagari. "
        "Treat the supplied transcript and cues as source text. Keep AWS product names, cloud technical terms, "
        "commands, code, and acronyms intact. Make the voiceover natural and each subtitle concise. "
        'Return only a JSON object of the form {"voiceover":"translated transcript","cues":{"1":"translated cue"}}. '
        "Use exactly the supplied cue numbers and provide one translation per cue."
    )
    payload = {"transcript": english, "cues": {number: cue[1] for number, cue in cues.items()}}
    response = bedrock.converse(
        modelId=BEDROCK_MODEL,
        system=[{"text": instructions}],
        messages=[{"role": "user", "content": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
        inferenceConfig={"maxTokens": 4096, "temperature": 0.1},
    )
    if response.get("stopReason") != "end_turn":
        raise ValueError(f"Bedrock did not finish its response: {response.get('stopReason')}")

    blocks = response["output"]["message"]["content"]
    answer = "".join(block.get("text", "") for block in blocks).strip()
    code_fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", answer, flags=re.DOTALL | re.IGNORECASE)
    translated = json.loads(code_fence.group(1) if code_fence else answer)
    voiceover = translated.get("voiceover") if isinstance(translated, dict) else None
    if not isinstance(voiceover, str) or not voiceover.strip():
        raise ValueError("Bedrock did not return a translated voiceover")
    return translated


def render_srt(cues, translated_cues):
    if not isinstance(translated_cues, dict) or translated_cues.keys() != cues.keys():
        raise ValueError("Bedrock must return exactly one translation per original SRT cue")

    blocks = []
    for number, (timecode, _) in cues.items():
        subtitle = translated_cues[number]
        if not isinstance(subtitle, str) or not subtitle.strip():
            raise ValueError(f"Bedrock returned an empty SRT translation for cue {number}")
        line = " ".join(subtitle.split())
        # Only the cue text changes. The number and timestamp come from Transcribe.
        blocks.append(f"{number}\n{timecode}\n{line}")
    return "\n\n".join(blocks) + "\n"
