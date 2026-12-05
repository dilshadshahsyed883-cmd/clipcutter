# Transcript Extractor — implementation status

Branch: feature/transcript-extractor

## Implemented source

- Separate authenticated Studio page and persistent queue.
- YouTube URL validation restricted to one public video.
- Reuses the existing proxied yt-dlp runtime and global YouTube download lock in audio-only MP3 mode.
- Verifies audio-only media with ffprobe; does not change Clip Extractor's MP4 intake.
- Splits long audio into 15-minute, 16 kHz mono MP3 chunks below the Groq upload cap.
- Calls Groq Speech-to-Text with verbose_json segment timestamps.
- Supports whisper-large-v3-turbo and whisper-large-v3.
- Owner-scoped queue states: pending, downloading, uploading, transcribing, completed, failed, cancelled.
- Background worker starts only from the production run.py entrypoint.
- Retry for failed jobs, cancellation for pending jobs, independent queue pause/resume.
- TXT and SRT transcript downloads.
- Groq API key is write-only in the private mode-0600 SQLite database; connection test is explicit.

## Not yet verified

- No live YouTube download, Groq API request, browser session or VPS deployment was performed.
- Runtime yt-dlp/Deno, FFmpeg/ffprobe, active YouTube proxy and Groq API key must be available on the VPS.
- Added source regression tests for URL validation, audio-only command/verification, multipart upload framing, queue persistence, pause/retry/cancel, Groq secret storage and SRT timestamps. The tests have not yet been run.
- Source-level syntax and manual browser workflow verification remain to be completed before merge/deployment.
