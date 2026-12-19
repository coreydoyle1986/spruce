# Spruce 1.0.0

Spruce cleans up a media library and resolves duplicates. It scans Movies, TV Shows, Books, Music, Audiobooks, and Photos, shows what is ready and what needs a look, and moves discarded copies to trash so a change can be undone.

The same app runs as a NAS Docker service and as a standalone Windows or macOS desktop app. It is not a hosted service.

## Two-minute Docker setup

Works on UGREEN, Synology, QNAP, Unraid, Linux, Windows, and Mac, wherever Docker Compose can mount the library folders.

1. Copy this project onto the NAS or computer.
2. Copy the example environment file and set a session secret:

   ```bash
   cp .env.example .env
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   Put that value in `SPRUCE_SESSION_SECRET`.
3. Set `SPRUCE_BIND_ADDR` to the NAS address on your home network, for example `192.168.1.20`. Leave `127.0.0.1` only when you are trying it on the same computer.
4. Point the library folders at your collection. Existing Doyle AI libraries can keep the same paths:

   ```bash
   SPRUCE_LIBRARY_MOVIES_HOST=/volume1/Plex/Movies
   SPRUCE_LIBRARY_TV_HOST=/volume1/Plex/TV Shows
   SPRUCE_LIBRARY_BOOKS_HOST=/volume1/Kobo
   SPRUCE_LIBRARY_MUSIC_HOST=/volume1/Plex/Music
   SPRUCE_LIBRARY_AUDIOBOOKS_HOST=/volume1/Plex/Audiobooks
   SPRUCE_LIBRARY_PHOTOS_HOST=/volume1/Plex/Photos
   ```

5. Start it:

   ```bash
   docker compose up --build -d
   ```

6. Open `http://192.168.1.20:8490`, create the first account, then confirm the folders in Settings. Those paths are the folders inside the container, usually `/libraries/movies` and the matching mounts. Turn on **Writable** only for a library you want Spruce to rename. Photos stay rename-read-only; an exact duplicate can still be moved to trash when Photos is writable.

Do not forward port 8490 on the router.

## What the three sections do

- **Library** is one view with Movies, TV Shows, Books, Music, Audiobooks, and Photos. **Scan** reads the open tab and does not change files. **Rescan all** reads every configured library again. On a media tab a scan plans names and finds exact copies. On Photos it finds copies that match by bytes and photos that look alike. **Spruce it up** applies the ready names and cleanup for that tab. **Keep incoming**, **Keep existing**, and **Trash duplicate** move the discarded file into the library trash.
- **History** lists renames and trashed files. Undo one item or a selected batch.
- **Settings** saves folder paths and writable switches, optional TMDB and Hardcover keys (saved keys are never shown again), a full rescan, empty-folder cleanup, and database backup with an integrity check.

A scan or apply job shows the current stage, the file being worked on, `X / Y`, elapsed time, and Cancel. Cancel returns you to the same page.

## Existing Doyle AI libraries

Point Spruce at the same `/volume1/Plex/...` and `/volume1/Kobo` folders. Spruce reads those folders directly. Discarded files go to `.spruce-trash` inside the library. An older `.doyle-trash` folder is still skipped and can be restored.

Stop Doyle before you let Spruce rename the same folders.

## Windows

1. Download `Spruce-windows-x64.zip` from the release, or build it with `powershell -File packaging/build-windows.ps1`.
2. Unzip it and run `Spruce.exe`.
3. Spruce opens in your browser. Data is stored in `%LOCALAPPDATA%\Spruce`.
4. In Settings, type each library folder, for example `D:\Media\Movies`, and save. Turn on Writable only for a library you want Spruce to rename.

Spruce listens on `127.0.0.1`. If port 8490 is busy, it picks another free port. Quit from the tray icon when the tray is available, or stop the process.

## macOS

1. Download `Spruce-macos-arm64.zip` for Apple silicon or `Spruce-macos-x64.zip` for Intel, or build with `bash packaging/build-macos.sh`.
2. Unzip it and open `Spruce.app`.
3. Spruce opens in your browser. Data is stored in `~/Library/Application Support/Spruce`.
4. In Settings, type each library folder, for example `/Volumes/Media/Movies`, and save.

If macOS blocks the app because it is unsigned, open it from the Finder shortcut menu with Open.

## Local run without Docker

```bash
python -m pip install -c constraints.txt .
SPRUCE_DATA_DIR=./data SPRUCE_SESSION_SECRET=replace-with-a-long-random-token python -m spruce
```

Open `http://127.0.0.1:8490`.

On a Windows or Mac computer you can also run `spruce-desktop` after `python -m pip install -c constraints.txt ".[desktop]"`. That launcher stores data in the operating system's app folder and opens the browser.

## Tests

```bash
python -m pip install -c constraints.txt pytest
PYTHONPATH=src python -m pytest
```

`tests/test_no_library_names.py` checks that the application source does not hardcode a household's titles.

## Multi-arch image

The Dockerfile uses `python:3.12-slim-bookworm`, which publishes `linux/amd64` and `linux/arm64`. Build both with:

```bash
docker buildx build --platform linux/amd64,linux/arm64 -t spruce:1.0.0 .
```

## Release

A `v*` tag builds the multi-arch image `ghcr.io/<owner>/spruce` and the desktop bundles `Spruce-windows-x64.zip`, `Spruce-macos-arm64.zip`, and `Spruce-macos-x64.zip`.

## Release zip

```bash
bash scripts/package-release.sh
```

The zip does not include `.env` or a database.
