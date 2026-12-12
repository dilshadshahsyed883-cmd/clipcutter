# Clipcutter

**Source-first video editing and footage workflows for Windows, with separate web and GPU components.**

This repository brings together the Clipivo desktop source application, the independent ClipCutter Web service, and a separately managed GPU worker. These components have different runtimes and release gates; the presence of one does not mean the others are deployed or verified.

## Current desktop status

The active desktop development line is **Clipivo V2.3.2 (unreleased)**. Its current scope is a standalone, JSON-driven Timeline Builder:

1. Import an existing Person Analyzer analysis.json as read-only input.
2. Select a footage root and build an editable timeline from accepted person segments.
3. Review footage matches, gaps, trims and speed adjustments.
4. Save the timeline and prepare an editable native CapCut draft.

The workflow does not silently re-run Person Analyzer or modify the original analysis JSON. Missing or ambiguous footage must remain visible for review rather than being represented as a confirmed match.

**Release boundary:** the V2.3.2 source implementation is present, but Windows application acceptance and native CapCut compatibility are still pending. This repository is not a verified compiled Windows release. V2.3 and V2.3.1 source snapshots in old_releases/ are preserved as historical releases.

See the [V2.3.2 plan](docs/PLAN_2_3_2.md), [source checkpoint](docs/STATUS.md), and [desktop setup notes](Clipivo_V2/_internal/docs/README.md).

## Repository components

| Path | Responsibility | Status boundary |
| --- | --- | --- |
| [Clipivo_V2/](Clipivo_V2/) | Windows desktop source application and its runtime modules | Source-first V2.3.2 development; no EXE release |
| [ClipCutterWeb/](ClipCutterWeb/) | Independent web app for clip extraction and transcript workflows | Separate service, credentials, storage and deployment checks |
| [ClipCutterGPU/](ClipCutterGPU/) | GPU worker image, model packaging and worker contracts | Separate candidate-build and GPU qualification process |
| [docs/](docs/) | Approved scope, status, packaging and development notes | Read before changing delivery or release behaviour |
| [old_releases/](old_releases/) | Preserved V2.3 and V2.3.1 source snapshots | Historical; do not rewrite as part of V2.3.2 work |

The desktop source retains the original Clipivo v0.7.7 lineage and relevant independent components. Rajudesktop and Concat contributed selected source logic; they are not runtime dependencies of the active desktop application.

## Run the desktop source on Windows

Requirements: 64-bit Windows, Python 3.11 or newer, the Python launcher, and internet access for first-time dependency setup.

1. Clone the repository or extract the complete source package.
2. Open Clipivo_V2/ and run START_V2.bat.
3. On first launch, dependencies are installed in the per-user runtime:
   %LOCALAPPDATA%\ClipivoV2\runtime\python-v2.3\
4. Later launches reuse that runtime.

**Important runtime rules**

- Keep Clipivo_V2/ and its _internal/ folder together.
- Do not create or reuse a source-local .venv or venv.
- If LOCALAPPDATA is unavailable, the launcher stops rather than creating an environment inside the source folder.
- Replacing the source folder must not require deleting persistent AppData projects, settings, models or caches.
- VLC is required for the full upstream playback experience; extraction remains a separate capability.

The exact source ZIP layout and delivery method are documented in [PC testing ZIP method](docs/PC_TEST_ZIP_METHOD.md).

## Separate web application

[ClipCutter Web](ClipCutterWeb/README.md) is an independent service. Its documented Studio scope includes:

- Clip Extractor.
- Transcript Extractor for a public YouTube video URL, using the configured download/proxy path and Groq speech-to-text.
- A persistent, owner-scoped job queue and TXT/SRT transcript downloads.
- Administrator GPU configuration, with Groq transcription credentials stored privately.

The web service has its own dependencies, data, secrets and deployment checks. Desktop source changes do not deploy or validate the web application.

## Separate GPU worker

ClipCutterGPU/ contains the worker image, model preparation and verification scripts, transport contract and tests. GPU image publication is independent of desktop source packaging. A successful source check or image build is not proof of a live GPU deployment or successful media render; use the component's status and release rules.

## Development and release restrictions

- **Desktop EXE builds and EXE build workflows are prohibited** unless the owner explicitly changes this restriction.
- Keep the Windows delivery source-only. Do not trigger BUILD_EXE.bat, package an executable, or add/enable an EXE CI workflow.
- Source development, documentation, source-level tests and permitted non-EXE CI can proceed within the repository instructions.
- GPU candidate builds and publishing follow the separate approved exact-SHA, private-registry, smoke-test and digest-verification policy. Publishing is not deployment.
- Do not modify archived releases or remove user data to resolve a source issue.

Before making changes, read [AGENTS.md](AGENTS.md) and the relevant component documentation. Report source implementation, Windows acceptance, CapCut acceptance, GPU verification and deployment as separate statuses.

## Licensing and third-party notices

This repository contains upstream and independently developed components. Do not assume one blanket licence applies to every file. Review the applicable notices in Clipivo_V2/_internal/licenses/, the upstream source and each component before copying, modifying or redistributing code or assets.

Never commit credentials, private user media, model files that are not approved for redistribution, or machine-specific private data.
