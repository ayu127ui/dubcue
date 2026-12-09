# DubCue

**An event-driven AWS pipeline for English-to-Hindi video localization.**

DubCue takes a short English MP3 or MP4 and generates **timed Hindi subtitles** (`.srt`) and a **Hindi voiceover** (`.mp3`). The project explores how to process media in the background using AWS events.

## Architecture

```mermaid
flowchart TD
    Clip["English MP3 or MP4"] --> Input["Private S3 input"]
    Input --> Start["Lambda submits transcription"]
    Start --> Transcribe["Amazon Transcribe"]
    Transcribe -->|English JSON and SRT| Raw["Private S3 intermediate files"]
    Transcribe -->|Job completed| EventBridge["EventBridge rule"]
    EventBridge --> Finish["Lambda localizes the clip"]
    Raw --> Finish
    Finish --> Bedrock["Amazon Bedrock translates into Hindi"]
    Finish --> Polly["Amazon Polly synthesizes speech"]
    Finish --> Output["Private S3 output"]
```

1. An upload under `input/` triggers Lambda. The function starts an asynchronous Amazon Transcribe job, then returns.
2. Amazon Transcribe stores the English transcript and subtitle timecodes in S3. EventBridge matches the completion event and invokes the worker again.
3. The worker sends the English text to Amazon Bedrock for translation. It keeps the original start and end timestamps in the Hindi subtitle file.
4. Amazon Polly generates the Hindi voiceover using **Kajal**. The worker writes the `_hi.srt` and `_hi.mp3` files to `output/`.

[Transcribe completion events](https://docs.aws.amazon.com/transcribe/latest/dg/monitoring-events.html) · [Polly voices](https://docs.aws.amazon.com/polly/latest/dg/available-voices.html)

## Design choices

| Choice | Why |
| --- | --- |
| Separate Lambda invocations | The first invocation can finish while Transcribe runs. The second invocation starts when the transcription job completes. |
| Private S3 bucket | IAM roles give the worker permission to use the input and output paths. The frontend integration uses time-limited signed URLs for individual files. |
| Preserve subtitle timecodes in code | The translation model handles the words. The worker copies the timecodes and cue order from the English SRT. |
| Filter events by prefix and status | Only new clips under `input/` start transcription. Stage two runs on completed transcription jobs belonging to DubCue. |
| CloudWatch Logs | The worker logs transcription submission, processing, and completion so you can trace a job. |

[S3 notifications](https://docs.aws.amazon.com/lambda/latest/dg/with-s3.html) · [S3 presigned URLs](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html)

## Implementation status

| Component | Status |
| --- | --- |
| S3, IAM, Lambda, and EventBridge | Configured in the development AWS account in `us-east-1`. |
| Lambda startup test | Passed. Sending an empty event returned `{"status":"ignored"}`, confirming the worker loaded and ran. |
| Local frontend and API adapter | The upload, status check, subtitle preview, and audio download flow passed with simulated AWS responses. |
| Live cloud test | Pending Amazon Transcribe service access on the development account. The console reported that the account needs a subscription for Transcribe. |

## Live demo checklist

Once Transcribe access is available, upload a short English clip, follow its transcription job, and open the two Hindi files in S3. Compare one timestamp in the original and translated subtitle files, then play the Hindi MP3.

The planned browser demo uses the same workflow through API Gateway. The browser shows the source clip, job status, Hindi subtitles, and voiceover downloads.
