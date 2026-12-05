# ClipCutter Web

Independent web application at clip.scenebuilder.online, located in ClipCutterWeb/ in the clipcutter repository.

## Current Studio scope

- **Clip Extractor** — existing video clip extraction workflow.
- **Transcript Extractor** — accepts one public YouTube video URL, reuses the existing proxied yt-dlp runtime to download audio only, splits long audio into bounded MP3 parts, and sends those parts to Groq Speech-to-Text. A persistent owner-scoped queue tracks pending, downloading, uploading, transcribing, completed and failed jobs. Completed transcripts include segment timestamps where returned by Groq and can be downloaded as TXT or SRT.
- **GPU Config** — supporting administrator tab. Salad/worker configuration remains separate; a Groq API section stores the Groq key privately and selects the transcription model. Groq, not the GPU worker, performs transcription.

Person Analyzer remains archived and is not a current Studio tab.

## Isolation and security

Keep web frontend, backend, adapters, queue, documentation and deployment configuration in this directory. Do not modify the desktop application, archived releases, Concat Web or the existing GPU worker for Transcript Extractor. No EXE builds or desktop release workflows. The web service runs independently of the Windows desktop runtime.

Runtime dependencies, models, media, job records and secrets stay outside Git. Groq keys are write-only in the owner-private mode-0600 SQLite database; they are never returned to the browser or written to logs. Temporary downloaded audio and chunk files are removed after processing. Transcript records remain owner-scoped in the private database. YouTube intake continues to use the configured active proxy and does not read account cookies.

## Groq API

The transcription worker uses POST https://api.groq.com/openai/v1/audio/transcriptions with verbose_json and segment timestamps. Supported choices in GPU Config are whisper-large-v3-turbo and whisper-large-v3. Long audio is converted to 16 kHz mono MP3 chunks before upload to stay below Groq's per-file limit.

## Deployment

The existing deployment remains independent and loopback-bound. DNS, VPS resources, reverse proxy, HTTPS, authentication, Groq credentials, yt-dlp runtime, FFmpeg/ffprobe availability and outbound Groq connectivity must be verified on the target VPS. Source changes do not imply deployment or live API acceptance.
