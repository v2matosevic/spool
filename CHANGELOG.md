# Changelog

## 1.6.1

- Fix: MP3, M4A and FLAC downloads with a WebP cover failed with "Encoder not found" in 1.6.0, because the release FFmpeg has no PNG encoder. Covers are now converted to JPEG before embedding.
- Packaged builds now check WebP-to-JPEG cover embedding with their own FFmpeg.

## 1.6.0

- In-app download engine update: official PyPI yt-dlp wheels with checked SHA-256, staged in the user-data folder, bundled fallback, Reset and Restart (Settings, CLI `engine`, MCP `engine_status`/`update_engine`).
- Agent-sized MCP: compact `downloader_status`, new `list_downloads` (search and paging) and `wait_for_downloads`; typed format/quality/browser choices; field-named validation errors; a duplicate active link returns its job; a stale credential after a service restart retries once.
- 1-4 parallel downloads (default 2), still started in queue order (Settings, CLI `parallel`, MCP `set_parallel_downloads`).
- MP3, M4A and FLAC embed title/artist/date tags and cover art; WAV and original audio get tags.
- Fix: on macOS the native window's folder picker never returned a folder (pywebview's WebKit bridge was blocked by the page policy).
- Fix: on Windows two services could bind the same port at once and the second marked running jobs interrupted. The port is now claimed exclusively before queue recovery.

## 1.5.1

- First public release preparation, contributor/security guides and native release automation.
- Matching-only Spotify helper excludes the unused obsolete web-server dependency stack.
- Correct macOS resource/code layout and console-capable app entry point.
- Per-user defaults for fresh installations; stored destinations and previous install directories are preserved.

## 1.5.0

- Flat batches with a destination specific to the batch and stable collision-resistant filenames.
- Copy path and guarded native Windows file dragging for completed media.

## 1.4.0

- Local structured diagnostics with redaction, retention, reference IDs and offline CLI/MCP export.

## 1.3 series

- Spool identity, redesigned interface, reversible history cleanup, Retry failed and searchable library.
- Windowed Windows launcher and shared taskbar/shortcut identity.

## 1.2.0

- Isolated Spotify-track metadata matching against YouTube, with source provenance and audio tagging.

## 1.1.0

- Native desktop packaging, explicit output containers, folder picker, platform catalog, CLI and MCP.

These describe implemented features, not a guarantee that every upstream platform, account or target application works. See each release for exact build and verification evidence.
