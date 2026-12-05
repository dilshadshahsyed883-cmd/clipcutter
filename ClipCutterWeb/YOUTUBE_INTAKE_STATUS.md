# YouTube intake — mandatory proxy, no account cookies

The isolated yt-dlp/Deno runtime, video-only MP4 up to 1080p, single transfer lock, 60-minute total timeout, disk guards, byte progress, ffprobe and SHA256/MD5 verification remain. Authorized public single-video URLs only; no playlists, live capture or authentication-required downloads. The previous cookies file is no longer read, copied, validated or passed to yt-dlp. Existing server files are not deleted by the application.

GPU Config → YouTube Download Proxy provides compact add/edit/delete, activate and test controls. One proxy is always active if profiles exist; the first saved profile becomes active automatically. Existing saved primary selection is preserved even if previously disabled; otherwise the first existing profile is selected. Deleting the active profile selects the next saved profile; deleting the last profile blocks YouTube downloads. No direct fallback or separate fallback profile selection. Profiles stay in the existing owner-private mode-0600 database; saved passwords are not returned to the browser. Test performs a bounded HTTPS IP lookup through the selected proxy (not a YouTube download test).

The active proxy is passed via a private temporary yt-dlp config and explicit subprocess proxy environment variables. No secrets in process arguments or public logs; no ambient direct routing. Only YouTube intake uses these settings. Drive and GPU processing are unchanged. Changes apply to the next download. Existing runtime installation remains required; no manual proxy provisioning. Actual VPS proxy connectivity and authorized public video download need live verification.

Person Analyzer remains archived in old_releases/person_analyzer_web_20261129/SOURCE_SNAPSHOT.txt. Historical records and shared extraction code remain intact.


## Transcript Extractor audio-only intake

Transcript Extractor reuses this same approved yt-dlp runtime, active proxy profiles, private temporary config, subprocess environment isolation, and global YouTube download lock. Its separate audio-only mode selects the best available audio and extracts MP3; it does not download a video stream, use account cookies, or alter Clip Extractor's MP4 behavior. The resulting MP3 is checked with ffprobe, split into 15-minute 16 kHz mono MP3 parts, and uploaded to Groq. Temporary source audio and chunk files are removed after processing. Groq API credentials are read from the private GPU Config store and never passed to yt-dlp.
