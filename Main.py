import os
import re
import sys
import json
import shutil
import random
import subprocess
import tomllib
import atexit
import urllib.request
import urllib.parse
from pathlib import Path
from rich.markup import escape
from textual.app import App, ComposeResult
from textual.screen import ModalScreen
from textual.widgets import Header, Footer, ListView, ListItem, Label, Input, Button
from textual.containers import Horizontal, Vertical, Grid
from textual.binding import Binding
from just_playback import Playback
from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3NoHeaderError
from mutagen import File as MutagenFile

ALL_SONGS_PLAYLIST = "All Songs"
RANDOM_HISTORY_SIZE = 5
STATS_PATH = Path.home() / ".config" / "termusic" / "stats.json"


# Ścieżka do aktywnego motywu w Omarchy
OMARCHY_COLORS_PATH = Path.home() / ".config" / "omarchy" / "current" / "theme" / "colors.toml"

def load_strict_omarchy_colors():
    """Wczytuje kolory z Omarchy, a w razie braku pliku używa Twojej ziemistej palety wygenerowanej przez Aether."""
    fallback_colors = {
        "background": "transparent",
        "foreground": "#A8A890",
        "accent": "#F7DFB1",
        "color1": "#C3C67C",
        "color4": "#5E8B5A"
    }
    
    if not OMARCHY_COLORS_PATH.exists():
        return fallback_colors
        
    try:
        with open(OMARCHY_COLORS_PATH, "rb") as f:
            theme_data = tomllib.load(f)
            return {
                "background": "transparent",
                "foreground": theme_data.get("foreground", fallback_colors["foreground"]),
                "accent": theme_data.get("accent", fallback_colors["accent"]),
                "color1": theme_data.get("color1", theme_data.get("accent", fallback_colors["color1"])),
                "color4": theme_data.get("color4", theme_data.get("accent", fallback_colors["color4"]))
            }
    except Exception:
        return fallback_colors

COLORS = load_strict_omarchy_colors()


def clean_filename_for_search(filename: str) -> str:
    """Usuwa śmieci z nazw plików pobranych z YouTube przed wysłaniem zapytania do API."""
    name = filename
    name = re.sub(r"[\(\[].*?[\)\]]", "", name)
    name = re.sub(r"(?i)(snapyt\.app|y2mate\.com|official video|official audio|lyrics|hd|4k)", "", name)
    name = re.sub(r"[_-]+", " ", name)
    name = re.sub(r"(?<=[a-ząćęłńóśźż])(?=[A-ZĄĆĘŁŃÓŚŹŻ])", " ", name)
    return " ".join(name.split()).strip()


def fetch_deezer_metadata(query: str) -> dict | None:
    """Pyta darmowe API Deezera o metadane utworu."""
    if not query:
        return None
    try:
        encoded_q = urllib.parse.quote(query)
        url = f"https://api.deezer.com/search?q={encoded_q}&limit=1"
        req = urllib.request.Request(url, headers={"User-Agent": "Termusic/1.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
            tracks = data.get("data", [])
            if tracks:
                track = tracks[0]
                return {
                    "title": track.get("title", ""),
                    "artist": track.get("artist", {}).get("name", ""),
                    "album": track.get("album", {}).get("title", "")
                }
    except Exception:
        pass
    return None


def parse_lrc(lrc_text: str) -> list[tuple[float, str]]:
    """Parsuje tekst w formacie LRC na listę krotek (czas_w_sekundach, linijka)."""
    lines = []
    pattern = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")
    for raw_line in lrc_text.splitlines():
        match = pattern.match(raw_line.strip())
        if match:
            mins = int(match.group(1))
            secs = float(match.group(2))
            text = match.group(3).strip()
            if text:
                lines.append((mins * 60.0 + secs, text))
    return sorted(lines, key=lambda x: x[0])


def fetch_lrclib_lyrics(song_path: Path, artist: str, title: str) -> tuple[list[tuple[float, str]], list[str]]:
    """
    Szuka tekstu utworu: najpierw w lokalnym pliku .lrc, potem w LRCLIB API.
    Zwraca (synced_lines, plain_lines).
    """
    lrc_path = song_path.with_suffix(".lrc")
    if lrc_path.exists():
        try:
            content = lrc_path.read_text(encoding="utf-8")
            synced = parse_lrc(content)
            if synced:
                return synced, []
            return [], [l.strip() for l in content.splitlines() if l.strip()]
        except Exception:
            pass

    headers = {"User-Agent": "Termusic/1.0 (https://github.com/rudyyyv4/Termusic)"}
    data = None

    if artist and title:
        try:
            params = urllib.parse.urlencode({"artist_name": artist, "track_name": title})
            url = f"https://lrclib.net/api/get?{params}"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            data = None

    if not data:
        query = f"{artist} {title}".strip() if (artist or title) else clean_filename_for_search(song_path.stem)
        if query:
            try:
                params = urllib.parse.urlencode({"q": query})
                url = f"https://lrclib.net/api/search?{params}"
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=6) as resp:
                    results = json.loads(resp.read().decode("utf-8"))
                    if isinstance(results, list) and results:
                        data = next((r for r in results if r.get("syncedLyrics")), results[0])
            except Exception:
                data = None

    if not data:
        return [], []

    synced_raw = data.get("syncedLyrics")
    plain_raw = data.get("plainLyrics")

    if synced_raw:
        try:
            lrc_path.write_text(synced_raw, encoding="utf-8")
        except Exception:
            pass
        return parse_lrc(synced_raw), []

    if plain_raw:
        return [], [l.strip() for l in plain_raw.splitlines() if l.strip()]

    return [], []


def get_audio_duration(song_path: Path) -> float:
    """Zwraca długość utworu w sekundach."""
    try:
        audio = MutagenFile(str(song_path))
        if audio and getattr(audio, "info", None) and getattr(audio.info, "length", None):
            return float(audio.info.length)
    except Exception:
        pass
    return 0.0


def format_duration_hms(total_seconds: float) -> str:
    """Formatuje sekundy jako HH:MM:SS lub MM:SS."""
    sec = max(0, int(round(total_seconds)))
    hours, rem = divmod(sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def load_album_play_stats() -> dict:
    """Wczytuje licznik odtworzeń dla albumów."""
    try:
        if STATS_PATH.exists():
            data = json.loads(STATS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): int(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def save_album_play_stats(stats: dict) -> None:
    """Zapisuje licznik odtworzeń dla albumów."""
    try:
        STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATS_PATH.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


import re as _re

def _normalize_dedup_key(artist: str, title: str, stem: str = "") -> tuple[str, str]:
    """Normalizuje wykonawcę i tytuł do wykrywania duplikatów po autotagowaniu."""
    a = (artist or "").lower().strip()
    t = (title or stem or "").lower().strip()
    a = _re.sub(r"\s+", " ", a)
    t = _re.sub(r"\s*\((?:official|audio|video|lyrics|remaster(?:ed)?|live|hd|hq).*?\)", "", t)
    t = _re.sub(r"\s*\[(?:official|audio|video|lyrics|remaster(?:ed)?|live|hd|hq).*?\]", "", t)
    t = _re.sub(r"[^\w\s]", "", t)
    a = _re.sub(r"[^\w\s]", "", a)
    t = _re.sub(r"\s+", " ", t).strip()
    a = _re.sub(r"\s+", " ", a).strip()
    return (a, t)


def _file_quality_score(path: Path) -> tuple[int, int]:
    """Wyższy wynik = lepsza kopia (FLAC > MP3, a przy tym samym formacie większy plik)."""
    ext_rank = {".flac": 2, ".mp3": 1}.get(path.suffix.lower(), 0)
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return (ext_rank, size)


def remove_duplicate_audio_files(audio_files: list[Path]) -> int:
    """Usuwa duplikaty utworów na podstawie znormalizowanych tagów/nazw. Zwraca liczbę usuniętych plików."""
    seen: dict[tuple[str, str], Path] = {}
    removed = 0

    # Najpierw przetwarzamy najlepsze pliki, aby zachować najwyższą jakość
    ordered_files = sorted(audio_files, key=_file_quality_score, reverse=True)

    for file_path in ordered_files:
        if not file_path.exists():
            continue
        tags = read_audio_tags(file_path)
        key = _normalize_dedup_key(tags.get("artist", ""), tags.get("title", ""), file_path.stem)
        if not key[1]:
            continue

        if key not in seen:
            seen[key] = file_path
        else:
            keeper = seen[key]
            # Nie usuwaj jeśli z jakiegoś powodu wskazuje ten sam plik
            if keeper.resolve() == file_path.resolve():
                continue
            try:
                file_path.unlink()
                removed += 1
            except OSError:
                pass

    return removed


def _sanitize_folder_name(name: str) -> str:
    """Czyści nazwę folderu ze znaków niedozwolonych w systemie plików."""
    cleaned = _re.sub(r'[<>:"/\\|?*]+', "_", (name or "").strip())
    cleaned = _re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "Unsorted"


def organize_music_and_lrc_files(music_dir: Path) -> int:
    """Porządkuje piosenki, pliki .lrc/.cue/.log/.m3u/.m3u8 oraz okładki (.jpg/.jpeg/.png/.webp) w folderach."""
    if not music_dir.exists() or not music_dir.is_dir():
        return 0

    moved_count = 0
    audio_exts = {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"}
    sidecar_exts = {".lrc", ".cue", ".log", ".m3u", ".m3u8", ".txt"}
    image_exts = {".jpg", ".jpeg", ".png", ".webp"}
    skip_dirs = {"Covers", "Unsorted"}

    def _safe_move(src: Path, dst: Path) -> bool:
        if not src.exists() or not src.is_file():
            return False
        try:
            if src.resolve() == dst.resolve():
                return False
        except OSError:
            pass
        if dst.exists():
            # Jeśli plik o tej nazwie już istnieje w celu, nadaj unikalną nazwę zamiast pomijać lub nadpisywać
            stem, suf = dst.stem, dst.suffix
            idx = 1
            while True:
                cand = dst.with_name(f"{stem} ({idx}){suf}")
                if not cand.exists():
                    dst = cand
                    break
                idx += 1
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            return True
        except OSError:
            return False

    # 1. Przenosimy luzem leżące pliki audio do folderów wg tagu album / artist / Unsorted
    loose_audio = [
        f for f in music_dir.iterdir()
        if f.is_file() and f.suffix.lower() in audio_exts
    ]

    for audio_file in loose_audio:
        if not audio_file.exists():
            continue
        tags = read_audio_tags(audio_file) if "read_audio_tags" in globals() else {}
        folder_label = (
            (tags.get("album") or "").strip()
            or (tags.get("artist") or "").strip()
            or "Unsorted"
        )
        target_dir = music_dir / _sanitize_folder_name(folder_label)
        if _safe_move(audio_file, target_dir / audio_file.name):
            moved_count += 1

        for ext in (".lrc", ".cue"):
            for cand in (audio_file.with_suffix(ext), music_dir / f"{audio_file.stem}{ext}"):
                if cand.exists() and cand.is_file():
                    if _safe_move(cand, target_dir / cand.name):
                        moved_count += 1

    # 2. Dopasowujemy pozostałe luzem pliki .lrc / .cue / .log / .m3u / .m3u8 / .txt
    all_tracks = [
        f for f in music_dir.rglob("*")
        if f.is_file() and f.suffix.lower() in audio_exts and f.parent != music_dir
    ]
    stem_to_dirs: dict[str, list[Path]] = {}
    for tr in all_tracks:
        stem_to_dirs.setdefault(tr.stem.lower(), []).append(tr.parent)

    subdirs = [d for d in music_dir.iterdir() if d.is_dir() and d.name not in skip_dirs]

    loose_sidecars = [
        f for f in music_dir.iterdir()
        if f.is_file() and f.suffix.lower() in sidecar_exts
    ]
    for sc in loose_sidecars:
        target_dirs = stem_to_dirs.get(sc.stem.lower(), [])
        if not target_dirs:
            for sub in subdirs:
                if sub.name.lower() in sc.stem.lower():
                    target_dirs = [sub]
                    break
        if target_dirs:
            if _safe_move(sc, target_dirs[0] / sc.name):
                moved_count += 1

    # 3. Porządkujemy luźne okładki (.jpg/.jpeg/.png/.webp):
    # Najpierw szukamy podfolderu pasującego do nazwy pliku; jeśli brak, wrzucamy do folderu bez okładki albo do music_dir / "Covers"
    loose_images = [
        f for f in music_dir.iterdir()
        if f.is_file() and f.suffix.lower() in image_exts
    ]
    if loose_images:
        dirs_without_cover = [
            d for d in subdirs
            if not any(x.is_file() and x.suffix.lower() in image_exts for x in d.iterdir())
        ]
        for img in loose_images:
            matched_dir = None
            img_low = img.stem.lower()
            for sub in subdirs:
                sub_low = sub.name.lower()
                if len(sub_low) >= 3 and (sub_low in img_low or img_low in sub_low):
                    matched_dir = sub
                    break
            if matched_dir is None and dirs_without_cover:
                matched_dir = dirs_without_cover.pop(0)
            if matched_dir is None:
                matched_dir = music_dir / "Covers"

            if _safe_move(img, matched_dir / img.name):
                moved_count += 1

    return moved_count

def _order_playlists_user_first(playlists: dict, user_playlists: set[str] | list[str] | None = None) -> dict:
    """Układa słownik playlist tak, aby własne foldery/playlisty użytkownika były na samej górze (tuż po All Songs)."""
    user_list = list(dict.fromkeys(user_playlists or []))
    user_set = set(user_list)
    ordered: dict = {}

    all_songs_key = "All Songs" if "All Songs" in playlists else (ALL_SONGS_PLAYLIST if "ALL_SONGS_PLAYLIST" in globals() and ALL_SONGS_PLAYLIST in playlists else None)
    if all_songs_key is not None:
        ordered[all_songs_key] = playlists[all_songs_key]

    # Najpierw własne foldery/playlisty użytkownika w kolejności ich dodania
    for name in user_list:
        if name in playlists and name != all_songs_key:
            ordered[name] = playlists[name]

    # Następnie pozostałe foldery/playlisty
    for name, items in playlists.items():
        if name not in ordered:
            ordered[name] = items

    return ordered


import json as _json

SETTINGS_PATH = Path.home() / ".config" / "termusic" / "settings.json"

DEFAULT_SETTINGS: dict = {
    "bg_color": "#000000",
    "accent_color": "#6f4b46",
    "borderless_ui": False,
    "compact_mode": False,
    "start_in_surprise_mode": False,
    "default_playlist": "All Songs",
    "default_volume": 80,
    "volume_step": 5,
    "seek_step_seconds": 5,
    "default_bottom_view": "spectrum",
    "auto_organize_on_scan": True,
    "auto_dedup_on_tag": True,
    "unsorted_folder_name": "Unsorted",
    "covers_folder_name": "Covers",
    "deezer_delay_sec": 0.25,
    "show_technical_info": True,
    "key_settings": "ctrl+s",
    "key_autotag": "s",
    "key_search": "/",
    "key_add": "a",
    "key_delete": "d",
    "key_toggle_bottom": "ctrl+l",
    "key_vol_down": "{",
    "key_vol_up": "}",
    "key_pause": "space",
}


from datetime import datetime as _dt

STATS_PATH = Path.home() / ".config" / "termusic" / "listening_stats.json"


def load_listening_stats() -> dict[str, float]:
    """Wczytuje statystyki słuchania w sekundach dla poszczególnych lat (np. {'2026': 1234.5})."""
    try:
        if STATS_PATH.exists():
            data = _json.loads(STATS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cleaned: dict[str, float] = {}
                for yr, secs in data.items():
                    try:
                        cleaned[str(yr)] = max(0.0, float(secs))
                    except Exception:
                        pass
                return cleaned
    except Exception:
        pass
    return {}


def save_listening_stats(stats: dict[str, float]) -> None:
    """Zapisuje roczne statystyki słuchania do ~/.config/termusic/listening_stats.json."""
    try:
        STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {str(k): round(max(0.0, float(v)), 2) for k, v in sorted(stats.items())}
        STATS_PATH.write_text(_json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def render_yearly_minutes_block(stats: dict | None = None, fallback_seconds: float = 0.0) -> str:
    """Buduje listę odsłuchanych minut na rok w stylu Wrapped: '2026 - 1580 min', '2027 - 0 min'."""
    from datetime import datetime as _dt

    cur_year = str(_dt.now().year)
    merged: dict[str, float] = {}

    if isinstance(stats, dict):
        for yr, val in stats.items():
            yr_s = str(yr).strip()
            if yr_s.isdigit():
                try:
                    merged[yr_s] = max(0.0, float(val))
                except Exception:
                    pass

    if cur_year not in merged:
        merged[cur_year] = max(0.0, float(fallback_seconds or 0.0))

    lines = ["Yearly listening:"]
    for yr in sorted(merged.keys()):
        mins = int(round(merged[yr] / 60.0))
        lines.append(f"  {yr} - {mins} min")
    return "\n".join(lines)


def format_yearly_wrapped_lines(stats: dict[str, float]) -> list[str]:
    """Zwraca listę linii w stylu Wrapped: '2026 - 142 min' (z uwzględnieniem bieżącego roku)."""
    current_year = str(_dt.now().year)
    merged = dict(stats or {})
    if current_year not in merged:
        merged[current_year] = 0.0
    lines: list[str] = []
    for yr in sorted(merged.keys()):
        mins = int(round(max(0.0, float(merged[yr])) / 60.0))
        lines.append(f"{yr} - {mins} min")
    return lines


import random as _random


def spotify_like_shuffle(songs: list[dict]) -> list[dict]:
    """Rozprasza utwory po grupach (artysta/album/folder) z losowym jitterem — w stylu algorytmu Spotify."""
    if len(songs) <= 1:
        return list(songs)

    groups: dict[str, list[dict]] = {}
    for s in songs:
        key = (
            str(s.get("artist") or "").strip()
            or str(s.get("album") or "").strip()
            or str(Path(str(s.get("path", ""))).parent.name).strip()
            or "Unknown"
        ).lower()
        groups.setdefault(key, []).append(s)

    scored: list[tuple[float, dict]] = []
    for _, bucket in groups.items():
        items = list(bucket)
        _random.shuffle(items)
        n = len(items)
        offset = _random.random()
        for idx, item in enumerate(items):
            # Równomierne rozłożenie pozycji w obrębie grupy + lekki losowy jitter
            jitter = (_random.random() - 0.1) * 0.2
            pos = ((offset + idx + jitter) / max(1, n))
            scored.append((pos, item))

    scored.sort(key=lambda pair: pair[0])
    return [item for _, item in scored]


def load_termusic_settings() -> dict:
    """Wczytuje ustawienia użytkownika z ~/.config/termusic/settings.json."""
    merged = dict(DEFAULT_SETTINGS)
    try:
        if SETTINGS_PATH.exists():
            data = _json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if k in merged:
                        merged[k] = v
    except Exception:
        pass
    return merged


def save_termusic_settings(settings: dict) -> None:
    """Zapisuje ustawienia użytkownika do ~/.config/termusic/settings.json."""
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: settings.get(k, v) for k, v in DEFAULT_SETTINGS.items()}
        SETTINGS_PATH.write_text(_json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def read_audio_tags(song_path: Path) -> dict:
    """Odczytuje tagi (title, artist, album) z MP3 oraz FLAC."""
    try:
        audio = MutagenFile(str(song_path), easy=True)
        if not audio:
            return {"title": "", "artist": "", "album": ""}
        title = (audio.get("title") or [""])[0].strip()
        artist = (audio.get("artist") or [""])[0].strip()
        album = (audio.get("album") or [""])[0].strip()
        return {"title": title, "artist": artist, "album": album}
    except Exception:
        return {"title": "", "artist": "", "album": ""}


def write_audio_tags(song_path: Path, title: str, artist: str, album: str) -> bool:
    """Zapisuje tagi do MP3 oraz FLAC."""
    try:
        audio = MutagenFile(str(song_path), easy=True)
        if audio is None:
            if song_path.suffix.lower() == ".mp3":
                try:
                    audio = EasyID3(str(song_path))
                except ID3NoHeaderError:
                    audio = EasyID3()
                    audio.save(str(song_path))
                    audio = EasyID3(str(song_path))
            else:
                return False
        if title:
            audio["title"] = [title] if isinstance(audio.get("title"), list) else title
        if artist:
            audio["artist"] = [artist] if isinstance(audio.get("artist"), list) else artist
        if album:
            audio["album"] = [album] if isinstance(audio.get("album"), list) else album
        audio.save()
        return True
    except Exception:
        return False

class SearchAlbumModal(ModalScreen[tuple[str | None, Path | None]]):
    """Wyszukuje album po nazwie albumu albo po utworze (tytuł / wykonawca / plik)."""
    CSS = f"""
    SearchAlbumModal {{ align: center middle; background: rgba(0, 0, 0, 0.75); }}
    #search-dialog {{ width: 62; height: 18; background: #000000; border: solid {COLORS.get('color4')}; padding: 1; }}
    #search-dialog > Label {{ text-style: bold; color: {COLORS.get('accent')}; margin-bottom: 1; }}
    Input {{ border: tall {COLORS.get('color4')}; background: transparent; color: {COLORS.get('foreground')}; margin-bottom: 1; }}
    #search-results {{ height: 1fr; border: none; background: transparent; }}
    #search-results > ListItem {{ padding: 0 1; color: {COLORS.get('foreground')}; }}
    #search-results > ListItem.--highlight {{ background: transparent; color: {COLORS.get('accent')}; text-style: bold; }}
    """

    def __init__(self, playlists: dict):
        super().__init__()
        self.playlists = playlists
        self.matches: list[tuple[str, Path | None, str]] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="search-dialog"):
            yield Label("Search album or song inside album:")
            yield Input(placeholder="Type album name or song title...", id="search-input")
            yield ListView(id="search-results")

    def on_mount(self) -> None:
        self.query_one("#search-input", Input).focus()
        self.update_matches("")

    def on_input_changed(self, event: Input.Changed) -> None:
        self.update_matches(event.value.strip().lower())

    def update_matches(self, query: str) -> None:
        results_view = self.query_one("#search-results", ListView)
        results_view.clear()
        self.matches.clear()

        for album_name, songs in self.playlists.items():
            if album_name == ALL_SONGS_PLAYLIST:
                continue

            album_match = not query or (query in album_name.lower())
            matched_song = None

            if query:
                for song in songs:
                    haystack = f"{song.get('display', '')} {song.get('title', '')} {song.get('artist', '')} {song['path'].stem}".lower()
                    if query in haystack:
                        matched_song = song
                        break

            if album_match or matched_song:
                if matched_song and not album_match:
                    label = f"{album_name}  [song: {matched_song['display']}]"
                    song_path = matched_song["path"]
                else:
                    label = f"{album_name} ({len(songs)} tracks)"
                    song_path = matched_song["path"] if matched_song else None

                self.matches.append((album_name, song_path, label))
                results_view.append(ListItem(Label(escape(label))))

        if results_view.children:
            results_view.index = 0

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.matches:
            idx = self.query_one("#search-results", ListView).index or 0
            if 0 <= idx < len(self.matches):
                album_name, song_path, _ = self.matches[idx]
                self.dismiss((album_name, song_path))
                return
        self.dismiss((None, None))

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        idx = event.list_view.index
        if idx is not None and 0 <= idx < len(self.matches):
            album_name, song_path, _ = self.matches[idx]
            self.dismiss((album_name, song_path))

    def key_escape(self) -> None:
        self.dismiss((None, None))


class InfoModal(ModalScreen[None]):
    CSS = f"""
    InfoModal {{ align: center middle; background: rgba(0, 0, 0, 0.78); }}
    #info-dialog {{ width: 64; height: auto; max-height: 24; background: #000000; border: solid {COLORS.get('color4')}; padding: 1 2; }}
    #info-title {{ text-style: bold; color: {COLORS.get('accent')}; margin-bottom: 1; }}
    #info-body {{ color: {COLORS.get('foreground')}; margin-bottom: 1; }}
    #info-hint {{ color: {COLORS.get('color1')}; text-align: right; }}
    """

    def __init__(self, title: str, body: str):
        super().__init__()
        self.info_title = title
        self.info_body = body

    def compose(self) -> ComposeResult:
        with Vertical(id="info-dialog"):
            yield Label(escape(self.info_title), id="info-title")
            yield Label(self.info_body, id="info-body")
            yield Label("[Enter / Esc / q] Close", id="info-hint")

    def on_key(self, event) -> None:
        if event.key in ("enter", "escape", "q"):
            self.dismiss(None)


class AddPlaylistModal(ModalScreen[str]):
    CSS = f"""
    AddPlaylistModal {{ align: center middle; background: rgba(0, 0, 0, 0.7); }}
    #dialog {{ width: 45; height: 7; background: #000000; border: solid {COLORS.get('color4')}; padding: 1; align: center middle; }}
    #dialog > Label {{ text-style: bold; color: {COLORS.get('accent')}; margin-bottom: 1; }}
    Input {{ border: tall {COLORS.get('color4')}; background: transparent; color: {COLORS.get('foreground')}; }}
    """
    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Enter playlist name:")
            yield Input(placeholder="My Awesome Playlist", id="playlist-input")
    def on_mount(self) -> None: self.query_one("#playlist-input").focus()
    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() if event.value.strip() else "")


class DownloadYoutubeModal(ModalScreen[str]):
    CSS = f"""
    DownloadYoutubeModal {{ align: center middle; background: rgba(0, 0, 0, 0.7); }}
    #dialog-yt {{ width: 60; height: 7; background: #000000; border: solid {COLORS.get('color4')}; padding: 1; align: center middle; }}
    #dialog-yt > Label {{ text-style: bold; color: {COLORS.get('accent')}; margin-bottom: 1; }}
    Input {{ border: tall {COLORS.get('color4')}; background: transparent; color: {COLORS.get('foreground')}; }}
    """
    def compose(self) -> ComposeResult:
        with Vertical(id="dialog-yt"):
            yield Label("Enter YouTube Link:")
            yield Input(placeholder="https://www.youtube.com/watch?v=...", id="yt-input")
    def on_mount(self) -> None: self.query_one("#yt-input").focus()
    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() if event.value.strip() else "")


class DeleteConfirmModal(ModalScreen[bool]):
    CSS = f"""
    DeleteConfirmModal {{ align: center middle; background: rgba(0, 0, 0, 0.7); }}
    #confirm-dialog {{ width: 50; height: 8; background: #000000; border: solid {COLORS.get('color4')}; padding: 1; align: center middle; }}
    #confirm-dialog > Label {{ text-align: center; text-style: bold; color: {COLORS.get('foreground')}; margin-bottom: 1; }}
    #button-row {{ height: 3; align: center middle; }}
    Button {{ margin: 0 1; width: 12; }}
    #btn-yes {{ background: {COLORS.get('color1')}; color: #000000; }}
    #btn-no {{ background: {COLORS.get('color4')}; color: #000000; }}
    """
    def __init__(self, item_name: str, is_song: bool = False):
        super().__init__()
        self.item_name = item_name
        self.is_song = is_song
    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-dialog"):
            item_type = "song" if self.is_song else "album/playlist"
            yield Label(f"Are you sure you want to delete\n{item_type} '{self.item_name}'?")
            with Horizontal(id="button-row"):
                yield Button("Yes", id="btn-yes")
                yield Button("No", id="btn-no")
    def on_mount(self) -> None: self.query_one("#btn-no").focus()
    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-yes": self.dismiss(True)
        elif event.button.id == "btn-no": self.dismiss(False)



from textual.screen import ModalScreen
from textual.containers import Vertical, Horizontal, Grid
from textual.widgets import Button, Input, Label, Select, Switch, Static


from textual.screen import ModalScreen
from textual.containers import Vertical, Horizontal, VerticalScroll
from textual.widgets import Button, Input, Label, Select, Switch


from textual.screen import ModalScreen
from textual.containers import Vertical, Horizontal, VerticalScroll
from textual.widgets import Button, Input, Label, Select, Switch


def copy_path_to_clipboard(path_value: str | Path, app=None) -> bool:
    """Kopiuje podaną ścieżkę do schowka systemowego (Wayland/X11) oraz Textuala."""
    text = str(path_value)
    if not text:
        return False

    # 1. Schowek wbudowany w Textual (jeśli aplikacja jest dostępna)
    if app is not None and hasattr(app, "copy_to_clipboard"):
        try:
            app.copy_to_clipboard(text)
        except Exception:
            pass

    # 2. Narzędzia systemowe w Linuxie (Wayland -> X11)
    candidates = [
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ]
    for cmd in candidates:
        if shutil.which(cmd[0]):
            try:
                proc = subprocess.run(
                    cmd,
                    input=text.encode("utf-8"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
                if proc.returncode == 0:
                    return True
            except Exception:
                continue

    return bool(app is not None and hasattr(app, "copy_to_clipboard"))


class ClickablePathButton(Button):
    """Przycisk wyświetlający ścieżkę, który po kliknięciu kopiuje ją do schowka."""

    def __init__(self, path_str: str, id: str | None = None, classes: str | None = None) -> None:
        super().__init__(label=path_str, id=id, classes=classes)
        self.path_str = path_str

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        ok = copy_path_to_clipboard(self.path_str, app=self.app)
        if hasattr(self.app, "notify"):
            if ok:
                self.app.notify(f"Copied path: {self.path_str}")
            else:
                self.app.notify(f"Path: {self.path_str} (install wl-copy or xclip for system clipboard)")


class SettingsModal(ModalScreen[dict | None]):
    """Panel ustawień Termusic otwierany przez Ctrl+S."""

    DEFAULT_CSS = """
    SettingsModal {
        align: center middle;
        background: rgba(0, 0, 0, 0.78);
    }
    #settings-dialog {
        width: 94%;
        max-width: 118;
        height: 90%;
        max-height: 48;
        border: round #4c7c59;
        background: #050505;
        padding: 1 2;
    }
    #settings-title {
        text-style: bold;
        margin-bottom: 1;
    }
    #settings-scroll {
        height: 1fr;
    }
    .settings-row {
        height: 3;
        align: left middle;
        margin-bottom: 1;
    }
    .settings-cell {
        width: 1fr;
        height: 3;
        align: left middle;
        padding-right: 2;
    }
    .settings-label {
        width: 20;
        padding-right: 1;
    }
    .settings-input {
        width: 1fr;
        min-width: 10;
    }
    .settings-path-row {
        height: 3;
        align: left middle;
        margin-bottom: 1;
    }
    .settings-path-label {
        width: 20;
        padding-right: 1;
    }
    .settings-path-btn {
        width: 1fr;
        height: 3;
        min-width: 20;
        content-align: left middle;
        border: round #4c7c59;
        background: transparent;
        padding: 0 1;
    }
    #settings-buttons {
        height: 3;
        margin-top: 1;
        align: left middle;
    }
    #settings-spacer {
        width: 1fr;
    }
    #settings-buttons Button {
        margin-left: 1;
    }
    #btn-reset-settings {
        margin-left: 0;
        background: #8f1d1d;
        color: #ffffff;
        border: round #d93838;
    }
    #btn-reset-settings:hover {
        background: #b32424;
    }
    """

    def __init__(self, current_settings: dict, playlist_names: list[str] | None = None, active_border_color: str | None = None) -> None:
        super().__init__()
        self.current_settings = dict(DEFAULT_SETTINGS)
        self.current_settings.update(current_settings or {})
        names = list(dict.fromkeys(["All Songs"] + (playlist_names or [])))
        self.playlist_choices = [(n, n) for n in names]
        self.active_border_color = active_border_color

    def on_mount(self) -> None:
        border_col = self.active_border_color or self.current_settings.get("accent_color")
        bg_col = self.current_settings.get("bg_color") or "#050505"
        try:
            dlg = self.query_one("#settings-dialog")
            dlg.styles.background = bg_col
            if border_col:
                cur_style = dlg.styles.border[0] if dlg.styles.border else "round"
                if cur_style != "none":
                    dlg.styles.border = (cur_style, border_col)
        except Exception:
            pass

    def compose(self):
        s = self.current_settings
        music_path_str = str(getattr(self.app, "music_dir", Path.home() / "Music"))
        config_path_str = str(SETTINGS_PATH)

        with Vertical(id="settings-dialog"):
            yield Label("⚙  TERMUSIC SETTINGS (Ctrl+S)", id="settings-title")

            with VerticalScroll(id="settings-scroll"):
                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Bg hex:", classes="settings-label")
                        yield Input(value=str(s.get("bg_color", "#000000")), id="set-bg-color", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Accent hex:", classes="settings-label")
                        yield Input(value=str(s.get("accent_color", "#6f4b46")), id="set-accent-color", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Surprise on start:", classes="settings-label")
                        yield Switch(value=bool(s.get("start_in_surprise_mode", False)), id="set-surprise-start")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Auto-organize:", classes="settings-label")
                        yield Switch(value=bool(s.get("auto_organize_on_scan", True)), id="set-auto-organize")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Auto-dedup tag:", classes="settings-label")
                        yield Switch(value=bool(s.get("auto_dedup_on_tag", True)), id="set-auto-dedup")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Borderless UI:", classes="settings-label")
                        yield Switch(value=bool(s.get("borderless_ui", False)), id="set-borderless")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Default vol:", classes="settings-label")
                        yield Input(value=str(s.get("default_volume", 80)), id="set-volume", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Seek step (s):", classes="settings-label")
                        yield Input(value=str(s.get("seek_step_seconds", 5)), id="set-seek-step", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Vol step (%):", classes="settings-label")
                        yield Input(value=str(s.get("volume_step", 5)), id="set-vol-step", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Deezer delay (s):", classes="settings-label")
                        yield Input(value=str(s.get("deezer_delay_sec", 0.25)), id="set-deezer-delay", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Unsorted dir:", classes="settings-label")
                        yield Input(value=str(s.get("unsorted_folder_name", "Unsorted")), id="set-unsorted-dir", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Covers dir:", classes="settings-label")
                        yield Input(value=str(s.get("covers_folder_name", "Covers")), id="set-covers-dir", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Default list:", classes="settings-label")
                        yield Select(
                            options=self.playlist_choices,
                            value=str(s.get("default_playlist", "All Songs")) if any(x[1] == str(s.get("default_playlist", "All Songs")) for x in self.playlist_choices) else "All Songs",
                            id="set-default-playlist",
                            classes="settings-input",
                        )
                    with Horizontal(classes="settings-cell"):
                        yield Label("Bottom view:", classes="settings-label")
                        yield Select(
                            options=[("Spectrum", "spectrum"), ("Lyrics", "lyrics")],
                            value=str(s.get("default_bottom_view", "spectrum")),
                            id="set-bottom-view",
                            classes="settings-input",
                        )

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Settings:", classes="settings-label")
                        yield Input(value=str(s.get("key_settings", "ctrl+s")), id="set-key-settings", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Auto-Tag:", classes="settings-label")
                        yield Input(value=str(s.get("key_autotag", "s")), id="set-key-autotag", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Search:", classes="settings-label")
                        yield Input(value=str(s.get("key_search", "/")), id="set-key-search", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Add/YT:", classes="settings-label")
                        yield Input(value=str(s.get("key_add", "a")), id="set-key-add", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Delete:", classes="settings-label")
                        yield Input(value=str(s.get("key_delete", "d")), id="set-key-delete", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Lyrics/Spec:", classes="settings-label")
                        yield Input(value=str(s.get("key_toggle_bottom", "ctrl+l")), id="set-key-toggle-bottom", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Vol -:", classes="settings-label")
                        yield Input(value=str(s.get("key_vol_down", "{")), id="set-key-vol-down", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Vol +:", classes="settings-label")
                        yield Input(value=str(s.get("key_vol_up", "}")), id="set-key-vol-up", classes="settings-input")

                with Horizontal(classes="settings-row"):
                    with Horizontal(classes="settings-cell"):
                        yield Label("Key Pause:", classes="settings-label")
                        yield Input(value=str(s.get("key_pause", "space")), id="set-key-pause", classes="settings-input")
                    with Horizontal(classes="settings-cell"):
                        yield Label("", classes="settings-label")

                with Horizontal(classes="settings-path-row"):
                    yield Label("Music dir:", classes="settings-path-label")
                    yield ClickablePathButton(music_path_str, classes="settings-path-btn")

                with Horizontal(classes="settings-path-row"):
                    yield Label("Config file:", classes="settings-path-label")
                    yield ClickablePathButton(config_path_str, classes="settings-path-btn")

            with Horizontal(id="settings-buttons"):
                yield Button("Reset Defaults", id="btn-reset-settings", variant="error")
                yield Static("", id="settings-spacer")
                yield Button("Cancel", id="btn-cancel-settings")
                yield Button("Save", id="btn-save-settings", variant="primary")

    def _safe_int(self, widget_id: str, fallback: int, min_v: int, max_v: int) -> int:
        try:
            val = int(self.query_one(f"#{widget_id}", Input).value.strip())
            return max(min_v, min(max_v, val))
        except Exception:
            return fallback

    def _safe_float(self, widget_id: str, fallback: float, min_v: float, max_v: float) -> float:
        try:
            val = float(self.query_one(f"#{widget_id}", Input).value.strip().replace(",", "."))
            return max(min_v, min(max_v, val))
        except Exception:
            return fallback

    def _safe_hex(self, widget_id: str, fallback: str) -> str:
        raw = self.query_one(f"#{widget_id}", Input).value.strip()
        if raw.startswith("#") and len(raw) in (4, 7):
            return raw
        return fallback

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-cancel-settings":
            self.dismiss(None)
        elif bid == "btn-reset-settings":
            self.dismiss(dict(DEFAULT_SETTINGS))
        elif bid == "btn-save-settings":
            updated = dict(self.current_settings)
            updated["bg_color"] = self._safe_hex("set-bg-color", DEFAULT_SETTINGS["bg_color"])
            updated["accent_color"] = self._safe_hex("set-accent-color", DEFAULT_SETTINGS["accent_color"])
            updated["start_in_surprise_mode"] = self.query_one("#set-surprise-start", Switch).value
            updated["auto_organize_on_scan"] = self.query_one("#set-auto-organize", Switch).value
            updated["auto_dedup_on_tag"] = self.query_one("#set-auto-dedup", Switch).value
            updated["borderless_ui"] = self.query_one("#set-borderless", Switch).value
            updated["default_volume"] = self._safe_int("set-volume", DEFAULT_SETTINGS["default_volume"], 0, 200)
            updated["seek_step_seconds"] = self._safe_int("set-seek-step", DEFAULT_SETTINGS["seek_step_seconds"], 1, 120)
            updated["volume_step"] = self._safe_int("set-vol-step", DEFAULT_SETTINGS["volume_step"], 1, 50)
            updated["deezer_delay_sec"] = self._safe_float("set-deezer-delay", DEFAULT_SETTINGS["deezer_delay_sec"], 0.0, 5.0)
            updated["unsorted_folder_name"] = self.query_one("#set-unsorted-dir", Input).value.strip() or "Unsorted"
            updated["covers_folder_name"] = self.query_one("#set-covers-dir", Input).value.strip() or "Covers"

            pl_val = self.query_one("#set-default-playlist", Select).value
            if pl_val and pl_val != Select.BLANK:
                updated["default_playlist"] = str(pl_val)

            def _key_val(wid: str, default_k: str) -> str:
                try:
                    v = self.query_one(f"#{wid}", Input).value.strip()
                    return v if v else default_k
                except Exception:
                    return default_k

            updated["key_settings"] = _key_val("set-key-settings", DEFAULT_SETTINGS["key_settings"])
            updated["key_autotag"] = _key_val("set-key-autotag", DEFAULT_SETTINGS["key_autotag"])
            updated["key_search"] = _key_val("set-key-search", DEFAULT_SETTINGS["key_search"])
            updated["key_add"] = _key_val("set-key-add", DEFAULT_SETTINGS["key_add"])
            updated["key_delete"] = _key_val("set-key-delete", DEFAULT_SETTINGS["key_delete"])
            updated["key_toggle_bottom"] = _key_val("set-key-toggle-bottom", DEFAULT_SETTINGS["key_toggle_bottom"])
            updated["key_vol_down"] = _key_val("set-key-vol-down", DEFAULT_SETTINGS["key_vol_down"])
            updated["key_vol_up"] = _key_val("set-key-vol-up", DEFAULT_SETTINGS["key_vol_up"])
            updated["key_pause"] = _key_val("set-key-pause", DEFAULT_SETTINGS["key_pause"])

            bv_val = self.query_one("#set-bottom-view", Select).value
            if bv_val and bv_val != Select.BLANK:
                updated["default_bottom_view"] = str(bv_val)

            self.dismiss(updated)


class Termusic(App):
    CSS = f"""
    App, Screen {{ background: transparent; }}
    * {{ scrollbar-size: 0 0; background: transparent; }} 
    
    #layout {{ height: 1fr; background: transparent; }}
    #left-sidebar {{ width: 1fr; height: 100%; grid-size: 1 2; grid-rows: 1fr 1fr; grid-gutter: 0; background: transparent; }}
    
    /* Ujednolicone ramki i ciasne marginesy w lewej kolumnie */
    .column {{ border: solid {COLORS.get('color4')}; background: transparent; margin: 1; padding: 1; }}
    #playlists-container {{ margin: 1 1 0 1; }}
    #visualizer-container {{ margin: 0 1 1 1; align: center bottom; background: transparent; }}
    #songs-container {{ width: 1fr; height: 100%; background: transparent; }}
    
    /* Kontener dolny */
    #now-playing-container {{ height: 5; border: solid {COLORS.get('color4')}; background: transparent; margin: 0 1 1 1; padding: 0 1; }}
    
    /* Słupki audio i tryb Lyrics */
    #visualizer-display {{ color: {COLORS.get('color1')}; text-align: center; width: 100%; height: 100%; content-align: center bottom; background: transparent; }}
    #visualizer-display.lyrics-mode {{ color: {COLORS.get('foreground')}; content-align: center middle; }}
    
    #top-meta-row {{ layout: grid; grid-size: 2 1; grid-columns: 1fr auto; width: 100%; height: 1; background: transparent; }}
    #modes-row {{ height: 1; width: 100%; text-align: left; text-style: bold; color: {COLORS.get('foreground')}; background: transparent; }}
    #volume-box {{ layout: horizontal; width: auto; height: 1; align: right middle; background: transparent; }}
    #volume-bar {{ width: 22; height: 1; text-align: right; color: {COLORS.get('foreground')}; background: transparent; }}
    #volume-display {{ width: auto; height: 1; margin-left: 1; text-align: right; text-style: bold; color: {COLORS.get('accent')}; background: transparent; }}
    
    #status-row {{ layout: grid; grid-size: 1 1; width: 100%; height: 1; background: transparent; }}
    #now-playing {{ text-align: center; text-style: bold; color: {COLORS.get('accent')}; width: 100%; background: transparent; }}
    
    #custom-progress-bar {{ width: 100%; height: 1; background: transparent; color: {COLORS.get('foreground')}; text-align: center; }}
    
    ListView {{ background: transparent; }}
    ListView > ListItem {{ padding: 0 1; border-left: tall transparent; background: transparent; color: {COLORS.get('foreground')}; }}
    ListView > ListItem.--highlight {{ background: transparent; color: {COLORS.get('foreground')}; text-style: bold; }}
    
    .active-item {{ 
        background: transparent !important; 
        border-left: tall {COLORS.get('color1')} !important; 
        color: {COLORS.get('foreground')} !important; 
        text-style: bold !important; 
    }}
    
    Header {{ background: transparent; color: {COLORS.get('accent')}; }}
    Footer {{ background: transparent; color: {COLORS.get('foreground')}; }}
    """

    BINDINGS = [
        ("ctrl+s", "open_settings", "Settings"),
        Binding("q", "quit", "Quit"),
        Binding("space", "toggle_pause", "Pause/Play"),
        Binding("escape", "back_to_playlists", "Back"),
        Binding("{", "volume_down", "Vol -5%"),
        Binding("}", "volume_up", "Vol +5%"),
        Binding("a", "add_or_download", "Add/YT"),
        Binding("d", "delete_item", "Delete"),
        Binding("s", "auto_tag_deezer", "Auto-Tag"),
        Binding("slash", "search_albums", "Search"),
        Binding("ctrl+l", "toggle_visualizer_mode", "Lyrics/Spec"),
        Binding("I", "show_albums_info", "Albums Info"),
        Binding("ctrl+i", "show_playlist_info", "Playlist Info"),
        Binding("question_mark", "surprise_mode", "Surprise"),
        Binding("left_square_bracket", "seek_backward", "Seek -5s"),
        Binding("right_square_bracket", "seek_forward", "Seek +5s"),
        Binding(">", "next_song", "Next"),
        Binding("<", "prev_song", "Prev"),
        Binding("L", "toggle_loop", "Loop"),
        Binding("R", "toggle_random", "Random"),
    ]

    def __init__(self):
        self.listening_stats = load_listening_stats()
        self._last_tick_ts: float | None = None
        self._last_tick_pos: float | None = None
        self._stats_save_accum: float = 0.0
        super().__init__()
        self.music_dir = Path.home() / "Music"
        self.playlists = {}
        self.user_playlists: list[str] = []
        self.active_playlist = None
        self.current_song_index = -1
        self.active_song_name = "music"
        self.active_song_path = None
        
        self.show_lyrics = False
        self.synced_lyrics = []
        self.plain_lyrics = []
        self.lyrics_status = "Play a song to load lyrics"
        
        self.setup_isolated_audio()
        
        self.playback = Playback()
        self.volume = 1.0
        self.max_volume = 2.0
        self.last_beep_pct = None
        self.is_loop_active = False
        self.is_random_active = False
        self.random_history_size = RANDOM_HISTORY_SIZE
        self.recent_random_paths: list[Path] = []
        self.album_play_stats = load_album_play_stats()
        self.spectrum_buffer = []
        self.cava_process = None
        self.scan_music()

    def setup_isolated_audio(self) -> None:
        self.pa_sink_id = None
        self.pa_loopback_id = None
        try:
            sink_proc = subprocess.run(
                ["pactl", "load-module", "module-null-sink", "sink_name=TerminalMusicSink", "sink_properties=device.description=TerminalMusic"],
                capture_output=True, text=True, check=True
            )
            self.pa_sink_id = sink_proc.stdout.strip()

            loop_proc = subprocess.run(
                ["pactl", "load-module", "module-loopback", "source=TerminalMusicSink.monitor"],
                capture_output=True, text=True, check=True
            )
            self.pa_loopback_id = loop_proc.stdout.strip()

            os.environ["PULSE_SINK"] = "TerminalMusicSink"
            atexit.register(self.cleanup_isolated_audio)
        except Exception:
            pass

    def cleanup_isolated_audio(self) -> None:
        if getattr(self, 'pa_sink_id', None):
            subprocess.run(["pactl", "unload-module", self.pa_sink_id], stderr=subprocess.DEVNULL)
            self.pa_sink_id = None
        if getattr(self, 'pa_loopback_id', None):
            subprocess.run(["pactl", "unload-module", self.pa_loopback_id], stderr=subprocess.DEVNULL)
            self.pa_loopback_id = None

    def scan_music(self) -> None:
        if not self.music_dir.exists():
            self.music_dir.mkdir(parents=True, exist_ok=True)
        organize_music_and_lrc_files(self.music_dir)
            
        grouped = {}
        all_tracks = []

        for path in sorted(self.music_dir.iterdir()):
            if path.is_dir() and not any(x.suffix.lower() in {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"} for x in path.glob("*")):
                grouped[path.name] = []

        for mp3_path in sorted(x for x in self.music_dir.rglob("*") if x.suffix.lower() in {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"}):
            tags = read_audio_tags(mp3_path)
            album = tags["album"]
            artist = tags["artist"]
            title = tags["title"]
            
            if not album:
                album = mp3_path.parent.name if mp3_path.parent != self.music_dir else "Unsorted"
                
            if artist and title:
                display = f"{artist} - {title}"
            elif title:
                display = title
            else:
                display = mp3_path.stem
                
            track_entry = {
                "path": mp3_path,
                "display": display,
                "title": title,
                "artist": artist,
                "album": album
            }
            grouped.setdefault(album, []).append(track_entry)
            all_tracks.append(track_entry)

        sorted_albums = {
            k: sorted(v, key=lambda x: x["display"].lower())
            for k, v in sorted(grouped.items(), key=lambda item: item[0].lower())
        }

        ordered_playlists = {}
        if all_tracks:
            ordered_playlists[ALL_SONGS_PLAYLIST] = sorted(all_tracks, key=lambda x: x["display"].lower())
        ordered_playlists.update(sorted_albums)
        self.playlists = ordered_playlists
        for _u_name in getattr(self, "user_playlists", []):
            if _u_name and _u_name not in self.playlists:
                self.playlists[_u_name] = grouped.get(_u_name, [])
        self.playlists = _order_playlists_user_first(self.playlists, getattr(self, 'user_playlists', []))

    def action_search_albums(self) -> None:
        """Otwiera wyszukiwarkę albumów po nazwie albumu lub po utworze."""
        def on_search_done(result: tuple[str | None, Path | None]) -> None:
            album_name, song_path = result
            if not album_name or album_name not in self.playlists:
                return

            playlist_names = list(self.playlists.keys())
            self.active_playlist = album_name
            self.load_songs_to_ui(album_name)

            playlist_list = self.query_one("#playlist-list", ListView)
            if album_name in playlist_names:
                playlist_list.index = playlist_names.index(album_name)

            songs = self.playlists.get(album_name, [])
            target_song_idx = 0
            if song_path is not None:
                for idx, s in enumerate(songs):
                    if s["path"] == song_path:
                        target_song_idx = idx
                        break

            self.update_active_highlight()
            song_list = self.query_one("#song-list", ListView)
            if songs:
                song_list.index = target_song_idx
                song_list.focus()

        self.push_screen(SearchAlbumModal(self.playlists), on_search_done)

    def compose(self) -> ComposeResult:
        title_color = COLORS.get('accent')
        hint_color = COLORS.get('foreground')
        
        yield Header(show_clock=True)
        with Horizontal(id="layout"):
            with Grid(id="left-sidebar"):
                with Vertical(classes="column", id="playlists-container"):
                    yield Label(f"[bold {title_color}]ALBUMS / PLAYLISTS[/]\n[{hint_color}]('/' Search | 's' Tag | 'a' Add | 'd' Del)[/]")
                    yield ListView(id="playlist-list")
                with Vertical(classes="column", id="visualizer-container"):
                    yield Label(f"[bold {title_color}]LIVE AUDIO SPECTRUM[/] [{hint_color}](Ctrl+L: Lyrics)[/]", id="visualizer-title")
                    yield Label("", id="visualizer-display")
            with Vertical(classes="column", id="songs-container"):
                yield Label(f"[bold {title_color}]TRACKS[/]\n[{hint_color}](Press 'a' Download YT | 'd' Delete)[/]")
                yield ListView(id="song-list")
        with Vertical(id="now-playing-container"):
            with Horizontal(id="top-meta-row"):
                yield Label("", id="modes-row")
                with Horizontal(id="volume-box"):
                    yield Label("██████████──────────", id="volume-bar")
                    yield Label("[100%]", id="volume-display")
            with Horizontal(id="status-row"):
                yield Label("Status: Not playing", id="now-playing")
            yield Label("00:00 ──────────────────────────────────────── 00:00", id="custom-progress-bar")
        yield Footer()

    def apply_settings(self, settings: dict | None = None, apply_startup_actions: bool = False) -> None:
        if not hasattr(self, "settings"):
            self.settings = load_termusic_settings()
        if settings is not None:
            self.settings = dict(DEFAULT_SETTINGS)
            self.settings.update(settings)
            save_termusic_settings(self.settings)

        bg = self.settings.get("bg_color", "#000000")
        accent = self.settings.get("accent_color", "#6f4b46")
        borderless = bool(self.settings.get("borderless_ui", False))
        valid_borders = {"ascii", "blank", "dashed", "double", "heavy", "hidden", "inner", "outer", "round", "solid", "tall", "wide"}

        try:
            self.styles.background = bg
            for widget in self.query("*"):
                if widget.__class__.__name__ in {"FooterKey", "Footer", "Keyline", "Button", "Input", "Select", "Switch"}:
                    continue
                try:
                    if borderless:
                        b = getattr(widget.styles, "border", None)
                        has_b = bool(b and len(b) >= 1 and b[0] and b[0] != "none")
                        if has_b or widget.id in {"settings-dialog"}:
                            widget.styles.border = "none"
                    else:
                        b = getattr(widget.styles, "border", None)
                        b_type = b[0] if b and len(b) >= 1 else ""
                        if b_type in valid_borders and b_type != "hidden":
                            widget.styles.border = (b_type, accent)
                        elif widget.id == "settings-dialog":
                            widget.styles.border = ("round", accent)
                except Exception:
                    pass
        except Exception:
            pass

        try:
            from textual.binding import Binding

            action_map = {
                "key_settings": "open_settings",
                "key_autotag": "autotag_library",
                "key_search": "search_albums",
                "key_add": "add_track",
                "key_delete": "delete_item",
                "key_toggle_bottom": "toggle_bottom_view",
                "key_vol_down": "volume_down",
                "key_vol_up": "volume_up",
                "key_pause": "toggle_play",
            }
            existing_actions = {b.action for b in self._bindings.bindings.values()}
            new_bindings = []
            for b in self._bindings.bindings.values():
                if b.action not in action_map.values():
                    new_bindings.append(b)
            for opt_key, act_name in action_map.items():
                if act_name in existing_actions:
                    k_str = str(self.settings.get(opt_key, DEFAULT_SETTINGS.get(opt_key, ""))).strip()
                    if k_str:
                        new_bindings.append(Binding(k_str, act_name, act_name.replace("_", " ").title(), show=False))
            self._bindings.bindings.clear()
            for nb in new_bindings:
                self._bindings.bindings[(nb.key, nb.action)] = nb
            if hasattr(self, "refresh_bindings"):
                self.refresh_bindings()
        except Exception:
            pass

        if apply_startup_actions:
            try:
                vol = int(self.settings.get("default_volume", 80))
                if hasattr(self, "player") and hasattr(self.player, "volume"):
                    self.player.volume = min(vol, 100)
                self.volume_boost = max(0, vol - 100) if vol > 100 else 0
            except Exception:
                pass

            if bool(self.settings.get("start_in_surprise_mode", False)):
                for attr_fn in ("action_surprise", "action_random_mode", "toggle_surprise_mode"):
                    if hasattr(self, attr_fn):
                        try:
                            getattr(self, attr_fn)()
                        except Exception:
                            pass
                        break

    def action_open_settings(self) -> None:
        """Otwiera panel ustawień po wciśnięciu Ctrl+S."""
        current = getattr(self, "settings", None) or load_termusic_settings()
        pl_names = list(self.playlists.keys()) if hasattr(self, "playlists") and isinstance(self.playlists, dict) else []

        def _on_closed(result: dict | None) -> None:
            if result is not None:
                self.apply_settings(result, apply_startup_actions=False)
                if hasattr(self, "notify"):
                    self.notify("Settings saved")

        active_col = None
        try:
            for w in self.query("*"):
                b = getattr(w.styles, "border", None)
                if b and len(b) >= 2 and b[1]:
                    active_col = str(b[1])
                    break
        except Exception:
            pass
        self.push_screen(SettingsModal(current, pl_names, active_border_color=active_col), callback=_on_closed)

    def on_mount(self) -> None:
        self.apply_settings(apply_startup_actions=True)
        self.refresh_playlists_ui()
        self.query_one("#playlist-list").focus()
        self.set_interval(0.04, self.update_playback_and_visualizer)
        self.update_modes_ui()
        self.run_worker(self.cava_listener_worker, thread=True)

    def action_toggle_visualizer_mode(self) -> None:
        self.show_lyrics = not self.show_lyrics
        title_color = COLORS.get('accent')
        hint_color = COLORS.get('foreground')
        title_label = self.query_one("#visualizer-title", Label)
        display_label = self.query_one("#visualizer-display", Label)

        if self.show_lyrics:
            title_label.update(f"[bold {title_color}]LYRICS[/] [{hint_color}](Ctrl+L: Spectrum)[/]")
            display_label.add_class("lyrics-mode")
            self.render_lyrics()
        else:
            title_label.update(f"[bold {title_color}]LIVE AUDIO SPECTRUM[/] [{hint_color}](Ctrl+L: Lyrics)[/]")
            display_label.remove_class("lyrics-mode")

    def load_lyrics_for_song(self, song_info: dict) -> None:
        target_path = song_info["path"]
        self.synced_lyrics = []
        self.plain_lyrics = []
        self.lyrics_status = "⏳ Searching lyrics..."

        def worker():
            synced, plain = fetch_lrclib_lyrics(target_path, song_info["artist"], song_info["title"])
            if self.active_song_path == target_path:
                self.synced_lyrics = synced
                self.plain_lyrics = plain
                if not synced and not plain:
                    self.lyrics_status = "No lyrics found"
                else:
                    self.lyrics_status = ""

        self.run_worker(worker, thread=True)

    def render_lyrics(self) -> None:
        try:
            display_label = self.query_one("#visualizer-display", Label)
            height = display_label.size.height
            if height <= 0:
                return

            accent = COLORS.get("accent", "#F7DFB1")
            fg = COLORS.get("foreground", "#A8A890")

            if self.synced_lyrics:
                curr_pos = self.playback.curr_pos if self.playback.active else 0.0
                active_idx = 0
                for i, (ts, _) in enumerate(self.synced_lyrics):
                    if ts <= curr_pos + 0.3:
                        active_idx = i
                    else:
                        break

                half = height // 2
                start = max(0, active_idx - half)
                end = min(len(self.synced_lyrics), start + height)
                if end - start < height:
                    start = max(0, end - height)

                rendered = []
                for i in range(start, end):
                    text = escape(self.synced_lyrics[i][1])
                    if i == active_idx:
                        rendered.append(f"[bold {accent}]{text}[/]")
                    else:
                        rendered.append(f"[{fg}]{text}[/]")
                display_label.update("\n".join(rendered))

            elif self.plain_lyrics:
                total_lines = len(self.plain_lyrics)
                if total_lines <= height:
                    start = 0
                else:
                    pct = (self.playback.curr_pos / self.playback.duration) if (self.playback.active and self.playback.duration > 0) else 0.0
                    start = int(pct * (total_lines - height))
                chunk = [f"[{fg}]{escape(l)}[/]" for l in self.plain_lyrics[start:start + height]]
                display_label.update("\n".join(chunk))

            else:
                display_label.update(f"[{fg}]{escape(self.lyrics_status)}[/]")
        except Exception:
            pass

    def update_active_highlight(self) -> None:
        playlist_names = list(self.playlists.keys())
        try:
            active_idx = playlist_names.index(self.active_playlist)
        except ValueError:
            active_idx = -1

        for i, item in enumerate(self.query("#playlist-list ListItem")):
            item.remove_class("active-item")
            if i == active_idx:
                item.add_class("active-item")
        
        for i, item in enumerate(self.query("#song-list ListItem")):
            item.remove_class("active-item")
            if i == self.current_song_index:
                item.add_class("active-item")

    def action_auto_tag_deezer(self) -> None:
        self.query_one("#now-playing", Label).update("🔍 Scanning library with Deezer API...")
        
        def tagger_worker():
            all_mp3s = [x for x in self.music_dir.rglob("*") if x.suffix.lower() in {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"}]
            to_tag = []
            for p in all_mp3s:
                tags = read_audio_tags(p)
                if not tags["album"] or not tags["artist"] or not tags["title"]:
                    to_tag.append(p)
            
            if not to_tag:
                all_audio_files = [x for x in self.music_dir.rglob("*") if x.suffix.lower() in {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"}]
                removed_dups = remove_duplicate_audio_files(all_audio_files)
                if removed_dups > 0:
                    removed_dups = remove_duplicate_audio_files([x for x in self.music_dir.rglob("*") if x.suffix.lower() in {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"}])
                    self.call_from_thread(self.notify, f"Removed {removed_dups} duplicate track(s)")
                self.call_from_thread(self.on_tagging_finished, 0, 0)
                return
                
            tagged_count = 0
            total = len(to_tag)
            for idx, mp3_path in enumerate(to_tag, start=1):
                self.call_from_thread(
                    self.update_status_text,
                    f"🔍 Deezer ({idx}/{total}): {mp3_path.stem[:35]}..."
                )
                query = clean_filename_for_search(mp3_path.stem)
                meta = fetch_deezer_metadata(query)
                if meta and meta["album"]:
                    if write_audio_tags(mp3_path, meta["title"], meta["artist"], meta["album"]):
                        tagged_count += 1
                        
            self.call_from_thread(self.on_tagging_finished, tagged_count, total)
            
        self.run_worker(tagger_worker, thread=True)
        all_audio = [x for x in self.music_dir.rglob("*") if x.suffix.lower() in {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"}]
        removed_dups = remove_duplicate_audio_files(all_audio)
        if removed_dups > 0:
            self.scan_music()
            if hasattr(self, "_refresh_ui_after_scan"):
                self._refresh_ui_after_scan()
            self.notify(f"Removed {removed_dups} duplicate track(s)")

    def update_status_text(self, text: str) -> None:
        self.query_one("#now-playing", Label).update(text)

    def on_tagging_finished(self, tagged_count: int, total: int) -> None:
        self.scan_music()
        self.refresh_playlists_ui()
        if self.active_playlist and self.active_playlist in self.playlists:
            self.load_songs_to_ui(self.active_playlist)
        else:
            removed_dups = remove_duplicate_audio_files([x for x in self.music_dir.rglob("*") if x.suffix.lower() in {".mp3", ".flac", ".wma", ".ogg", ".opus", ".m4a", ".aac", ".wav"}])
            self.query_one("#song-list", ListView).clear()
        self.update_active_highlight()
        
        if total == 0:
            self.query_one("#now-playing", Label).update("✅ All tracks are already tagged!")
        else:
            self.query_one("#now-playing", Label).update(f"✅ Auto-tagged {tagged_count} (removed {removed_dups} duplicates)/{total} tracks via Deezer!")

    def cava_listener_worker(self) -> None:
        bars_count = 200 
        self.spectrum_buffer = [0.0] * bars_count
        
        cava_conf = f"""
[general]
bars = {bars_count}
framerate = 30

[input]
method = pulse
source = TerminalMusicSink.monitor

[output]
method = raw
raw_target = /dev/stdout
data_format = ascii
ascii_max_range = 1000
        """
        conf_path = Path.home() / ".config" / "cava" / "player_tui_auto_conf"
        conf_path.parent.mkdir(parents=True, exist_ok=True)
        conf_path.write_text(cava_conf.strip())

        self.cava_process = subprocess.Popen(
            ["cava", "-p", str(conf_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1 
        )

        while self.cava_process and self.cava_process.poll() is None:
            line = self.cava_process.stdout.readline()
            if not line: continue
            try:
                values = [int(v) for v in line.strip().split(';') if v]
                for i, val in enumerate(values):
                    if i < bars_count:
                        self.spectrum_buffer[i] = val / 1000.0
            except Exception:
                pass

    def refresh_playlists_ui(self) -> None:
        playlist_list = self.query_one("#playlist-list", ListView)
        playlist_list.clear()
        for name in self.playlists.keys():
            playlist_list.append(ListItem(Label(escape(name))))

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        list_id = event.list_view.id
        if list_id == "playlist-list":
            playlist_names = list(self.playlists.keys())
            playlist_index = event.list_view.index
            if playlist_index is not None and 0 <= playlist_index < len(playlist_names):
                self.active_playlist = playlist_names[playlist_index]
                self.load_songs_to_ui(self.active_playlist)
                self.update_active_highlight()
                self.query_one("#song-list").focus()
        elif list_id == "song-list":
            song_index = event.list_view.index
            if self.active_playlist and song_index is not None:
                songs = self.playlists.get(self.active_playlist, [])
                if 0 <= song_index < len(songs):
                    self.play_song(songs[song_index], song_index)

    def action_add_or_download(self) -> None:
        playlist_list = self.query_one("#playlist-list", ListView)
        song_list = self.query_one("#song-list", ListView)
        if playlist_list.has_focus:
            def handle_modal_result(playlist_name: str) -> None:
                if playlist_name and playlist_name != ALL_SONGS_PLAYLIST:
                    new_dir = self.music_dir / playlist_name
                    try:
                        new_dir.mkdir(exist_ok=False)
                        self.scan_music()
                        self.refresh_playlists_ui()
                    except FileExistsError: pass
            self.push_screen(AddPlaylistModal(), handle_modal_result)
        elif song_list.has_focus:
            def handle_yt_result(url: str) -> None:
                if url: self.download_youtube_song(url)
            self.push_screen(DownloadYoutubeModal(), handle_yt_result)

    def download_youtube_song(self, url: str) -> None:
        if self.active_playlist and self.active_playlist != ALL_SONGS_PLAYLIST and (self.music_dir / self.active_playlist).is_dir():
            target_dir = self.music_dir / self.active_playlist
        else:
            target_dir = self.music_dir / "Downloads"
            target_dir.mkdir(parents=True, exist_ok=True)
            
        self.query_one("#now-playing", Label).update("⏳ Downloading from YouTube... Please wait")
        
        before_files = set(target_dir.glob("*.mp3"))
        command = [
            "/usr/bin/yt-dlp",
            "--ffmpeg-location", "/usr/bin/ffmpeg",
            "-x",
            "--audio-format", "mp3",
            "-o", f"{target_dir}/%(title)s.%(ext)s",
            url
        ]
        
        def run_downloader():
            try:
                result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if result.returncode == 0:
                    after_files = set(target_dir.glob("*.mp3"))
                    new_files = after_files - before_files
                    for new_mp3 in new_files:
                        self.call_from_thread(self.update_status_text, f"🔍 Tagging via Deezer: {new_mp3.stem[:30]}...")
                        query = clean_filename_for_search(new_mp3.stem)
                        meta = fetch_deezer_metadata(query)
                        if meta and meta["album"]:
                            write_audio_tags(new_mp3, meta["title"], meta["artist"], meta["album"])
                    self.call_from_thread(self.on_download_success)
                else:
                    self.call_from_thread(self.on_download_error, "❌ Download failed (yt-dlp error)")
            except Exception:
                self.call_from_thread(self.on_download_error, "❌ System error")
        self.run_worker(run_downloader, thread=True)

    def on_download_success(self) -> None:
        self.scan_music()
        self.refresh_playlists_ui()
        if self.active_playlist and self.active_playlist in self.playlists:
            self.load_songs_to_ui(self.active_playlist)
        self.query_one("#now-playing", Label).update("✅ Download & auto-tag complete!")

    def on_download_error(self, message: str) -> None:
        self.query_one("#now-playing", Label).update(message)

    def action_delete_item(self) -> None:
        playlist_list = self.query_one("#playlist-list", ListView)
        song_list = self.query_one("#song-list", ListView)
        if playlist_list.has_focus:
            playlist_names = list(self.playlists.keys())
            playlist_index = playlist_list.index
            if playlist_index is not None and 0 <= playlist_index < len(playlist_names):
                playlist_to_delete = playlist_names[playlist_index]
                if playlist_to_delete == ALL_SONGS_PLAYLIST:
                    self.query_one("#now-playing", Label).update("ℹ️ 'All Songs' cannot be deleted")
                    return
                def handle_delete_confirm(confirmed: bool) -> None:
                    if confirmed:
                        try:
                            self.playback.stop()
                            folder_path = self.music_dir / playlist_to_delete
                            if folder_path.is_dir():
                                shutil.rmtree(folder_path)
                            else:
                                for song in self.playlists.get(playlist_to_delete, []):
                                    if song["path"].exists():
                                        os.remove(song["path"])
                            self.scan_music()
                            self.refresh_playlists_ui()
                            self.query_one("#song-list", ListView).clear()
                        except Exception: pass
                self.push_screen(DeleteConfirmModal(playlist_to_delete, is_song=False), handle_delete_confirm)
        elif song_list.has_focus:
            if not self.active_playlist: return
            songs = self.playlists.get(self.active_playlist, [])
            song_index = song_list.index
            if song_index is not None and 0 <= song_index < len(songs):
                song_to_delete = songs[song_index]
                def handle_song_delete_confirm(confirmed: bool) -> None:
                    if confirmed:
                        try:
                            self.playback.stop()
                            os.remove(song_to_delete["path"])
                            self.scan_music()
                            self.refresh_playlists_ui()
                            if self.active_playlist in self.playlists:
                                self.load_songs_to_ui(self.active_playlist)
                            else:
                                self.query_one("#song-list", ListView).clear()
                            self.query_one("#now-playing", Label).update("Status: Not playing")
                        except Exception: pass
                self.push_screen(DeleteConfirmModal(song_to_delete["display"], is_song=True), handle_song_delete_confirm)

    def load_songs_to_ui(self, playlist_name: str) -> None:
        song_list_view = self.query_one("#song-list", ListView)
        song_list_view.clear()
        songs = self.playlists.get(playlist_name, [])
        for i, song in enumerate(songs):
            song_list_view.append(ListItem(Label(escape(f"{i+1}. {song['display']}"))))

    def play_song(self, song_info: dict, index: int = -1) -> None:
        song_path = song_info["path"]
        try:
            self.playback.load_file(str(song_path))
            self.apply_volume_with_boost()
            self.playback.play()
        except Exception as err:
            if hasattr(self, "notify"):
                self.notify(f"Cannot play {Path(song_path).name}: {err}", severity="warning")
            if hasattr(self, "action_next_song"):
                try:
                    self.call_later(self.action_next_song)
                except Exception:
                    pass
        
        self.active_song_path = song_path
        album_key = song_info.get("album") or self.active_playlist
        if album_key and album_key != ALL_SONGS_PLAYLIST:
            self.album_play_stats[album_key] = self.album_play_stats.get(album_key, 0) + 1
            save_album_play_stats(self.album_play_stats)
        self.active_song_name = song_info["display"]
        self.query_one("#now-playing", Label).update(f"🎶 Playing: {escape(self.active_song_name)}")
        self.update_progress_ui(0)
        self.load_lyrics_for_song(song_info)
        
        if index == -1:
            songs = self.playlists.get(self.active_playlist, [])
            for idx, s in enumerate(songs):
                if s["path"] == song_path:
                    self.current_song_index = idx
                    break
        else:
            self.current_song_index = index

        self.update_active_highlight()
        
        song_list = self.query_one("#song-list", ListView)
        if 0 <= self.current_song_index < len(song_list.children):
            song_list.index = self.current_song_index

    def action_next_song(self) -> None:
        if not self.active_playlist: return
        songs = self.playlists.get(self.active_playlist, [])
        if not songs: return
        
        if self.is_random_active:
            history_limit = max(0, int(self.random_history_size))
            blocked_paths = set(self.recent_random_paths[-history_limit:]) if history_limit > 0 else set()
            if self.active_song_path and len(songs) > 1:
                blocked_paths.add(self.active_song_path)

            candidates = [idx for idx, s in enumerate(songs) if s["path"] not in blocked_paths]
            if not candidates:
                # Jeśli wszystkie utwory są na liście historii, wyczyść historię poza bieżącym utworem
                self.recent_random_paths = [self.active_song_path] if self.active_song_path else []
                candidates = [idx for idx, s in enumerate(songs) if s["path"] != self.active_song_path] or list(range(len(songs)))

            chosen_idx = random.choice(candidates)
            chosen_song = songs[chosen_idx]
            self.current_song_index = chosen_idx
            if history_limit > 0:
                self.recent_random_paths = [p for p in self.recent_random_paths if p != chosen_song["path"]]
                self.recent_random_paths.append(chosen_song["path"])
                self.recent_random_paths = self.recent_random_paths[-history_limit:]
        else:
            self.current_song_index += 1
            if self.current_song_index >= len(songs):
                if self.is_loop_active:
                    self.current_song_index = 0
                else:
                    self.current_song_index = len(songs) - 1
                    return
        self.play_song(songs[self.current_song_index], self.current_song_index)

    def action_prev_song(self) -> None:
        if not self.active_playlist: return
        songs = self.playlists.get(self.active_playlist, [])
        if not songs: return
        
        self.current_song_index -= 1
        if self.current_song_index < 0:
            if self.is_loop_active:
                self.current_song_index = len(songs) - 1
            else:
                self.current_song_index = 0
        self.play_song(songs[self.current_song_index], self.current_song_index)

    def action_toggle_loop(self) -> None:
        self.is_loop_active = not self.is_loop_active
        self.update_modes_ui()

    def action_toggle_random(self) -> None:
        self.is_random_active = not self.is_random_active
        self.update_modes_ui()

    def update_modes_ui(self) -> None:
        active_modes = []
        if self.is_loop_active: active_modes.append("[L] (Loop)")
        if self.is_random_active: active_modes.append("[R] (Random)")
        self.query_one("#modes-row", Label).update(" • ".join(active_modes) if active_modes else "")

    def format_time(self, seconds: float) -> str:
        if seconds is None or seconds < 0: return "00:00"
        m, s = divmod(int(seconds), 60)
        return f"{m:02d}:{s:02d}"

    def update_playback_and_visualizer(self) -> None:
        try:
            import time as _time
            now_ts = _time.monotonic()
            is_playing = bool(getattr(self, "playback", None) and getattr(self.playback, "active", False) and getattr(self.playback, "playing", False))
            curr_p = float(getattr(self.playback, "curr_pos", 0.0) or 0.0) if is_playing else 0.0
            if is_playing and self._last_tick_ts is not None and self._last_tick_pos is not None:
                dt_wall = max(0.0, min(2.0, now_ts - self._last_tick_ts))
                dp_song = curr_p - self._last_tick_pos
                if 0.0 < dp_song <= 2.5 and dt_wall > 0.0:
                    delta_s = min(dt_wall, dp_song)
                    yr_key = str(_dt.now().year)
                    if not hasattr(self, "listening_stats") or not isinstance(self.listening_stats, dict):
                        self.listening_stats = load_listening_stats()
                    self.listening_stats[yr_key] = float(self.listening_stats.get(yr_key, 0.0)) + delta_s
                    self._stats_save_accum = getattr(self, "_stats_save_accum", 0.0) + delta_s
                    if self._stats_save_accum >= 10.0:
                        save_listening_stats(self.listening_stats)
                        self._stats_save_accum = 0.0
            self._last_tick_ts = now_ts if is_playing else None
            self._last_tick_pos = curr_p if is_playing else None
        except Exception:
            pass
        if self.playback.active and self.playback.playing and self.playback.duration > 0:
            if self.playback.curr_pos >= self.playback.duration - 0.2:
                self.action_next_song()
                return
            self.update_progress_ui(self.playback.curr_pos / self.playback.duration)
            if self.show_lyrics:
                self.render_lyrics()
            else:
                self.render_live_audio_spectrum(is_playing=True)
        else:
            self.update_progress_ui(0.0)
            if self.show_lyrics:
                self.render_lyrics()
            else:
                self.render_live_audio_spectrum(is_playing=False)

    def render_live_audio_spectrum(self, is_playing: bool) -> None:
        try:
            display_label = self.query_one("#visualizer-display", Label)
            width = display_label.size.width - 2
            total_height = display_label.size.height
            
            if width <= 0 or total_height <= 0 or not self.spectrum_buffer:
                return

            bars_to_draw = min(width // 2, len(self.spectrum_buffer))
            lines = []
            
            for y in reversed(range(total_height)):
                line_chars = []
                for x in range(width):
                    bar_idx = x // 2
                    
                    if x % 2 == 1 or bar_idx >= bars_to_draw:
                        line_chars.append(" ") 
                    else:
                        base_val = self.spectrum_buffer[bar_idx]
                        boosted_val = (base_val ** 0.6) if base_val > 0 else 0
                        raw_val = boosted_val * total_height * 2.4
                        
                        if raw_val >= y + 1:
                            line_chars.append("█")
                        elif raw_val > y:
                            fraction = raw_val - y
                            block_idx = int(fraction * 8)
                            blocks = [" ", " ", "▂", "▃", "▄", "▅", "▆", "▇"]
                            line_chars.append(blocks[block_idx] if block_idx < 8 else "▇")
                        else:
                            line_chars.append(" ")
                            
                lines.append("".join(line_chars))

            display_label.update("\n".join(lines))
        except Exception:
            pass

    def update_progress_ui(self, percentage: float) -> None:
        try:
            bar_label = self.query_one("#custom-progress-bar", Label)
            
            width = bar_label.size.width
            if width <= 0: width = self.console.width - 6
            if width <= 0: width = 80
                
            curr_pos = self.playback.curr_pos if self.playback.active else 0.0
            duration = self.playback.duration if self.playback.active else 0.0
            elapsed_str = self.format_time(curr_pos)
            duration_str = self.format_time(duration)
            
            overhead = len(elapsed_str) + len(duration_str) + 2
            bar_width = width - overhead
            
            if bar_width > 0:
                filled_length = int(round(bar_width * min(1.0, max(0.0, percentage))))
                empty_length = bar_width - filled_length
                bar_blocks = "█" * filled_length + "─" * empty_length
                bar_label.update(f"{elapsed_str} {bar_blocks} {duration_str}")
        except Exception:
            pass

    def play_volume_beep(self, count: int) -> None:
        def _worker():
            try:
                single_beep = (
                    "sine=frequency=980:duration=0.07,"
                    "afade=t=in:d=0.008,afade=t=out:st=0.05:d=0.02,"
                    "apad=pad_dur=0.06"
                )
                chain = ",".join([single_beep] * count)
                proc = subprocess.run(
                    [
                        "ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", chain,
                        "-f", "wav", "-"
                    ],
                    capture_output=True,
                    timeout=3,
                )
                if proc.returncode == 0 and proc.stdout:
                    player = shutil.which("ffplay") or shutil.which("pw-play") or shutil.which("paplay")
                    if player and player.endswith("ffplay"):
                        subprocess.run(
                            [player, "-nodisp", "-autoexit", "-loglevel", "quiet", "-i", "-"],
                            input=proc.stdout,
                            timeout=3,
                        )
                    elif player and player.endswith("pw-play"):
                        subprocess.run([player, "-"], input=proc.stdout, timeout=3)
                    elif player and player.endswith("paplay"):
                        subprocess.run([player], input=proc.stdout, timeout=3)
            except Exception:
                pass

        self.run_worker(_worker, thread=True)

    def apply_volume_with_boost(self) -> None:
        pct = int(round(self.volume * 100))
        base_vol = min(1.0, self.volume)
        self.playback.set_volume(base_vol)

        # Podbicie powyżej 100% przez PulseAudio / PipeWire sink
        try:
            if pct > 100:
                subprocess.run(
                    ["pactl", "set-sink-volume", "TerminalMusicSink", f"{pct}%"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            else:
                subprocess.run(
                    ["pactl", "set-sink-volume", "TerminalMusicSink", "100%"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
        except Exception:
            pass

        vol_label = self.query_one("#volume-display", Label)
        bar_len = 20
        ratio = min(1.0, max(0.0, pct / 200.0))
        filled = int(round(bar_len * ratio))
        bar_str = "█" * filled + "─" * (bar_len - filled)
        self.query_one("#volume-bar", Label).update(bar_str)

        if pct > 100:
            vol_label.update(f"[BOOST {pct}%]")
        else:
            vol_label.update(f"[{pct}%]")

        milestone_beeps = {100: 1, 150: 2, 200: 3}
        if pct in milestone_beeps:
            if self.last_beep_pct != pct:
                self.last_beep_pct = pct
                self.play_volume_beep(milestone_beeps[pct])
        else:
            self.last_beep_pct = None

    def action_volume_up(self) -> None:
        self.volume = min(self.max_volume, round(self.volume + 0.05, 4))
        self.apply_volume_with_boost()

    def action_volume_down(self) -> None:
        self.volume = max(0.0, round(self.volume - 0.05, 4))
        self.apply_volume_with_boost()

    def action_toggle_pause(self) -> None:
        if self.playback.active:
            if self.playback.playing:
                self.playback.pause()
                self.query_one("#now-playing", Label).update("⏸️ Paused")
            else:
                self.playback.resume()
                song_name = getattr(self, 'active_song_name', 'music')
                self.query_one("#now-playing", Label).update(f"🎶 Playing: {escape(song_name)}")

    def action_show_albums_info(self) -> None:
        """Wyświetla informacje o albumach: liczba, łączny czas odsłuchu i najczęściej słuchany album."""
        accent = COLORS.get("accent", "#F7DFB1")
        fg = COLORS.get("foreground", "#A8A890")

        album_items = [(name, tracks) for name, tracks in self.playlists.items() if name != ALL_SONGS_PLAYLIST]
        albums_count = len(album_items)

        unique_paths = {}
        for _, tracks in album_items:
            for t in tracks:
                unique_paths[t["path"]] = t

        total_seconds = sum(get_audio_duration(path) for path in unique_paths.keys())
        total_time_str = format_duration_hms(total_seconds)

        most_played_text = "No play history yet"
        if self.album_play_stats:
            existing_stats = {k: v for k, v in self.album_play_stats.items() if v > 0}
            if existing_stats:
                top_album, top_count = max(existing_stats.items(), key=lambda item: item[1])
                most_played_text = f"{escape(top_album)} ({top_count} plays)"

        body = (
            f"[{fg}]Total albums:[/{fg}] [bold {accent}]{albums_count}[/bold {accent}]\n"
            f"[{fg}]Total listening time:[/{fg}] [bold {accent}]{escape(total_time_str)}[/bold {accent}]\n"
            f"[{fg}]Most played album:[/{fg}] [bold {accent}]{most_played_text}[/bold {accent}]"
        )
        self.push_screen(InfoModal("Albums Information", body))

    def action_show_playlist_info(self) -> None:
        """Wyświetla informacje o aktualnej playliście / albumie: tytuł, wykonawca, czas i liczba piosenek."""
        accent = COLORS.get("accent", "#F7DFB1")
        fg = COLORS.get("foreground", "#A8A890")

        target_name = self.active_playlist
        if not target_name:
            playlist_names = list(self.playlists.keys())
            idx = self.query_one("#playlist-list", ListView).index
            if idx is not None and 0 <= idx < len(playlist_names):
                target_name = playlist_names[idx]

        if not target_name or target_name not in self.playlists:
            self.push_screen(InfoModal("Playlist / Album Information", f"[{fg}]No album or playlist selected.[/{fg}]"))
            return

        tracks = self.playlists.get(target_name, [])
        song_count = len(tracks)
        total_seconds = sum(get_audio_duration(t["path"]) for t in tracks)
        total_time_str = format_duration_hms(total_seconds)

        artists = []
        for t in tracks:
            artist = (t.get("artist") or "").strip()
            if not artist and " - " in t.get("display", ""):
                artist = t["display"].split(" - ", 1)[0].strip()
            if artist and artist not in artists:
                artists.append(artist)

        if not artists:
            artists_str = "Unknown Artist"
        elif len(artists) <= 4:
            artists_str = ", ".join(artists)
        else:
            artists_str = ", ".join(artists[:4]) + f" (+{len(artists) - 4} more)"

        body = (
            f"[{fg}]Title:[/{fg}] [bold {accent}]{escape(target_name)}[/bold {accent}]\n"
            f"[{fg}]Artist(s):[/{fg}] [bold {accent}]{escape(artists_str)}[/bold {accent}]\n"
            f"[{fg}]Duration:[/{fg}] [bold {accent}]{escape(total_time_str)}[/bold {accent}]\n"
            f"[{fg}]Songs count:[/{fg}] [bold {accent}]{song_count}[/bold {accent}]"
        )
        self.push_screen(InfoModal("Playlist / Album Information", body))

    def action_surprise_mode(self) -> None:
        """Tryb niespodzianki: wybiera losowy album i losowy utwór z tego albumu."""
        album_names = [name for name in self.playlists.keys() if name != ALL_SONGS_PLAYLIST and self.playlists.get(name)]
        if not album_names:
            fallback = [name for name, tracks in self.playlists.items() if tracks]
            if not fallback:
                return
            album_names = fallback

        chosen_album = random.choice(album_names)
        tracks = self.playlists.get(chosen_album, [])
        if not tracks:
            return

        chosen_idx = random.randrange(len(tracks))
        all_playlist_names = list(self.playlists.keys())
        playlist_list = self.query_one("#playlist-list", ListView)
        song_list = self.query_one("#song-list", ListView)

        self.active_playlist = chosen_album
        if chosen_album in all_playlist_names:
            playlist_list.index = all_playlist_names.index(chosen_album)

        song_list.clear()
        for track in tracks:
            song_list.append(ListItem(Label(escape(track["display"]))))
        song_list.index = chosen_idx

        self.play_song(tracks[chosen_idx], chosen_idx)
        self.notify(f"Surprise: {chosen_album} — {tracks[chosen_idx]['display']}")

    def _seek_relative(self, delta_seconds: float) -> None:
        """Przewija aktualny utwór o podaną liczbę sekund."""
        if not self.active_song_path:
            return
        try:
            current_pos = float(self.playback.curr_pos or 0.0)
            target_pos = max(0.0, current_pos + delta_seconds)
            duration = float(self.playback.duration or 0.0)
            if duration > 0:
                target_pos = min(target_pos, max(0.0, duration - 0.5))
            self.playback.seek(target_pos)
        except Exception:
            pass

    def action_seek_backward(self) -> None:
        """Cofa utwór o 5 sekund."""
        self._seek_relative(-5.0)

    def action_seek_forward(self) -> None:
        """Przewija utwór o 5 sekund do przodu."""
        self._seek_relative(5.0)

    def action_back_to_playlists(self) -> None:
        self.query_one("#playlist-list").focus()

    def on_unmount(self) -> None:
        save_listening_stats(getattr(self, 'listening_stats', {}))
        self.playback.stop()
        if self.cava_process:
            self.cava_process.terminate()
        self.cleanup_isolated_audio()

if __name__ == "__main__":
    Termusic().run()
