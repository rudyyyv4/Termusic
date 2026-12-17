# Termusic

A minimalist, terminal-based music player (TUI) written in Python. Built with a dark, transparent aesthetic, live CAVA audio spectrum, synced lyrics, YouTube downloading, automatic album and cover organization, Spotify-style shuffle, and a persistent settings modal.

## Features

* Automatic Album & Cover Organization & All Songs Playlist: Recursively scans ~/Music for audio files (.mp3, .flac, .wma, .ogg, .opus, .m4a, .aac, .wav), sidecar files (.lrc, .cue, .log, .m3u, .m3u8, .txt), and loose cover art (.jpg, .jpeg, .png, .webp), grouping tracks by metadata tags, safely avoiding overwrites, moving leftover covers into the covers directory, and providing an All Songs playlist at the top.
* Settings Panel (Ctrl+S): Opens a responsive settings modal persisted to ~/.config/termusic/settings.json with background and accent hex colors, Borderless UI toggle, surprise mode on startup, default playlist, default volume (with boost above 100%), configurable seek and volume steps, Deezer API delay, custom folder names, editable keybindings, clickable paths, and a Reset Defaults button.
* Clickable Paths to Clipboard: Clicking path fields (such as the music directory, config file, or info paths) copies the path to the clipboard using wl-copy, xclip, or xsel (with Textual clipboard fallback) and shows a confirmation notification.
* Spotify-Style Shuffle: Groups tracks by artist, album, or folder, shuffles each group independently, and distributes them with random jitter so tracks from the same artist or album do not cluster together.
* Playback Error Protection: Catches playback and file-loading errors (such as unsupported .wma codecs in miniaudio / just_playback), notifies the user, and advances to the next track instead of crashing.
* Album & Track Search (/): Search albums by album name or by a song title/artist inside them, jumping straight to the matching album and track.
* Deezer Auto-Tagging: Automatically cleans filenames and fetches missing Artist, Title, and Album metadata via the Deezer API, saving tags directly to your audio files.
* Live Audio Spectrum (CAVA): Creates an isolated PulseAudio/PipeWire virtual sink so the visualizer reacts only to Termusic's audio.
* Synced Lyrics (LRCLIB): Fetches time-synced lyrics on the fly and caches them locally as .lrc files for offline use. Toggle between the visualizer and lyrics anytime with Ctrl+L.
* Volume Boost, Visual Bar & Milestone Beeps: Adjust volume from 0% up to 200% (boosted above 100% via PulseAudio/PipeWire), complete with a visual volume bar and audio confirmation beeps at 100% (1 beep), 150% (2 beeps), and 200% (3 beeps).
* Built-in YouTube Downloader: Download .mp3 tracks directly from YouTube using yt-dlp and ffmpeg, with automatic Deezer tagging right after download.
* Theme Integration: Automatically reads colors from Omarchy (~/.config/omarchy/current/theme/colors.toml) with a built-in earth-toned fallback palette and custom hex overrides in settings.

## Dependencies & Requirements

System packages (Arch Linux):
* python
* yt-dlp
* ffmpeg (includes ffplay for volume milestone beeps)
* cava
* libpulse
* wl-clipboard or xclip (optional, for system clipboard path copying)
* git

Python packages (requirements.txt):
* textual
* just_playback
* mutagen

## Installation & Setup

Install system packages:

    sudo pacman -S python yt-dlp ffmpeg cava libpulse git

Clone repository:
    
    git clone https://github.com/rudyyyv4/Termusic.git ~/TerminalMusic
    cd ~/TerminalMusic
    

Create a virtual environment and install Python packages:
    
    python -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
    

Run:
    
    python Main.py
    

Global command (run `termusic` from anywhere):
    
    mkdir -p ~/.local/bin
    printf '#!/bin/bash\ncd ~/TerminalMusic\nsource venv/bin/activate\nexec python Main.py "$@"\n' > ~/.local/bin/termusic
    chmod +x ~/.local/bin/termusic
    

| Key | Action |
| :--- | :--- |
| `Space` | Play / Pause |
| `Enter` | Select Album / Play Track |
| `Esc` | Focus back to Albums / Playlists |
| `/` | Search Albums or Tracks |
| `>` / `<` | Next / Previous Track |
| `}` / `{` | Volume +5% / -5% (up to 200% boost) |
| `L` | Toggle Loop |
| `R` | Toggle Random (Shuffle) |
| `Ctrl+L` | Toggle Live Audio Spectrum / Synced Lyrics |
| `Ctrl+S` | Open Settings Panel (`~/.config/termusic/settings.json`) |
| `s` | Auto-tag untagged audio files via Deezer API |
| `a` | Add Playlist (in Albums) / Download from YouTube (in Tracks) |
| `d` | Delete selected Album or Track |
| `q` | Quit |
