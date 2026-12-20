from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable
from pathlib import Path
try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ModuleNotFoundError:
    # Si le python3 par défaut de Homebrew (ex: 3.15) n'a pas python-tk installé,
    # bascule automatiquement vers une version de Python Homebrew disposant de tkinter (ex: python3.14).
    if not os.environ.get("_MONTEUR_TK_REEXEC"):
        for _cand in ("/opt/homebrew/bin/python3.14", "/opt/homebrew/bin/python3.13", "/opt/homebrew/bin/python3.12"):
            if Path(_cand).exists() and os.access(_cand, os.X_OK):
                os.environ["_MONTEUR_TK_REEXEC"] = "1"
                os.execv(_cand, [_cand, *sys.argv])
    raise
import hashlib
import shutil
import signal
import csv
import datetime
import logging
import re

MOIS_FR = {
    1: "Janvier", 2: "Février", 3: "Mars", 4: "Avril",
    5: "Mai", 6: "Juin", 7: "Juillet", 8: "Août",
    9: "Septembre", 10: "Octobre", 11: "Novembre", 12: "Décembre"
}
SD_CARD_DIR = Path("/Volumes/SD_Card/DCIM/DJI_001")


def get_training_session_info(now: datetime.datetime | None = None) -> tuple[str | None, datetime.date | None]:
    """
    Détermine la séance d'entraînement et la date de référence correspondante
    selon les créneaux horaires :
    - Mercredi 21h00 -> Samedi 11h00 : "Mercredi Soir" (date de ce mercredi)
    - Samedi 12h45 -> Samedi 19h30 : "Samedi midi" (date de ce samedi)
    - Samedi 21h30 -> Mercredi 20h30 : "Samedi Soir" (date du samedi correspondant)
    - Hors créneaux : retourne (None, None)
    """
    if now is None:
        now = datetime.datetime.now()

    wd = now.weekday()  # 0=Lundi, 1=Mardi, 2=Mercredi, 3=Jeudi, 4=Vendredi, 5=Samedi, 6=Dimanche
    t = now.time()

    # 1. Mercredi 21h00 -> Samedi 11h00 : Mercredi Soir
    if wd == 2 and t >= datetime.time(21, 0):
        return "Mercredi Soir", now.date()
    elif wd in (3, 4):  # Jeudi, Vendredi
        days_back = wd - 2
        return "Mercredi Soir", now.date() - datetime.timedelta(days=days_back)
    elif wd == 5 and t <= datetime.time(11, 0):  # Samedi matin <= 11h00
        return "Mercredi Soir", now.date() - datetime.timedelta(days=3)

    # 2. Samedi 12h45 -> Samedi 19h30 : Samedi midi
    elif wd == 5 and datetime.time(12, 45) <= t <= datetime.time(19, 30):
        return "Samedi midi", now.date()

    # 3. Samedi 21h30 -> Mercredi 20h30 : Samedi Soir
    elif wd == 5 and t >= datetime.time(21, 30):
        return "Samedi Soir", now.date()
    elif wd == 6:  # Dimanche
        return "Samedi Soir", now.date() - datetime.timedelta(days=1)
    elif wd in (0, 1):  # Lundi, Mardi
        days_back = wd + 2
        return "Samedi Soir", now.date() - datetime.timedelta(days=days_back)
    elif wd == 2 and t <= datetime.time(20, 30):  # Mercredi <= 20h30
        return "Samedi Soir", now.date() - datetime.timedelta(days=4)

    return None, None


def compute_season_and_episode(ref_date: datetime.date, settings: dict) -> tuple[str, str]:
    """
    Calcule la saison et l'épisode pour la séance :
    - Nouvelle saison au 1er septembre (ex: Saison 2026 jusqu'au 31 août, Saison 2027 à partir du 1er sept).
    - Si la saison change par rapport à la dernière enregistrée, on repart à "Episode 1".
    - Sinon, on incrémente l'épisode (Episode n+1).
    """
    if ref_date >= datetime.date(ref_date.year, 9, 1):
        season_year = ref_date.year
    else:
        season_year = ref_date.year - 1
    new_season = f"Saison {season_year}"

    last_season = settings.get("intro_text_saison", "").strip()
    last_episode = settings.get("intro_text_episode", "").strip()

    if last_season != new_season:
        new_episode = "Episode 1"
    else:
        match = re.search(r"(\d+)", last_episode)
        if match:
            ep_num = int(match.group(1)) + 1
            new_episode = f"Episode {ep_num}"
        else:
            new_episode = "Episode 1"

    return new_season, new_episode


UI_SETTINGS_FILE = Path(__file__).resolve().parent / "ui_settings.json"

def load_ui_settings() -> dict:
    if UI_SETTINGS_FILE.exists():
        try:
            with open(UI_SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_ui_settings(data: dict) -> None:
    try:
        with open(UI_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def format_time(seconds: float) -> str:
    """
    Formate une durée en secondes sous forme d'une chaîne lisible (ex: "1h 23m 45s", "2m 15s" ou "9s").
    """
    if seconds < 0:
        return "inconnu"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def format_timecode_mmss(seconds: float) -> str:
    """Formate un temps en secondes en MM:SS.cc (ou HH:MM:SS.cc si >= 1h)."""
    seconds = max(0.0, float(seconds))
    total_int = int(seconds)
    frac = seconds - total_int
    mins, secs = divmod(total_int, 60)
    hours, mins = divmod(mins, 60)
    cs = int(round(frac * 100))
    if cs >= 100:
        cs = 99
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}.{cs:02d}"
    return f"{mins:02d}:{secs:02d}.{cs:02d}"


def parse_timecode_str(val_str: str, max_dur: float | None = None) -> float | None:
    """
    Convertit une chaîne de temps saisie par l'utilisateur en secondes :
    - 'debut', 'start', '0' -> 0.0
    - 'fin', 'end', 'max' -> max_dur
    - 'MM:SS' ou 'HH:MM:SS' (avec décimales optionnelles)
    - '2m15s', '1h02m10s', ou secondes directes '135.5'
    """
    s = (val_str or "").strip().lower().replace(",", ".")
    if not s:
        return None
    if s in ("debut", "début", "start", "deb"):
        return 0.0
    if s in ("fin", "end", "max", "fin video", "fin vidéo"):
        return float(max_dur) if max_dur is not None else None

    if ":" in s:
        parts = s.split(":")
        try:
            if len(parts) == 2:
                return max(0.0, int(parts[0]) * 60.0 + float(parts[1]))
            if len(parts) == 3:
                return max(0.0, int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2]))
        except ValueError:
            return None

    m_hms = re.match(r"^(?:(\d+(?:\.\d+)?)h)?\s*(?:(\d+(?:\.\d+)?)m)?\s*(?:(\d+(?:\.\d+)?)s?)?$", s)
    if m_hms and any(m_hms.groups()):
        h_v = float(m_hms.group(1) or 0.0)
        m_v = float(m_hms.group(2) or 0.0)
        s_v = float(m_hms.group(3) or 0.0)
        if "h" in s or "m" in s or s.endswith("s"):
            return max(0.0, h_v * 3600.0 + m_v * 60.0 + s_v)

    try:
        return max(0.0, float(s.rstrip("s").strip()))
    except ValueError:
        return None


def normalize_cut_intervals(
    intervals: list[tuple[float, float]],
    total_duration: float | None = None,
) -> list[tuple[float, float]]:
    """Trie, borne dans [0, total_duration] et fusionne les intervalles qui se chevauchent."""
    cleaned: list[tuple[float, float]] = []
    for raw_pair in intervals:
        if not isinstance(raw_pair, (list, tuple)) or len(raw_pair) < 2:
            continue
        try:
            a = max(0.0, float(raw_pair[0]))
            b = max(0.0, float(raw_pair[1]))
        except (ValueError, TypeError):
            continue
        if total_duration is not None and total_duration > 0:
            a = min(a, float(total_duration))
            b = min(b, float(total_duration))
        if b < a:
            a, b = b, a
        if b - a >= 0.05:
            cleaned.append((round(a, 3), round(b, 3)))

    if not cleaned:
        return []
    cleaned.sort(key=lambda x: (x[0], x[1]))
    merged: list[tuple[float, float]] = [cleaned[0]]
    for cur_a, cur_b in cleaned[1:]:
        prev_a, prev_b = merged[-1]
        if cur_a <= prev_b + 0.05:
            merged[-1] = (prev_a, max(prev_b, cur_b))
        else:
            merged.append((cur_a, cur_b))
    return merged


def compute_kept_segments(
    cut_intervals: list[tuple[float, float]],
    total_duration: float,
) -> list[tuple[float, float]]:
    """Calcule la liste ordonnée des segments [début, fin] CONSERVÉS après troncature."""
    total_duration = max(0.0, float(total_duration))
    if total_duration <= 0.0:
        return []
    cuts = normalize_cut_intervals(cut_intervals, total_duration=total_duration)
    if not cuts:
        return [(0.0, total_duration)]

    kept: list[tuple[float, float]] = []
    cursor = 0.0
    for c_start, c_end in cuts:
        if c_start - cursor >= 0.05:
            kept.append((round(cursor, 4), round(c_start, 4)))
        cursor = max(cursor, c_end)
    if total_duration - cursor >= 0.05:
        kept.append((round(cursor, 4), round(total_duration, 4)))
    return kept


def load_cuts_from_sbs_json(
    json_path: Path,
    target_video_names: list[str] | None = None,
) -> tuple[dict[str, list[tuple[float, float]]], list[str]]:
    """
    Importe les intervalles à tronquer depuis :
      1. Un fichier d'export de découpes généré par monteur_3D_SbS.py ('pairs': [...]), OU
      2. Un fichier calibrations_3d.json / projet JSON de monteur_3D_SbS.py.
    Convertit automatiquement les temps du repère synchronisé vers le temps exact
    du fichier vidéo brut (caméra gauche ou droite) en tenant compte du décalage clap.
    Retourne (mapping nom_fichier_ou___default__ -> intervalles, messages_info).
    """
    with open(json_path, "r", encoding="utf-8") as fp:
        data = json.load(fp)

    entries: list[dict] = []
    if isinstance(data, dict) and isinstance(data.get("pairs"), list):
        for item in data["pairs"]:
            if isinstance(item, dict):
                entries.append(item)
    elif isinstance(data, dict):
        keep_pre = bool(data.get("keep_pre_clap", True))
        calibs = data.get("calibrations", data)
        if isinstance(calibs, dict):
            for _, val in calibs.items():
                if not isinstance(val, dict):
                    continue
                raw_cuts = val.get("cut_intervals", [])
                if not raw_cuts:
                    continue
                sync_l = float(val.get("sync_time_left", 0.0) or 0.0)
                sync_r = float(val.get("sync_time_right", 0.0) or 0.0)
                if keep_pre:
                    start_l = max(0.0, sync_l - sync_r)
                    start_r = max(0.0, sync_r - sync_l)
                else:
                    start_l = sync_l
                    start_r = sync_r
                norm = normalize_cut_intervals([(float(a), float(b)) for a, b in raw_cuts if isinstance(a, (int, float))])
                if not norm:
                    continue
                entries.append({
                    "left_name": val.get("left_name", ""),
                    "right_name": val.get("right_name", ""),
                    "start_left_s": start_l,
                    "start_right_s": start_r,
                    "cut_intervals_sync": [[s, e] for s, e in norm],
                    "cut_intervals_left": [[round(start_l + s, 3), round(start_l + e, 3)] for s, e in norm],
                    "cut_intervals_right": [[round(start_r + s, 3), round(start_r + e, 3)] for s, e in norm],
                })

    result: dict[str, list[tuple[float, float]]] = {}
    notes: list[str] = []
    target_set = set(target_video_names or [])

    for ent in entries:
        l_name = str(ent.get("left_name") or "")
        r_name = str(ent.get("right_name") or "")
        cuts_l = normalize_cut_intervals([(float(a), float(b)) for a, b in ent.get("cut_intervals_left", [])])
        cuts_r = normalize_cut_intervals([(float(a), float(b)) for a, b in ent.get("cut_intervals_right", [])])
        if not cuts_l and not cuts_r:
            continue

        matched_here = False
        if l_name and (not target_set or l_name in target_set):
            result[l_name] = cuts_l
            notes.append(f"{l_name} (caméra G, décalage +{float(ent.get('start_left_s', 0.0)):.2f}s) : {len(cuts_l)} coupe(s)")
            matched_here = True
        if r_name and (not target_set or r_name in target_set):
            result[r_name] = cuts_r
            notes.append(f"{r_name} (caméra D, décalage +{float(ent.get('start_right_s', 0.0)):.2f}s) : {len(cuts_r)} coupe(s)")
            matched_here = True

        if not matched_here and target_set and len(entries) == 1:
            # Fallback si l'utilisateur n'a pas encore sélectionné le bon dossier ou a renommé le fichier
            chosen_cuts = cuts_l or cuts_r
            result["__default__"] = chosen_cuts
            notes.append(f"Lot complet ({l_name or 'caméra G'}) : {len(chosen_cuts)} coupe(s)")

    return result, notes

def generate_text_overlay(
    saison: str,
    date: str,
    episode: str,
    font_path: str,
    output_path: str,
    subtitle: str = "",
) -> bool:
    """Génère l'image transparente avec le texte pour le générique dynamique."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
        
    img = Image.new('RGBA', (3840, 2160), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    
    # Remplacer les "\n" littéraux (saisis dans un champ texte) par de vrais sauts de ligne
    saison = (saison or "").replace("\\n", "\n").strip()
    date = (date or "").replace("\\n", "\n").strip()
    episode = (episode or "").replace("\\n", "\n").strip()
    subtitle = (subtitle or "").replace("\\n", "\n").strip()

    def load_font(size: int):
        try:
            return ImageFont.truetype(font_path, size)
        except IOError:
            return ImageFont.load_default()

    def prepare_block(text: str, base_font_size: int, max_width: int = 3500):
        if not text:
            return None
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        if not lines:
            return None

        if len(lines) > 1 and base_font_size > 220:
            target_size = 220
        else:
            target_size = base_font_size

        while target_size > 60:
            font = load_font(target_size)
            max_line_width = max(
                (draw.textbbox((0, 0), line, font=font)[2] - draw.textbbox((0, 0), line, font=font)[0])
                for line in lines
            )
            if max_line_width <= max_width:
                break
            target_size -= 10

        font = load_font(target_size)
        line_height = int(target_size * 1.25)
        first_bbox = draw.textbbox((0, 0), lines[0], font=font)
        last_bbox = draw.textbbox((0, 0), lines[-1], font=font)
        top_offset = first_bbox[1]
        visual_height = (len(lines) - 1) * line_height + last_bbox[3] - top_offset
        return {
            "lines": lines,
            "font": font,
            "target_size": target_size,
            "line_height": line_height,
            "top_offset": top_offset,
            "visual_height": visual_height,
        }

    blocks_spec = [(saison, 300), (date, 200), (episode, 300)]
    if subtitle:
        blocks_spec.append((subtitle, 240))

    blocks = [b for b in (prepare_block(txt, sz) for txt, sz in blocks_spec) if b is not None]
    if not blocks:
        img.save(output_path)
        return True

    block_gap = 90 if len(blocks) >= 4 else 110
    total_height = sum(b["visual_height"] for b in blocks) + block_gap * (len(blocks) - 1)
    cursor_visual_y = (2160 - total_height) / 2
    outline_color = "white"

    for b in blocks:
        y_origin = cursor_visual_y - b["top_offset"]
        outline_width = max(4, int(12 * (b["target_size"] / 300.0)))
        font = b["font"]
        for i, line in enumerate(b["lines"]):
            bbox = draw.textbbox((0, 0), line, font=font)
            text_width = bbox[2] - bbox[0]
            x_pos = (3840 - text_width) / 2
            current_y = y_origin + i * b["line_height"]

            for adj_x in range(-outline_width, outline_width + 1):
                for adj_y in range(-outline_width, outline_width + 1):
                    if adj_x * adj_x + adj_y * adj_y <= outline_width * outline_width:
                        draw.text((x_pos + adj_x, current_y + adj_y), line, font=font, fill=outline_color)
            draw.text((x_pos, current_y), line, font=font, fill="#D32F2F")

        cursor_visual_y += b["visual_height"] + block_gap
    
    img.save(output_path)
    return True


HISTORY_COLUMNS = [
    "Date",
    "Temps de traitement (s)",
    "Temps de traitement",
    "Taille source (octets)",
    "Taille source (Go)",
    "Duree source (s)",
    "Duree source",
    "Taille sortie (octets)",
    "Taille sortie (Go)",
    "Bitrate cible (Mbps)",
    "Filtre plongee",
    "Mode eco (4 coeurs)",
    "Mode sous-dossiers",
    "Codec",
    "Temps Phase 0 Generique (s)",
    "Duree generique encode (s)",
    "Taille generique encode (octets)",
    "Temps Phase 1 Reencodage (s)",
    "Duree encodee Phase 1 (s)",
    "Taille encodee Phase 1 (octets)",
    "Temps Phase 2 Concat (s)",
    "Temps Phase 3 Verif (s)",
    "Nb checks Phase 3",
]

MIN_DETAILED_ROWS_TO_DROP_LEGACY = 10
HISTORY_FILE = Path(__file__).resolve().parent / "historique_traitement.csv"


def _safe_float(val: object, default: float = 0.0) -> float:
    if val in (None, ""):
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _safe_int(val: object, default: int = 0) -> int:
    if val in (None, ""):
        return default
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default


def _is_detailed_history_row(row: dict) -> bool:
    """
    Indique si une ligne du CSV contient les mesures distinctes des 4 phases
    (nouveau format) par opposition aux anciennes lignes globales.
    """
    p1_str = (row.get("Temps Phase 1 Reencodage (s)") or "").strip()
    p2_str = (row.get("Temps Phase 2 Concat (s)") or "").strip()
    p3_str = (row.get("Temps Phase 3 Verif (s)") or "").strip()
    return bool(p1_str and p2_str and p3_str)


def _read_history_rows(history_file: Path) -> list[dict[str, str]]:
    """Lit toutes les lignes de historique_traitement.csv de manière compatible ancien/nouveau format."""
    if not history_file.exists():
        return []
    rows: list[dict[str, str]] = []
    try:
        with open(history_file, mode="r", encoding="utf-8", newline="") as f:
            raw_rows = list(csv.reader(f))
        if not raw_rows:
            return []
        header = raw_rows[0]
        for raw in raw_rows[1:]:
            if not any(cell.strip() for cell in raw):
                continue
            row_dict: dict[str, str] = {}
            for idx, col_name in enumerate(HISTORY_COLUMNS):
                if idx < len(header) and idx < len(raw):
                    row_dict[header[idx]] = raw[idx]
                elif idx < len(raw):
                    row_dict[col_name] = raw[idx]
                else:
                    row_dict[col_name] = ""
            rows.append(row_dict)
    except Exception:
        pass
    return rows


def save_processing_history(
    duration_s: float,
    total_size_bytes: int,
    total_video_duration_s: float,
    output_size_bytes: int,
    target_bitrate_bps: int,
    underwater_filter: bool,
    eco_mode: bool,
    subfolders_mode: bool,
    phase_stats: dict | None = None,
) -> None:
    """
    Enregistre l'historique des temps de traitement (global + détail des 4 phases) dans un fichier CSV.
    Dès que 10 nouveaux montages avec le détail des 4 phases sont enregistrés, les anciennes
    entrées (sans le détail des 4 phases) sont automatiquement supprimées.
    """
    history_file = HISTORY_FILE
    existing_rows = _read_history_rows(history_file)

    stats = phase_stats or {}
    p0_s = _safe_float(stats.get("phase0_s"), 0.0)
    intro_dur_s = _safe_float(stats.get("intro_encoded_duration_s"), 0.0)
    intro_size_b = _safe_int(stats.get("intro_encoded_size_bytes"), 0)
    p1_s = _safe_float(stats.get("phase1_s"), 0.0)
    p1_dur_s = _safe_float(stats.get("phase1_encoded_duration_s"), total_video_duration_s)
    p1_size_b = _safe_int(stats.get("phase1_encoded_size_bytes"), total_size_bytes)
    p2_s = _safe_float(stats.get("phase2_s"), 0.0)
    p3_s = _safe_float(stats.get("phase3_s"), 0.0)
    p3_checks = _safe_int(stats.get("phase3_checks"), 0)

    new_row: dict[str, str] = {
        "Date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "Temps de traitement (s)": f"{duration_s:.1f}",
        "Temps de traitement": format_time(duration_s),
        "Taille source (octets)": str(total_size_bytes),
        "Taille source (Go)": f"{total_size_bytes / (1024**3):.2f}",
        "Duree source (s)": f"{total_video_duration_s:.1f}",
        "Duree source": format_time(total_video_duration_s),
        "Taille sortie (octets)": str(output_size_bytes),
        "Taille sortie (Go)": f"{output_size_bytes / (1024**3):.2f}",
        "Bitrate cible (Mbps)": f"{target_bitrate_bps / 1_000_000:.2f}",
        "Filtre plongee": "Oui" if underwater_filter else "Non",
        "Mode eco (4 coeurs)": "Oui" if eco_mode else "Non",
        "Mode sous-dossiers": "Oui" if subfolders_mode else "Non",
        "Codec": "HEVC",
        "Temps Phase 0 Generique (s)": f"{p0_s:.2f}",
        "Duree generique encode (s)": f"{intro_dur_s:.2f}",
        "Taille generique encode (octets)": str(intro_size_b),
        "Temps Phase 1 Reencodage (s)": f"{p1_s:.2f}",
        "Duree encodee Phase 1 (s)": f"{p1_dur_s:.1f}",
        "Taille encodee Phase 1 (octets)": str(p1_size_b),
        "Temps Phase 2 Concat (s)": f"{p2_s:.2f}",
        "Temps Phase 3 Verif (s)": f"{p3_s:.2f}",
        "Nb checks Phase 3": str(p3_checks),
    }

    all_rows = existing_rows + [new_row]
    detailed_rows = [r for r in all_rows if _is_detailed_history_row(r)]

    # Dès qu'on a au moins 10 montages avec les 4 phases détaillées,
    # on purge automatiquement les anciennes lignes sans détail par phase.
    if len(detailed_rows) >= MIN_DETAILED_ROWS_TO_DROP_LEGACY:
        rows_to_save = detailed_rows
    else:
        rows_to_save = all_rows

    with open(history_file, mode="w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(HISTORY_COLUMNS)
        for r in rows_to_save:
            writer.writerow([r.get(col, "") for col in HISTORY_COLUMNS])


def _weighted_average(items: list[tuple[float, float]]) -> float | None:
    """Calcule la moyenne pondérée d'une liste de tuples (valeur, poids)."""
    if not items:
        return None
    total_w = sum(w for _, w in items)
    if total_w <= 0.0:
        return None
    return sum(v * w for v, w in items) / total_w


def estimate_phases_from_history(
    total_size_bytes: int,
    total_duration_s: float,
    underwater_filter: bool,
    eco_mode: bool,
    subfolders_mode: bool = False,
    intro_encode_duration_s: float = 0.0,
    intro_encode_size_bytes: int = 0,
    p1_encode_duration_s: float | None = None,
    p1_encode_size_bytes: int | None = None,
    p3_total_checks: int | None = None,
) -> tuple[dict[int, float], int]:
    """
    Estime séparément la durée de chacune des 4 phases (0: Générique, 1: Réencodage,
    2: Concaténation, 3: Vérification) et la taille finale à partir de l'historique CSV.
    - Tant qu'il y a moins de 10 montages détaillés, utilise une pondération exponentielle
      (favorisant les montages récents) et s'aide des anciennes lignes globales en repli.
    - Dès que 10 montages détaillés sont présents, utilise uniquement les montages détaillés
      avec une moyenne arithmétique simple (sans pondération exponentielle).
    Retourne ({0: est_p0, 1: est_p1, 2: est_p2, 3: est_p3}, estimation_taille_octets).
    """
    if p1_encode_duration_s is None:
        p1_encode_duration_s = total_duration_s
    if p1_encode_size_bytes is None:
        p1_encode_size_bytes = total_size_bytes
    if p3_total_checks is None:
        p3_total_checks = max(1, int(total_duration_s / 30.0) + 1) if total_duration_s > 0 else 0

    history_file = HISTORY_FILE
    rows = _read_history_rows(history_file)

    detailed_rows = [r for r in rows if _is_detailed_history_row(r)]
    use_only_detailed = len(detailed_rows) >= MIN_DETAILED_ROWS_TO_DROP_LEGACY
    source_rows = detailed_rows if use_only_detailed else rows

    # Attribution des poids :
    # - Moyenne arithmétique simple (poids=1.0) dès qu'on a >= 10 montages détaillés
    # - Pondération exponentielle pendant la phase de transition (< 10 montages détaillés)
    weighted_rows: list[tuple[dict[str, str], float]] = []
    for idx, r in enumerate(source_rows):
        if use_only_detailed:
            w = 1.0
        else:
            w = 1.25 ** idx
            if _is_detailed_history_row(r):
                w *= 2.0  # Priorité aux nouvelles mesures détaillées pendant la transition
        weighted_rows.append((r, w))

    # --- 1. Estimation de la Phase 1 (Réencodage) & Taille de sortie ---
    def collect_p1_and_comp(filter_strict: bool):
        p1_dur_rates: list[tuple[float, float]] = []
        p1_size_rates: list[tuple[float, float]] = []
        comp_ratios: list[tuple[float, float]] = []

        for r, w in weighted_rows:
            if filter_strict:
                match_filter = r.get("Filtre plongee") == ("Oui" if underwater_filter else "Non")
                match_eco = r.get("Mode eco (4 coeurs)") == ("Oui" if eco_mode else "Non")
                if not (match_filter and match_eco):
                    continue

            t_total = _safe_float(r.get("Temps de traitement (s)"))
            t_source = _safe_float(r.get("Duree source (s)"))
            s_source = _safe_int(r.get("Taille source (octets)"))
            s_sortie = _safe_int(r.get("Taille sortie (octets)"))

            if t_source > 0 and s_source > 0 and s_sortie > 0:
                comp_ratios.append((s_sortie / s_source, w))

            if _is_detailed_history_row(r):
                t_p1 = _safe_float(r.get("Temps Phase 1 Reencodage (s)"))
                dur_p1 = _safe_float(r.get("Duree encodee Phase 1 (s)"), t_source)
                size_p1 = _safe_int(r.get("Taille encodee Phase 1 (octets)"), s_source)
                if t_p1 > 0 and dur_p1 > 0 and size_p1 > 0:
                    p1_dur_rates.append((t_p1 / dur_p1, w))
                    p1_size_rates.append((t_p1 / size_p1, w))
            elif not use_only_detailed:
                if t_total > 0 and t_source > 0 and s_source > 0:
                    est_t_p1 = 0.92 * t_total
                    p1_dur_rates.append((est_t_p1 / t_source, w))
                    p1_size_rates.append((est_t_p1 / s_source, w))

        return p1_dur_rates, p1_size_rates, comp_ratios

    p1_dur_rates, p1_size_rates, comp_ratios = collect_p1_and_comp(filter_strict=True)
    if not p1_dur_rates:
        p1_dur_rates, p1_size_rates, comp_ratios = collect_p1_and_comp(filter_strict=False)

    avg_p1_dur_rate = _weighted_average(p1_dur_rates)
    avg_p1_size_rate = _weighted_average(p1_size_rates)
    avg_comp = _weighted_average(comp_ratios)

    if p1_encode_duration_s <= 0.0 and p1_encode_size_bytes <= 0:
        est_p1 = 0.0
    elif avg_p1_dur_rate is not None and avg_p1_size_rate is not None and p1_encode_size_bytes > 0:
        est_p1 = 0.5 * (p1_encode_duration_s * avg_p1_dur_rate) + 0.5 * (p1_encode_size_bytes * avg_p1_size_rate)
    elif avg_p1_dur_rate is not None:
        est_p1 = p1_encode_duration_s * avg_p1_dur_rate
    else:
        est_p1 = p1_encode_duration_s * (1.8 if underwater_filter else 1.35)

    est_size = int(total_size_bytes * avg_comp) if avg_comp is not None else int(total_size_bytes * 0.3)

    # --- 2. Estimation de la Phase 0 (Générique, polyvalent selon durée et taille du générique) ---
    if intro_encode_duration_s <= 0.0:
        est_p0 = 0.0
    else:
        p0_dur_rates: list[tuple[float, float]] = []
        p0_size_rates: list[tuple[float, float]] = []
        for r, w in weighted_rows:
            if not _is_detailed_history_row(r):
                continue
            t_p0 = _safe_float(r.get("Temps Phase 0 Generique (s)"))
            d_p0 = _safe_float(r.get("Duree generique encode (s)"))
            s_p0 = _safe_int(r.get("Taille generique encode (octets)"))
            if t_p0 > 0.1 and d_p0 > 0.0:
                p0_dur_rates.append((t_p0 / d_p0, w))
                if s_p0 > 0:
                    p0_size_rates.append((t_p0 / s_p0, w))

        avg_p0_dur_rate = _weighted_average(p0_dur_rates)
        avg_p0_size_rate = _weighted_average(p0_size_rates)

        if avg_p0_dur_rate is not None and avg_p0_size_rate is not None and intro_encode_size_bytes > 0:
            est_p0 = 0.5 * (intro_encode_duration_s * avg_p0_dur_rate) + 0.5 * (intro_encode_size_bytes * avg_p0_size_rate)
        elif avg_p0_dur_rate is not None:
            est_p0 = intro_encode_duration_s * avg_p0_dur_rate
        elif avg_p1_dur_rate is not None:
            # Repli sur la vitesse de réencodage Phase 1 majorée de 25% (filtre flou + overlay)
            est_p0 = intro_encode_duration_s * avg_p1_dur_rate * 1.25
        else:
            est_p0 = intro_encode_duration_s * 1.6

    # --- 3. Estimation de la Phase 2 (Concaténation - copie de flux liée au volume en octets) ---
    if total_size_bytes <= 0 and total_duration_s <= 0.0:
        est_p2 = 0.0
    else:
        p2_size_rates: list[tuple[float, float]] = []
        p2_dur_rates: list[tuple[float, float]] = []
        for r, w in weighted_rows:
            t_source = _safe_float(r.get("Duree source (s)"))
            s_source = _safe_int(r.get("Taille source (octets)"))
            if _is_detailed_history_row(r):
                t_p2 = _safe_float(r.get("Temps Phase 2 Concat (s)"))
                if t_p2 > 0.0 and s_source > 0:
                    p2_size_rates.append((t_p2 / s_source, w))
                if t_p2 > 0.0 and t_source > 0:
                    p2_dur_rates.append((t_p2 / t_source, w))
            elif not use_only_detailed:
                t_total = _safe_float(r.get("Temps de traitement (s)"))
                if t_total > 0 and s_source > 0 and t_source > 0:
                    est_t_p2 = 0.02 * t_total
                    p2_size_rates.append((est_t_p2 / s_source, w))
                    p2_dur_rates.append((est_t_p2 / t_source, w))

        avg_p2_size_rate = _weighted_average(p2_size_rates)
        avg_p2_dur_rate = _weighted_average(p2_dur_rates)
        if avg_p2_size_rate is not None and avg_p2_dur_rate is not None and total_size_bytes > 0:
            est_p2 = 0.8 * (total_size_bytes * avg_p2_size_rate) + 0.2 * (total_duration_s * avg_p2_dur_rate)
        elif avg_p2_size_rate is not None and total_size_bytes > 0:
            est_p2 = total_size_bytes * avg_p2_size_rate
        else:
            est_p2 = max(1.0, (total_size_bytes / (1024**3)) * 2.0)

    # --- 4. Estimation de la Phase 3 (Vérification des gels liée au nombre d'échantillons) ---
    if p3_total_checks <= 0 and total_duration_s <= 0.0:
        est_p3 = 0.0
    else:
        p3_check_rates: list[tuple[float, float]] = []
        p3_dur_rates: list[tuple[float, float]] = []
        for r, w in weighted_rows:
            t_source = _safe_float(r.get("Duree source (s)"))
            if _is_detailed_history_row(r):
                t_p3 = _safe_float(r.get("Temps Phase 3 Verif (s)"))
                nb_chk = _safe_int(r.get("Nb checks Phase 3"))
                if t_p3 > 0.0 and nb_chk > 0:
                    p3_check_rates.append((t_p3 / nb_chk, w))
                if t_p3 > 0.0 and t_source > 0.0:
                    p3_dur_rates.append((t_p3 / t_source, w))
            elif not use_only_detailed:
                t_total = _safe_float(r.get("Temps de traitement (s)"))
                if t_total > 0.0 and t_source > 0.0:
                    est_t_p3 = 0.06 * t_total
                    p3_dur_rates.append((est_t_p3 / t_source, w))

        avg_p3_check_rate = _weighted_average(p3_check_rates)
        avg_p3_dur_rate = _weighted_average(p3_dur_rates)
        if avg_p3_check_rate is not None and avg_p3_dur_rate is not None and p3_total_checks > 0:
            est_p3 = 0.75 * (p3_total_checks * avg_p3_check_rate) + 0.25 * (total_duration_s * avg_p3_dur_rate)
        elif avg_p3_check_rate is not None and p3_total_checks > 0:
            est_p3 = p3_total_checks * avg_p3_check_rate
        elif avg_p3_dur_rate is not None:
            est_p3 = total_duration_s * avg_p3_dur_rate
        else:
            est_p3 = max(1.0, p3_total_checks * 0.15)

    phases_est = {
        0: max(0.0, est_p0),
        1: max(0.0, est_p1),
        2: max(0.0, est_p2),
        3: max(0.0, est_p3),
    }
    return phases_est, est_size


def estimate_from_history(
    total_size_bytes: int,
    total_duration_s: float,
    underwater_filter: bool,
    eco_mode: bool,
    subfolders_mode: bool,
) -> tuple[float, int]:
    """
    Estime la durée de traitement totale et la taille finale à partir de l'historique.
    Retourne (estimation_duree_s, estimation_taille_octets).
    """
    phases_est, est_size = estimate_phases_from_history(
        total_size_bytes=total_size_bytes,
        total_duration_s=total_duration_s,
        underwater_filter=underwater_filter,
        eco_mode=eco_mode,
        subfolders_mode=subfolders_mode,
    )
    return sum(phases_est.values()), est_size


class MontageProgressTracker:
    """
    Suit en temps réel l'avancement et le temps actif (hors pauses) dans chacune des 4 phases
    afin d'affiner dynamiquement l'estimation du temps restant au fil du montage.
    """

    def __init__(self, est_phases: dict[int, float] | None = None, est_size_bytes: int = 0) -> None:
        self.est_phases: dict[int, float] = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
        self.est_size_bytes: int = est_size_bytes
        self.phase_pct: dict[int, float] = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
        self.phase_elapsed: dict[int, float] = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
        self.rem_at_last_pct: dict[int, float] = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
        self.time_at_last_pct: dict[int, float] = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
        self.dyn_phase_total: dict[int, float] = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}

        self.active_phase: int | None = None
        self.start_active_time: float | None = None
        self.last_tick_active: float | None = None
        self.is_paused: bool = False
        self.pause_start_wall: float | None = None
        self.total_paused_s: float = 0.0

        if est_phases:
            self.set_initial_estimates(est_phases, est_size_bytes)

    def set_initial_estimates(self, est_phases: dict[int, float], est_size_bytes: int) -> None:
        self.est_size_bytes = est_size_bytes
        for k in (0, 1, 2, 3):
            val = max(0.0, float(est_phases.get(k, 0.0)))
            self.est_phases[k] = val
            self.dyn_phase_total[k] = val
            if self.phase_pct[k] <= 0.0:
                self.rem_at_last_pct[k] = val

    def get_active_time(self) -> float:
        now = self.pause_start_wall if (self.is_paused and self.pause_start_wall is not None) else time.time()
        return now - self.total_paused_s

    def start(self) -> None:
        now_active = self.get_active_time()
        self.start_active_time = now_active
        self.last_tick_active = now_active

    def pause(self) -> None:
        if not self.is_paused:
            self._sync_clock()
            self.is_paused = True
            self.pause_start_wall = time.time()

    def resume(self) -> None:
        if self.is_paused:
            if self.pause_start_wall is not None:
                self.total_paused_s += max(0.0, time.time() - self.pause_start_wall)
            self.is_paused = False
            self.pause_start_wall = None
            self.last_tick_active = self.get_active_time()

    def _sync_clock(self) -> float:
        now_active = self.get_active_time()
        if self.start_active_time is None:
            self.start_active_time = now_active
            self.last_tick_active = now_active
            return 0.0
        if self.last_tick_active is not None and self.active_phase in self.phase_elapsed:
            dt = max(0.0, now_active - self.last_tick_active)
            self.phase_elapsed[self.active_phase] += dt
        self.last_tick_active = now_active
        return max(0.0, now_active - self.start_active_time)

    def update_phase(self, phase: int, pct: float) -> None:
        self._sync_clock()
        if phase not in (0, 1, 2, 3):
            return
        self.active_phase = phase
        clamped_pct = max(0.0, min(100.0, float(pct)))
        self.phase_pct[phase] = clamped_pct

        f_k = clamped_pct / 100.0
        t_k = self.phase_elapsed[phase]
        T_k = self.est_phases[phase]
        self.time_at_last_pct[phase] = t_k

        if f_k >= 1.0:
            self.rem_at_last_pct[phase] = 0.0
            if t_k > 0.0:
                self.dyn_phase_total[phase] = t_k
        elif f_k <= 0.0:
            self.rem_at_last_pct[phase] = max(0.0, T_k - t_k)
        else:
            if T_k > 0.0:
                # Fusion bayésienne progressive sans division par zéro :
                # Au départ (f_k proche de 0), s'appuie sur l'estimation historique T_k ;
                # plus f_k avance, plus la vitesse réelle mesurée (t_k / f_k) domine.
                prior_w = 0.15 * (1.0 - f_k)
                dyn_tot = (prior_w * T_k + t_k) / (prior_w + f_k)
            else:
                dyn_tot = t_k / f_k
            self.dyn_phase_total[phase] = dyn_tot
            self.rem_at_last_pct[phase] = max(0.0, (1.0 - f_k) * dyn_tot)

    def get_elapsed_and_remaining(self) -> tuple[float, float]:
        elapsed = self._sync_clock()

        # Facteur d'ajustement doux observé sur la Phase 1 (si elle a dépassé 25%)
        speed_factor = 1.0
        if self.phase_pct[1] >= 25.0 and self.est_phases[1] > 5.0 and self.dyn_phase_total[1] > 0.0:
            raw_ratio = self.dyn_phase_total[1] / self.est_phases[1]
            speed_factor = max(0.6, min(1.6, raw_ratio))

        remaining = 0.0
        for k in (0, 1, 2, 3):
            f_k = self.phase_pct[k] / 100.0
            t_k = self.phase_elapsed[k]
            if f_k >= 1.0:
                rem_k = 0.0
            elif f_k <= 0.0:
                base_est = self.est_phases[k] * (speed_factor if k in (2, 3) else 1.0)
                rem_k = max(0.0, base_est - t_k)
            else:
                dt_since_pct = max(0.0, t_k - self.time_at_last_pct[k])
                rem_k = max(0.0, self.rem_at_last_pct[k] - dt_since_pct)
            remaining += rem_k

        return elapsed, remaining


def get_video_files_sorted(folder_path: str | Path) -> list[Path]:
    """
    Retourne la liste des fichiers vidéo (.mp4, .mts) d'un dossier,
    triés par ordre alphabétique croissant.
    """
    folder = Path(folder_path).expanduser().resolve()
    if not folder.exists() or not folder.is_dir():
        raise FileNotFoundError(f"Dossier introuvable ou invalide: {folder}")

    mp4_files = [
        p
        for p in folder.iterdir()
        if (
            p.is_file()
            and p.suffix.lower() in (".mp4", ".mts")
            and not p.name.startswith("._")
            and not p.name.startswith(".")
        )
    ]
    mp4_files.sort(key=lambda p: p.name.lower())
    return mp4_files


def build_output_path(folder_path: str | Path, output_dir: str | Path | None = None) -> Path:
    """
    Construit le chemin du fichier de sortie.
    Nom du fichier = nom du dossier source + .mp4
    """
    folder = Path(folder_path).expanduser().resolve()
    if output_dir is None:
        return folder / f"{folder.name}.mp4"

    target_dir = Path(output_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / f"{folder.name}.mp4"


def _escape_for_ffmpeg_concat(path: Path) -> str:
    """
    Échappe les apostrophes pour le format de fichier concat ffmpeg.
    """
    return str(path).replace("'", "'\\''")


def create_concat_file(mp4_files: list[Path]) -> Path:
    """
    Crée un fichier temporaire au format concat demuxer ffmpeg.
    """
    if not mp4_files:
        raise ValueError("Aucune vidéo à concaténer.")

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", encoding="utf-8", delete=False
    ) as tmp:
        concat_file = Path(tmp.name)
        for video in mp4_files:
            tmp.write(f"file '{_escape_for_ffmpeg_concat(video)}'\n")

    return concat_file


def _first_video_stream_bit_rate_bps(media_path: Path) -> int | None:
    """
    Débit déclaré (bit_rate) de la première piste vidéo, ou balise type BPS si présente.
    Retourne None si aucune métadonnée exploitable (fichiers VBR sans bit_rate, etc.).
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        str(media_path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "ffprobe est introuvable. Installe ffmpeg (ffprobe inclus) et vérifie le PATH."
        ) from exc
    data = json.loads(raw)
    for stream in data.get("streams", []):
        if stream.get("codec_type") != "video":
            continue
        br = stream.get("bit_rate")
        if br not in (None, "N/A", "0", 0, ""):
            try:
                v = int(br)
                if v > 0:
                    return v
            except (TypeError, ValueError):
                pass
        tags = stream.get("tags") or {}
        for key in ("BPS", "VARIANT_BITRATE", "variant_bitrate"):
            if key not in tags:
                continue
            try:
                v = int(tags[key])
                if v > 0:
                    return v
            except (TypeError, ValueError):
                pass
        break
    return None


_DEFAULT_MACOS_VIDEO_TOOLBOX_BITRATE_BPS = 40_000_000


def get_video_duration(media_path: Path) -> float:
    """
    Retourne la durée d'une vidéo en secondes en utilisant ffprobe.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True).strip()
        return float(raw)
    except Exception as exc:
        raise RuntimeError(
            f"Impossible de récupérer la durée pour {media_path}. ffprobe est-il installé ?"
        ) from exc


def _extract_stream_rotation(stream: dict) -> int:
    """Extrait l'angle de rotation (en degrés) depuis side_data_list ou tags.rotate."""
    for sd in stream.get("side_data_list", []) or []:
        if isinstance(sd, dict) and sd.get("rotation") is not None:
            try:
                return int(round(float(sd["rotation"]))) % 360
            except (TypeError, ValueError):
                pass
    rot_tag = (stream.get("tags") or {}).get("rotate")
    if rot_tag is not None:
        try:
            return int(round(float(rot_tag))) % 360
        except (TypeError, ValueError):
            pass
    return 0


def get_video_rotation(media_path: Path) -> int:
    """Retourne l'angle de rotation (0, 90, 180, 270) de la première piste vidéo."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream_side_data=rotation:stream_tags=rotate",
        "-of",
        "json",
        str(media_path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
        data = json.loads(raw)
        streams = data.get("streams", [])
        if not streams:
            return 0
        return _extract_stream_rotation(streams[0])
    except Exception:
        return 0


def get_video_properties(media_path: Path) -> tuple[int, int, str]:
    """
    Retourne la largeur, la hauteur d'affichage (en tenant compte de la rotation
    éventuelle 90°/270°) et le framerate (sous forme de fraction) de la première piste vidéo.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate:stream_side_data=rotation:stream_tags=rotate",
        "-of",
        "json",
        str(media_path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
        data = json.loads(raw)
        streams = data.get("streams", [])
        if not streams:
            raise ValueError("Aucun flux vidéo trouvé.")
        stream = streams[0]
        width = stream.get("width")
        height = stream.get("height")
        fps = stream.get("r_frame_rate")
        if width is None or height is None or fps is None:
            raise ValueError("Propriétés vidéo (largeur, hauteur, fps) incomplètes.")
        w_int, h_int = int(width), int(height)
        rot = _extract_stream_rotation(stream)
        if rot in (90, 270):
            w_int, h_int = h_int, w_int
        return w_int, h_int, str(fps)
    except Exception as exc:
        raise RuntimeError(
            f"Impossible de lire les propriétés vidéo de {media_path}: {exc}"
        ) from exc


def get_video_codec(media_path: Path) -> str:
    """
    Retourne le nom du codec de la première piste vidéo (ex: 'hevc', 'h264').
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    try:
        return subprocess.check_output(cmd, text=True).strip().lower()
    except Exception:
        return ""


def get_color_properties(media_path: Path) -> dict[str, str]:
    """
    Retourne les propriétés de couleur de la première piste vidéo.
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=color_space,color_transfer,color_primaries,pix_fmt,color_range",
        "-of", "json",
        str(media_path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
        data = json.loads(raw)
        return data.get("streams", [{}])[0]
    except Exception:
        return {}


def parse_fps(fps_str: str) -> float:
    """
    Parse un framerate sous forme de fraction (ex: "60/1", "2997/100") en float.
    """
    try:
        if "/" in fps_str:
            num, den = fps_str.split("/")
            return float(num) / float(den)
        return float(fps_str)
    except (ValueError, ZeroDivisionError):
        return 30.0  # Valeur de repli par défaut


def get_min_fps_properties(mp4_files: list[Path]) -> str:
    """
    Recherche toutes les vidéos et retourne la chaîne de framerate minimale (ex: "60/1").
    """
    min_fps_val = float("inf")
    min_fps_str = "60/1"

    for p in mp4_files:
        try:
            _, _, fps_str = get_video_properties(p)
            fps_val = parse_fps(fps_str)
            if fps_val < min_fps_val:
                min_fps_val = fps_val
                min_fps_str = fps_str
        except Exception:
            pass

    if min_fps_val == float("inf"):
        return "30/1"

    return min_fps_str


def _estimate_optimal_bitrate(mp4_files: list[Path]) -> int:
    """
    Estime le bitrate optimal pour le réencodage HEVC :
    Option 1 : taille_totale_fichiers / duree_totale_en_secondes (exprimé en bits/s)
    Option 2 : max des bitrates déclarés dans les métadonnées des sources
    Retourne le maximum des deux options.
    """
    total_size_bytes = sum(p.stat().st_size for p in mp4_files)

    total_duration = 0.0
    for p in mp4_files:
        try:
            total_duration += get_video_duration(p)
        except Exception:
            pass

    bitrate_opt1 = int((total_size_bytes * 8) / total_duration) if total_duration > 0.0 else 0

    rates: list[int] = []
    for p in mp4_files:
        bps = _first_video_stream_bit_rate_bps(p)
        if bps is not None:
            rates.append(bps)

    bitrate_opt2 = max(rates) if rates else 0

    # On choisit le maximum des deux pour préserver la qualité maximale
    chosen_bitrate = max(bitrate_opt1, bitrate_opt2)
    if chosen_bitrate == 0:
        chosen_bitrate = _DEFAULT_MACOS_VIDEO_TOOLBOX_BITRATE_BPS

    print(f"monteur_Video - Estimation du bitrate pour HEVC :", file=sys.stderr)
    print(f"  - Option 1 (Taille / Durée) : {bitrate_opt1 / 1_000_000:.2f} Mbps", file=sys.stderr)
    print(f"  - Option 2 (Max des sources) : {bitrate_opt2 / 1_000_000:.2f} Mbps", file=sys.stderr)
    print(f"  -> Bitrate sélectionné : {chosen_bitrate / 1_000_000:.2f} Mbps", file=sys.stderr)

    return chosen_bitrate


def _get_exact_video_bitrate(media_path: Path) -> int:
    """
    Retourne le bitrate exact de la piste vidéo d'un fichier pour le ré-encodage du générique.

    Contrairement à _estimate_optimal_bitrate (qui divise la taille TOTALE du fichier par la durée,
    incluant audio + métadonnées + overhead mp4), cette fonction utilise le bitrate déclaré
    de la piste vidéo uniquement, ce qui évite de sous-estimer le bitrate et de produire
    un fichier de sortie plus petit que la source.

    Fallback sur le bitrate global fichier/durée si la métadonnée n'est pas disponible.
    """
    # 1. Bitrate déclaré dans les métadonnées de la piste vidéo (le plus précis)
    bps = _first_video_stream_bit_rate_bps(media_path)
    if bps is not None and bps > 0:
        print(
            f"monteur_Video - Bitrate générique (métadonnée flux vidéo) : {bps / 1_000_000:.2f} Mbps",
            file=sys.stderr,
        )
        return bps

    # 2. Fallback : bitrate global conteneur (inclut audio, overhead — légèrement sur-estimé)
    try:
        duration = get_video_duration(media_path)
        size_bytes = media_path.stat().st_size
        if duration > 0.0:
            bps_fallback = int((size_bytes * 8) / duration)
            print(
                f"monteur_Video - Bitrate générique (taille/durée, fallback) : {bps_fallback / 1_000_000:.2f} Mbps",
                file=sys.stderr,
            )
            return bps_fallback
    except Exception:
        pass

    return _DEFAULT_MACOS_VIDEO_TOOLBOX_BITRATE_BPS


def extract_frame_bytes(video_path: Path, timestamp: float, width: int = 160, height: int = 90) -> bytes | None:
    """
    Extrait sous forme de bytes (RGB24 brut) l'image à un instant donné.
    Utilise une résolution réduite pour plus de rapidité et de robustesse.
    """
    cmd = [
        "ffmpeg",
        "-ss",
        f"{timestamp:.3f}",
        "-i",
        str(video_path),
        "-an",
        "-vframes",
        "1",
        "-f",
        "image2",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-y",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True
        )
        return proc.stdout
    except subprocess.CalledProcessError:
        return None


def _compute_freeze_timestamps(durations: list[float], total_duration: float) -> list[float]:
    """
    Calcule la liste exacte des timestamps (en secondes) qui seront échantillonnés
    lors de la Phase 3 (vérification des gels d'image).
    """
    valid_durs = [d for d in durations if d > 0.0]
    if not valid_durs or total_duration <= 0.0:
        return []

    shortest_dur = min(valid_durs)
    step = shortest_dur / 2.0
    if step < 1.0:
        step = 1.0  # Évite d'extraire trop de frames pour des vidéos minuscules

    timestamps: list[float] = []
    t = 0.0
    while t < total_duration:
        timestamps.append(t)
        t += step

    # Ajoute la fin de la vidéo (légèrement décalée pour éviter les erreurs de fin de fichier)
    t_end = max(0.0, total_duration - 0.1)
    if t_end > 0.0 and (not timestamps or t_end - timestamps[-1] > 0.1):
        timestamps.append(t_end)

    return timestamps


def check_video_for_freezes(
    video_path: Path,
    input_videos: list[Path],
    progress_callback: Callable[[float], None] | None = None,
    known_durations: list[float] | None = None,
    known_total_duration: float | None = None,
) -> list[tuple[float, float]]:
    """
    Vérifie si des portions de la vidéo concaténée sont figées.
    Compare les frames espacées de (durée de la vidéo la plus courte / 2).
    Retourne la liste des intervalles (t_debut, t_fin) figés.
    """
    if known_durations is not None:
        durations = [d for d in known_durations if d > 0.0]
    else:
        durations = []
        for p in input_videos:
            try:
                durations.append(get_video_duration(p))
            except Exception:
                pass

    if not durations:
        return []

    try:
        total_duration = get_video_duration(video_path)
    except Exception:
        if known_total_duration is not None and known_total_duration > 0.0:
            total_duration = known_total_duration
        else:
            return []

    timestamps = _compute_freeze_timestamps(durations, total_duration)
    if not timestamps:
        return []

    frozen_intervals: list[tuple[float, float]] = []
    prev_bytes = None
    prev_t = None

    total_checks = len(timestamps)
    for idx, ts in enumerate(timestamps):
        frame_bytes = extract_frame_bytes(video_path, ts, width=160, height=90)
        if frame_bytes is not None:
            if prev_bytes is not None and frame_bytes == prev_bytes:
                # Si deux images échantillonnées consécutives sont parfaitement identiques,
                # on suspecte une portion figée.
                frozen_intervals.append((prev_t, ts))
            prev_bytes = frame_bytes
            prev_t = ts

        if progress_callback and total_checks > 0:
            progress_callback(((idx + 1) / total_checks) * 100.0)

    return frozen_intervals


def is_hwaccel_compatible(media_path: Path) -> bool:
    """
    Vérifie si la vidéo peut être décodée matériellement via videotoolbox.
    Videotoolbox ne supporte pas le H.264 entrelacé (souvent présent dans les .MTS).
    """
    if sys.platform != "darwin":
        return False
    
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,field_order",
        "-of", "json",
        str(media_path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
        data = json.loads(raw)
        stream = data.get("streams", [])[0]
        codec = stream.get("codec_name")
        field_order = stream.get("field_order", "unknown")
        
        if codec not in ("h264", "hevc", "prores"):
            return False
            
        if field_order in ("tb", "bt", "tt", "bb"):
            return False
            
        if media_path.suffix.lower() == ".mts" and field_order == "unknown":
            return False
            
        return True
    except Exception:
        return False


def reencode_single_video(
    input_path: Path,
    output_path: Path,
    width: int,
    height: int,
    fps: str,
    target_bitrate: int,
    progress_callback: Callable[[float], None] | None = None,
    underwater_filter: bool = False,
    warning_callback: Callable[[str], None] | None = None,
    eco_mode: bool = False,
    set_process_callback: Callable[[subprocess.Popen], None] | None = None,
    target_color_props: dict[str, str] | None = None,
    force_reencode: bool = False,
    intro_data: dict | None = None,
    trim_start: float = 0.0,
    trim_duration: float | None = None,
) -> None:
    """
    Réencode un fichier vidéo individuel en HEVC avec la résolution,
    le framerate (FPS) et le bitrate cibles, et appelle le callback de progression.
    Supporte le découpage temporel (trim_start / trim_duration) via seek rapide avant -i.
    """
    source_codec = get_video_codec(input_path)
    try:
        src_w, src_h, _ = get_video_properties(input_path)
    except Exception:
        src_w, src_h = 0, 0
        
    is_already_hevc = (source_codec == "hevc")
    same_resolution = (src_w == width and src_h == height)
    
    # Récupération des couleurs
    source_color_props = get_color_properties(input_path)
    
    same_color = True
    if target_color_props:
        same_color = (
            source_color_props.get("pix_fmt") == target_color_props.get("pix_fmt") and
            source_color_props.get("color_primaries") == target_color_props.get("color_primaries") and
            source_color_props.get("color_transfer") == target_color_props.get("color_transfer") and
            source_color_props.get("color_space") == target_color_props.get("color_space")
        )
        
    is_trimmed = (trim_start > 0.01) or (trim_duration is not None)
    src_rot = get_video_rotation(input_path)
    copy_video = is_already_hevc and same_resolution and same_color and (src_rot == 0) and not force_reencode and not is_trimmed

    # Durée effective de ce segment pour le suivi
    full_duration = get_video_duration(input_path)
    duration = max(0.1, float(trim_duration)) if trim_duration is not None else max(0.1, full_duration - max(0.0, trim_start))
    
    # On utilise les propriétés de couleur cibles si fournies, sinon celles de la source
    color_props = target_color_props if target_color_props else source_color_props
    pix_fmt_orig = color_props.get("pix_fmt")
    
    v_idx, a_idx = _first_video_and_audio_stream_indices(input_path)
    ffmpeg_logs = []

    def run_ffmpeg(hwaccel: bool, software_encode: bool = False) -> bool:
        if intro_data is not None:
            # Mode Générique : simple overlay texte sur les 5 dernières secondes (sans flou lourd)
            cmd = ["ffmpeg", "-y", "-progress", "-", "-err_detect", "ignore_err"]

            if trim_start > 0.0:
                cmd.extend(["-ss", f"{trim_start:.4f}"])
            cmd.extend(["-i", str(input_path)])

            has_text = bool(intro_data.get("text_img_path") and Path(intro_data["text_img_path"]).exists())
            if has_text:
                cmd.extend(["-loop", "1", "-i", str(intro_data["text_img_path"])])

            text_start = max(0.0, duration - 5.0)
            filter_pix = "yuv420p10le" if pix_fmt_orig == "yuv420p10le" else "yuv420p"

            if has_text:
                filter_complex = (
                    f"[0:v]scale={width}:{height}[main];"
                    f"[main]split[base][to_blur];"
                    f"[to_blur]scale=iw/8:ih/8,gblur=sigma=3,scale={width}:{height}:flags=bicubic[blurred];"
                    f"[base][blurred]overlay=0:0:enable='gte(t,{text_start:.3f})':shortest=1[bg_blur];"
                    f"[1:v]scale={width}:{height}[text_scaled];"
                    f"[bg_blur][text_scaled]overlay=0:0:enable='gte(t,{text_start:.3f})':shortest=1,format={filter_pix}[outv]"
                )
                cmd.extend(["-filter_complex", filter_complex])
                cmd.extend(["-map", "[outv]", "-map", "0:a?"])
                cmd.extend(["-t", f"{duration:.3f}"])
            else:
                filter_complex = (
                    f"[0:v]scale={width}:{height}[main];"
                    f"[main]split[base][to_blur];"
                    f"[to_blur]scale=iw/8:ih/8,gblur=sigma=3,scale={width}:{height}:flags=bicubic[blurred];"
                    f"[base][blurred]overlay=0:0:enable='gte(t,{text_start:.3f})':shortest=1,format={filter_pix}[outv]"
                )
                cmd.extend(["-filter_complex", filter_complex])
                cmd.extend(["-map", "[outv]", "-map", "0:a?"])
                cmd.extend(["-t", f"{duration:.3f}"])

            cmd.extend(["-fps_mode", "cfr", "-r", str(fps)])

            # Encodeur matériel ultra-rapide sur Mac (hevc_videotoolbox) ou fallback logiciel
            if software_encode or sys.platform != "darwin":
                cmd.extend(["-c:v", "libx265", "-preset", "ultrafast", "-crf", "20"])
            else:
                cmd.extend(["-c:v", "hevc_videotoolbox", "-b:v", str(target_bitrate)])

            if pix_fmt_orig == "yuv420p10le":
                cmd.extend(["-pix_fmt", "p010le"])
            else:
                cmd.extend(["-pix_fmt", "yuv420p"])

            cmd.extend(["-tag:v", "hvc1", "-video_track_timescale", "90000"])

            if color_props:
                if color_props.get("color_primaries") and color_props["color_primaries"] != "unknown":
                    cmd.extend(["-color_primaries", color_props["color_primaries"]])
                if color_props.get("color_transfer") and color_props["color_transfer"] != "unknown":
                    cmd.extend(["-color_trc", color_props["color_transfer"]])
                if color_props.get("color_space") and color_props["color_space"] != "unknown":
                    cmd.extend(["-colorspace", color_props["color_space"]])
                if color_props.get("color_range") and color_props["color_range"] != "unknown":
                    cmd.extend(["-color_range", "pc" if color_props["color_range"] == "pc" else "tv"])

            cmd.extend(["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "256k", str(output_path)])
        else:
            # Mode d'encodage standard
            cmd = ["ffmpeg", "-y"]
            # hwaccel désactivé pour éviter les zones grises au décodage des vidéos DJI
                
            cmd.extend(["-progress", "-", "-err_detect", "ignore_err"])
            if eco_mode:
                cmd.extend(["-threads", "4", "-filter_threads", "4"])
                
            if sys.platform.startswith("linux") and not software_encode:
                cmd.extend(["-vaapi_device", "/dev/dri/renderD128"])
                
            if trim_start > 0.0:
                cmd.extend(["-ss", f"{trim_start:.4f}"])
            cmd.extend(["-i", str(input_path)])
            
            if a_idx is None:
                cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
    
            cmd.extend(["-map", f"0:{v_idx}"])
            if a_idx is not None:
                cmd.extend(["-map", f"0:{a_idx}"])
            else:
                cmd.extend(["-map", "1:a:0"])

            if is_trimmed:
                cmd.extend(["-t", f"{duration:.4f}"])

            if copy_video and not underwater_filter:
                cmd.extend(["-c:v", "copy"])
            else:
                vf_filters = []
                if not same_resolution:
                    vf_filters.append(f"scale={width}:{height}")
            
                if underwater_filter:
                    vf_filters.append("colorchannelmixer=rr=1:rg=0:rb=0.3:bb=0.8")
                    vf_filters.append("eq=contrast=1.15:saturation=1.15:brightness=0.1")
            
                pix_fmt = pix_fmt_orig
                if sys.platform.startswith("linux") and not software_encode:
                    vf_filters.append("scale=format=nv12,hwupload")
                    pix_fmt = None
                else:
                    if pix_fmt == "yuvj420p": pix_fmt = "yuv420p"
                    elif pix_fmt == "yuv420p10le": pix_fmt = "p010le"
                    elif not pix_fmt or "yuv" not in pix_fmt: pix_fmt = "yuv420p"

                if vf_filters:
                    cmd.extend(["-vf", ",".join(vf_filters)])
            
                cmd.extend(["-fps_mode", "cfr", "-r", str(fps)])
        
                # Sélection de l'encodeur
                if software_encode:
                    cmd.extend(["-c:v", "libx265", "-preset", "fast", "-b:v", str(target_bitrate)])
                elif sys.platform == "darwin":
                    cmd.extend(["-c:v", "hevc_videotoolbox", "-b:v", str(target_bitrate)])
                elif sys.platform.startswith("linux"):
                    cmd.extend(["-c:v", "hevc_vaapi", "-b:v", str(target_bitrate)])
                else:
                    cmd.extend(["-c:v", "libx265", "-preset", "fast", "-b:v", str(target_bitrate)])

                if pix_fmt:
                    cmd.extend(["-pix_fmt", pix_fmt])
            
                if color_props.get("color_primaries") and color_props["color_primaries"] != "unknown":
                    cmd.extend(["-color_primaries", color_props["color_primaries"]])
                if color_props.get("color_transfer") and color_props["color_transfer"] != "unknown":
                    cmd.extend(["-color_trc", color_props["color_transfer"]])
                if color_props.get("color_space") and color_props["color_space"] != "unknown":
                    cmd.extend(["-colorspace", color_props["color_space"]])
                if color_props.get("color_range") and color_props["color_range"] != "unknown":
                    cmd.extend(["-color_range", "pc" if color_props["color_range"] == "pc" else "tv"])
            
                cmd.extend(["-tag:v", "hvc1", "-video_track_timescale", "90000"])

            cmd.extend(["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "256k"])
            if a_idx is None:
                cmd.append("-shortest")
            cmd.append(str(output_path))
    
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "ffmpeg est introuvable. Installe ffmpeg et vérifie qu'il est dans le PATH."
            ) from exc

        if set_process_callback:
            set_process_callback(process)

        hwaccel_error_detected = False
        if process.stdout:
            for line in process.stdout:
                line = line.strip()
                if hwaccel and (
                    "hardware accelerator failed to decode picture" in line or 
                    "vt decoder cb: output image buffer is null" in line or 
                    "Error submitting packet to decoder" in line
                ):
                    hwaccel_error_detected = True
                    process.terminate()
                    break
                is_progress = False
                for prefix in (
                    "frame=", "fps=", "stream_", "bitrate=", "total_size=", 
                    "out_time_us=", "out_time_ms=", "out_time=", 
                    "dup_frames=", "drop_frames=", "speed=", "progress="
                ):
                    if line.startswith(prefix):
                        is_progress = True
                        if prefix == "out_time_us=":
                            try:
                                us = int(line.split("=")[1])
                                current_secs = us / 1_000_000.0
                                if duration > 0.0:
                                    pct = min(100.0, (current_secs / duration) * 100.0)
                                    if progress_callback:
                                        progress_callback(pct)
                            except (IndexError, ValueError):
                                pass
                        break
                        
                if not is_progress:
                    ffmpeg_logs.append(line)
                    if len(ffmpeg_logs) > 30:
                        ffmpeg_logs.pop(0)
                    print(line, file=sys.stderr)

        process.wait()
        if hwaccel_error_detected:
            return False
        return process.returncode == 0

    success = False
    if not copy_video:
        # Essai 1 : Accélération matérielle (si supporté par l'OS/décodeur)
        success = run_ffmpeg(hwaccel=is_hwaccel_compatible(input_path), software_encode=False)
        if not success:
            msg = f"⚠️ Échec du décodage/encodage matériel pour {input_path.name}, tentative en 100% logiciel..."
            print(msg, file=sys.stderr)
            if warning_callback:
                warning_callback(msg)
            
    if not success:
        # Essai 2 : Fallback logiciel robuste (libx265)
        success = run_ffmpeg(hwaccel=False, software_encode=True)

    if not success:
        log_str = "\n".join(ffmpeg_logs[-15:])
        raise RuntimeError(
            f"Le réencodage du segment {input_path.name} a échoué (matériel et logiciel).\n\n"
            f"Détails de l'erreur FFmpeg :\n{log_str}"
        )


def _first_video_and_audio_stream_indices(media_path: Path) -> tuple[int, int | None]:
    """
    Retourne les index ffprobe de la première piste vidéo et de la première piste audio.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        str(media_path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "ffprobe est introuvable. Installe ffmpeg (ffprobe inclus) et vérifie le PATH."
        ) from exc
    data = json.loads(raw)
    v_idx: int | None = None
    a_idx: int | None = None
    for stream in data.get("streams", []):
        ct = stream.get("codec_type")
        idx = stream.get("index")
        if idx is None or ct not in ("video", "audio"):
            continue
        if ct == "video" and v_idx is None:
            v_idx = int(idx)
        elif ct == "audio" and a_idx is None:
            a_idx = int(idx)
    if v_idx is None:
        raise RuntimeError(f"Aucune piste vidéo trouvée dans: {media_path}")
    return v_idx, a_idx


def generate_intro_only(
    intro_video: Path,
    output_path: Path,
    intro_bg: Path | None = None,
    intro_font: Path | None = None,
    intro_texts: tuple[str, str, str] = ("", "", ""),
    progress_callback: Callable[[int, float, int, int], None] | None = None,
    warning_callback: Callable[[str], None] | None = None,
    eco_mode: bool = False,
    set_process_callback: Callable[[subprocess.Popen], None] | None = None,
) -> Path:
    """
    Génère uniquement le générique (sans dossier de vidéos source).
    Le fichier de sortie est écrit à output_path.
    Retourne le chemin du fichier créé.
    """
    if not intro_video.exists():
        raise FileNotFoundError(f"Vidéo de générique introuvable : {intro_video}")

    # Mode générique toujours activé (flou sur les 5 dernières secondes)
    intro_data: dict = {}
    if intro_font and intro_font.exists():
        saison, date, episode = intro_texts
        if saison or date or episode:
            text_img_path = output_path.parent / "text_overlay_tmp.png"
            if generate_text_overlay(saison, date, episode, str(intro_font), str(text_img_path)):
                intro_data = {
                    "text_img_path": str(text_img_path)
                }

    iw, ih, _ = get_video_properties(intro_video)
    ifps = get_min_fps_properties([intro_video])
    icprops = get_color_properties(intro_video)
    ibitrate = _get_exact_video_bitrate(intro_video)

    def intro_cb(pct: float):
        if progress_callback:
            progress_callback(0, pct, 1, 1)

    reencode_single_video(
        input_path=intro_video,
        output_path=output_path,
        width=iw,
        height=ih,
        fps=ifps,
        target_bitrate=ibitrate,
        progress_callback=intro_cb,
        underwater_filter=False,
        warning_callback=warning_callback,
        eco_mode=eco_mode,
        set_process_callback=set_process_callback,
        target_color_props=icprops,
        force_reencode=True,
        intro_data=intro_data,
    )
    intro_cb(100.0)

    # Nettoyage de l'image temporaire
    tmp_img = output_path.parent / "text_overlay_tmp.png"
    if tmp_img.exists():
        tmp_img.unlink(missing_ok=True)

    return output_path


def _compute_intro_hash_and_cache_path(
    intro_video: Path,
    width: int,
    height: int,
    fps: str,
    target_color_props: dict[str, str],
    intro_font: Path | None,
    intro_texts: tuple[str, ...],
) -> tuple[str, Path, Path]:
    """
    Calcule le hash unique du générique et le chemin de son fichier en cache.
    Retourne (intro_hash, cached_intro_path, intro_cache_dir).
    """
    cache_dir = Path(__file__).resolve().parent / "Cache_Monteur"
    intro_cache_dir = cache_dir / "Intro_Cache"
    intro_encode_version = "blur_fast_v7"
    c_fmt = target_color_props.get("pix_fmt", "")
    c_pri = target_color_props.get("color_primaries", "")
    c_trc = target_color_props.get("color_transfer", "")
    c_spc = target_color_props.get("color_space", "")

    intro_hash_str = (
        f"{intro_video.stat().st_size}_{intro_video.name}_{intro_encode_version}_"
        f"{width}x{height}_{fps}_{c_fmt}_{c_pri}_{c_trc}_{c_spc}"
    )
    saison = intro_texts[0] if len(intro_texts) > 0 else ""
    date = intro_texts[1] if len(intro_texts) > 1 else ""
    episode = intro_texts[2] if len(intro_texts) > 2 else ""
    subtitle = intro_texts[3] if len(intro_texts) > 3 else ""
    if intro_font and intro_font.exists() and (saison or date or episode or subtitle):
        intro_hash_str += f"_{intro_font.stat().st_size}_{saison}_{date}_{episode}"
        if subtitle:
            intro_hash_str += f"_{subtitle}"

    intro_hash = hashlib.md5(intro_hash_str.encode("utf-8")).hexdigest()[:16]
    cached_intro_path = intro_cache_dir / f"Generique_{intro_hash}.mp4"
    return intro_hash, cached_intro_path, intro_cache_dir


def compute_workload_metrics(
    folder_path: str | Path,
    subfolders_mode: bool,
    exclude_files: set[Path] | None = None,
    output_dir: Path | None = None,
    intro_video: Path | None = None,
    intro_font: Path | None = None,
    intro_texts: tuple[str, str, str] = ("", "", ""),
    duration_cache: dict[Path, float] | None = None,
    cut_intervals_by_file: dict[str, list[tuple[float, float]]] | None = None,
) -> dict[str, float | int]:
    """
    Analyse précisément la charge de travail réelle (taille, durée, générique en cache ou non,
    segments déjà en cache de reprise, nombre exact de vérifications en Phase 3) avant de
    lancer le montage, afin d'estimer au plus juste chacune des 4 phases.
    """
    dur_map = duration_cache if duration_cache is not None else {}

    def _get_dur(p: Path) -> float:
        if p in dur_map:
            return dur_map[p]
        try:
            d = get_video_duration(p)
        except Exception:
            d = 0.0
        dur_map[p] = d
        return d

    base = Path(folder_path).expanduser().resolve()
    target_folders: list[Path] = []
    if subfolders_mode and base.exists() and base.is_dir():
        target_folders = sorted([p for p in base.iterdir() if p.is_dir()], key=lambda p: p.name.lower())
    elif base.exists() and base.is_dir():
        target_folders = [base]

    total_size_bytes = 0
    total_video_duration_s = 0.0
    intro_encode_duration_s = 0.0
    intro_encode_size_bytes = 0
    p1_encode_duration_s = 0.0
    p1_encode_size_bytes = 0
    p3_total_checks = 0
    seen_intro_hashes: set[str] = set()

    has_intro = bool(intro_video and intro_video.exists())
    intro_dur = _get_dur(intro_video) if has_intro and intro_video else 0.0
    intro_size = intro_video.stat().st_size if has_intro and intro_video else 0
    cache_root = Path(__file__).resolve().parent / "Cache_Monteur"

    for fld in target_folders:
        try:
            mp4_files = get_video_files_sorted(fld)
        except Exception:
            continue
        if exclude_files:
            mp4_files = [p for p in mp4_files if p not in exclude_files]

        eff_out_dir = (output_dir or fld.parent) if subfolders_mode else output_dir
        expected_output = build_output_path(fld, output_dir=eff_out_dir)
        mp4_files = [
            p for p in mp4_files
            if p.resolve() != expected_output.resolve()
            and not p.name.endswith("_HEVC.mp4")
            and not p.name.startswith("A_Generique_")
        ]
        if not mp4_files:
            continue

        raw_durs = [_get_dur(p) for p in mp4_files]
        fld_sizes = [p.stat().st_size if p.exists() else 0 for p in mp4_files]
        cuts_map = cut_intervals_by_file or {}
        fld_durs = []
        fld_eff_sizes = []
        for idx, p in enumerate(mp4_files):
            raw_d = raw_durs[idx]
            raw_s = fld_sizes[idx]
            cuts = cuts_map.get(p.name) or cuts_map.get("__default__", [])
            if cuts and raw_d > 0:
                kept = compute_kept_segments(cuts, raw_d)
                eff_d = sum(e - s for s, e in kept)
                fld_durs.append(eff_d)
                fld_eff_sizes.append(int(raw_s * (eff_d / raw_d)))
            else:
                fld_durs.append(raw_d)
                fld_eff_sizes.append(raw_s)

        fld_total_dur = sum(fld_durs)
        fld_total_size = sum(fld_eff_sizes)

        total_video_duration_s += fld_total_dur
        total_size_bytes += fld_total_size

        try:
            width, height, _ = get_video_properties(mp4_files[0])
            fps = get_min_fps_properties(mp4_files)
            target_color_props = get_color_properties(mp4_files[0])
        except Exception:
            width, height, fps, target_color_props = 0, 0, "30/1", {}

        # Vérifier si le générique devra être encodé ou s'il est déjà dans Intro_Cache
        if has_intro and intro_video and width > 0:
            fld_intro_texts = (*intro_texts[:3], fld.name) if subfolders_mode else intro_texts
            intro_hash, cached_intro_path, _ = _compute_intro_hash_and_cache_path(
                intro_video, width, height, fps, target_color_props, intro_font, fld_intro_texts
            )
            is_cached = cached_intro_path.exists() and cached_intro_path.stat().st_size > 10000
            if not is_cached and intro_hash not in seen_intro_hashes:
                seen_intro_hashes.add(intro_hash)
                intro_encode_duration_s += intro_dur
                intro_encode_size_bytes += intro_size

        # Vérifier si certains segments sont déjà prêts dans le cache de reprise
        folder_hash = hashlib.md5(str(fld.resolve()).encode()).hexdigest()
        state_file = cache_root / folder_hash / "state.json"
        completed_files: dict[str, str] = {}
        if state_file.exists():
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    st = json.load(f)
                    if (
                        st.get("width") == width
                        and st.get("height") == height
                        and st.get("fps") == fps
                        and st.get("target_color_props") == target_color_props
                    ):
                        completed_files = st.get("completed_files", {})
            except Exception:
                pass

        for idx, p in enumerate(mp4_files):
            p_str = str(p.resolve())
            if p_str in completed_files:
                cf = Path(completed_files[p_str])
                if cf.exists() and cf.stat().st_size > 0:
                    continue
            p1_encode_duration_s += fld_durs[idx]
            p1_encode_size_bytes += fld_eff_sizes[idx]

        # Calcul exact du nombre de vérifications en Phase 3 pour ce dossier
        durs_for_freeze = ([intro_dur] if has_intro and intro_dur > 0 else []) + fld_durs
        tot_dur_for_freeze = fld_total_dur + (intro_dur if has_intro and intro_dur > 0 else 0.0)
        p3_total_checks += len(_compute_freeze_timestamps(durs_for_freeze, tot_dur_for_freeze))

    return {
        "total_size_bytes": total_size_bytes,
        "total_video_duration_s": total_video_duration_s,
        "intro_encode_duration_s": intro_encode_duration_s,
        "intro_encode_size_bytes": intro_encode_size_bytes,
        "p1_encode_duration_s": p1_encode_duration_s,
        "p1_encode_size_bytes": p1_encode_size_bytes,
        "p3_total_checks": p3_total_checks,
    }


def cleanup_unused_video_cache(
    cache_dir: Path,
    keep_temp_dir: Path | None = None,
    max_intro_files: int = 2,
    stale_hours: float = 24.0,
) -> None:
    """
    Supprime les fichiers vidéo temporaires/obsolètes de Cache_Monteur :
    - tous les tmp_*.mp4 inachevés dans Intro_Cache ;
    - les anciens Generique_*.mp4 au-delà des `max_intro_files` plus récents ;
    - les anciens dossiers de session (<hash>) plus vieux que `stale_hours`
      (sauf `keep_temp_dir` s'il est fourni pour la reprise en cours).
    """
    if not cache_dir.exists():
        return

    now = time.time()
    stale_secs = max(0.0, stale_hours) * 3600.0
    keep_resolved = keep_temp_dir.resolve() if keep_temp_dir is not None else None

    intro_cache_dir = cache_dir / "Intro_Cache"
    if intro_cache_dir.is_dir():
        for tmp_f in intro_cache_dir.glob("tmp_*.mp4"):
            try:
                tmp_f.unlink()
            except Exception:
                pass

        for png_f in intro_cache_dir.glob("text_overlay_*.png"):
            try:
                if now - png_f.stat().st_mtime > stale_secs:
                    png_f.unlink()
            except Exception:
                pass

        if max_intro_files >= 0:
            gen_files = []
            for gf in intro_cache_dir.glob("Generique_*.mp4"):
                try:
                    gen_files.append((gf.stat().st_mtime, gf))
                except Exception:
                    pass
            gen_files.sort(key=lambda item: item[0], reverse=True)
            for _, old_gf in gen_files[max_intro_files:]:
                try:
                    old_gf.unlink()
                except Exception:
                    pass

    for child in cache_dir.iterdir():
        if not child.is_dir() or child.name == "Intro_Cache":
            continue
        if keep_resolved is not None and child.resolve() == keep_resolved:
            continue
        try:
            state_f = child / "state.json"
            ref_mtime = state_f.stat().st_mtime if state_f.exists() else child.stat().st_mtime
            if now - ref_mtime > stale_secs:
                shutil.rmtree(child, ignore_errors=True)
        except Exception:
            pass


def concatenate_videos(
    folder_path: str | Path,
    get_output_dir: Callable[[], str | Path | None] = lambda: None,
    overwrite: bool = True,
    progress_callback: Callable[[int, float, int, int], None] | None = None,
    underwater_filter: bool = False,
    exclude_files: set[Path] | None = None,
    warning_callback: Callable[[str], None] | None = None,
    eco_mode: bool = False,
    get_intro_video: Callable[[], Path | None] = lambda: None,
    set_process_callback: Callable[[subprocess.Popen], None] | None = None,
    get_intro_bg: Callable[[], Path | None] = lambda: None,
    get_intro_font: Callable[[], Path | None] = lambda: None,
    get_intro_texts: Callable[[], tuple[str, str, str]] = lambda: ("", "", ""),
    stats_out: dict | None = None,
    get_active_time: Callable[[], float] = time.time,
    cut_intervals_by_file: dict[str, list[tuple[float, float]]] | None = None,
) -> tuple[Path, list[tuple[float, float]], int]:
    """
    Concatène toutes les vidéos d'un dossier:
    - tri alphabétique croissant
    - sortie nommée comme le dossier source
    - réencodage individuel de chaque vidéo en HEVC (résolution de la 1ère vidéo, FPS minimal)
    - concaténation rapide par copie des fichiers temporaires réencodés
    - vérification après concaténation des zones figées
    """
    folder = Path(folder_path).expanduser().resolve()
    
    # 0. Exclure le potentiel fichier de sortie s'il est dans le même dossier
    output_dir_resolved = get_output_dir()
    expected_output = build_output_path(folder, output_dir=output_dir_resolved)
    
    mp4_files = get_video_files_sorted(folder_path)
    if exclude_files:
        mp4_files = [p for p in mp4_files if p not in exclude_files]
        
    mp4_files = [
        p for p in mp4_files 
        if p.resolve() != expected_output.resolve() 
        and not p.name.endswith("_HEVC.mp4")
        and not p.name.startswith("A_Generique_")
    ]
        
    if not mp4_files:
        raise ValueError("Aucun fichier vidéo (.mp4, .mts) trouvé dans le dossier (ou tous ont été exclus).")

    # Nettoyage d'anciens fichiers résiduels éventuels dans le dossier source
    for f in folder.glob("A_Generique_*.mp4"):
        f.unlink(missing_ok=True)
    for f in folder.glob("text_overlay.png"):
        f.unlink(missing_ok=True)

    # 1. Récupérer les propriétés de la première vidéo (résolution) et le FPS minimal de l'ensemble
    width, height, _ = get_video_properties(mp4_files[0])
    fps = get_min_fps_properties(mp4_files)
    target_color_props = get_color_properties(mp4_files[0])

    # 2. L'estimation du bitrate se fait sur les vidéos principales
    target_bitrate = _estimate_optimal_bitrate(mp4_files)

    # 3. Gestion et mise en cache centralisée du Générique (encodé une seule fois pour toutes les vidéos/dossiers)
    CACHE_DIR = Path(__file__).resolve().parent / "Cache_Monteur"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    INTRO_CACHE_DIR = CACHE_DIR / "Intro_Cache"
    INTRO_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    phase0_s = 0.0
    intro_encoded_dur = 0.0
    intro_encoded_bytes = 0
    generated_intro = False
    cached_intro_path: Path | None = None
    intro_video = get_intro_video()
    if intro_video and intro_video.exists():
        intro_font = get_intro_font()
        raw_texts = get_intro_texts()
        saison = raw_texts[0] if len(raw_texts) > 0 else ""
        date = raw_texts[1] if len(raw_texts) > 1 else ""
        episode = raw_texts[2] if len(raw_texts) > 2 else ""
        subtitle = raw_texts[3] if len(raw_texts) > 3 else ""

        intro_hash, cached_intro_path, _ = _compute_intro_hash_and_cache_path(
            intro_video, width, height, fps, target_color_props, intro_font, (saison, date, episode, subtitle)
        )

        intro_data: dict = {}
        if intro_font and intro_font.exists() and (saison or date or episode or subtitle):
            text_key = f"{intro_font.stat().st_size}_{saison}_{date}_{episode}"
            if subtitle:
                text_key += f"_{subtitle}"
            text_hash = hashlib.md5(text_key.encode("utf-8")).hexdigest()[:10]
            text_img_path = INTRO_CACHE_DIR / f"text_overlay_{text_hash}.png"
            if generate_text_overlay(saison, date, episode, str(intro_font), str(text_img_path), subtitle=subtitle):
                intro_data = {"text_img_path": str(text_img_path)}

        # Si le générique existe déjà avec ces propriétés exactes, on le réutilise directement (0s d'encodage)
        if cached_intro_path.exists() and cached_intro_path.stat().st_size > 10000:
            print(f"monteur_Video - Générique réutilisé depuis le cache : {cached_intro_path.name}", file=sys.stderr)
            generated_intro = True
            if progress_callback:
                progress_callback(0, 100.0, 0, 0)
        else:
            def intro_cb(pct: float):
                if progress_callback:
                    progress_callback(0, pct, 0, 0)
            
            t_p0_start = get_active_time()
            intro_cb(0.0)
            try:
                ibitrate = _get_exact_video_bitrate(intro_video)
                temp_encode_path = INTRO_CACHE_DIR / f"tmp_{intro_hash}.mp4"
                reencode_single_video(
                    input_path=intro_video,
                    output_path=temp_encode_path,
                    width=width,
                    height=height,
                    fps=fps,
                    target_bitrate=ibitrate,
                    progress_callback=intro_cb,
                    underwater_filter=False,
                    warning_callback=warning_callback,
                    eco_mode=eco_mode,
                    target_color_props=target_color_props,
                    force_reencode=True,
                    intro_data=intro_data,
                )
                if temp_encode_path.exists() and temp_encode_path.stat().st_size > 10000:
                    temp_encode_path.replace(cached_intro_path)
                    generated_intro = True
                    phase0_s = max(0.0, get_active_time() - t_p0_start)
                    try:
                        intro_encoded_dur = get_video_duration(intro_video)
                    except Exception:
                        intro_encoded_dur = 0.0
                    intro_encoded_bytes = intro_video.stat().st_size
                intro_cb(100.0)
            except Exception as e:
                if warning_callback:
                    warning_callback(f"Erreur création générique: {e}")

    # Pré-vérification : si une seule vidéo nécessite un ré-encodage, on force le ré-encodage de TOUTES
    # les vidéos pour garantir une uniformité parfaite des métadonnées (timescale, SPS/PPS)
    # et éviter les gels d'images lors de la concaténation.
    force_reencode_all = generated_intro
    for p in mp4_files:
        codec = get_video_codec(p)
        if codec != "hevc":
            force_reencode_all = True
            break
        try:
            w, h, _ = get_video_properties(p)
        except Exception:
            w, h = 0, 0
        if w != width or h != height:
            force_reencode_all = True
            break
        if get_video_rotation(p) != 0:
            force_reencode_all = True
            break
        c_props = get_color_properties(p)
        if (c_props.get("pix_fmt") != target_color_props.get("pix_fmt") or
            c_props.get("color_primaries") != target_color_props.get("color_primaries") or
            c_props.get("color_transfer") != target_color_props.get("color_transfer") or
            c_props.get("color_space") != target_color_props.get("color_space")):
            force_reencode_all = True
            break

    # 4. Dossier de cache local pour les segments de ce dossier
    folder_hash = hashlib.md5(str(Path(folder_path).resolve()).encode()).hexdigest()
    temp_dir = CACHE_DIR / folder_hash
    temp_dir.mkdir(parents=True, exist_ok=True)
    cleanup_unused_video_cache(CACHE_DIR, keep_temp_dir=temp_dir, max_intro_files=2, stale_hours=24.0)

    temp_files: list[Path] = []

    # Calculer la liste des segments conservés (après troncature éventuelle) et la durée totale
    cuts_map = cut_intervals_by_file or {}
    segment_jobs: list[tuple[Path, float, float, str]] = []
    total_duration = 0.0
    file_durations: list[float] = []
    for p in mp4_files:
        try:
            raw_dur = get_video_duration(p)
        except Exception:
            raw_dur = 0.0
        cuts = cuts_map.get(p.name) or cuts_map.get("__default__", [])
        if cuts and raw_dur > 0.0:
            kept = compute_kept_segments(cuts, raw_dur)
            for s_seg, e_seg in kept:
                seg_dur = e_seg - s_seg
                file_durations.append(seg_dur)
                total_duration += seg_dur
                segment_jobs.append((p, s_seg, seg_dur, f"{p.resolve()}@{s_seg:.3f}-{e_seg:.3f}"))
        else:
            file_durations.append(raw_dur)
            total_duration += raw_dur
            segment_jobs.append((p, 0.0, raw_dur, str(p.resolve())))

    intro_clip_dur = 0.0
    if generated_intro and cached_intro_path and cached_intro_path.exists():
        try:
            intro_clip_dur = get_video_duration(cached_intro_path)
            total_duration += intro_clip_dur
        except Exception:
            pass

    # Vérification de l'espace disque (avertissement uniquement, on ne bloque plus)
    # L'estimation basée sur le bitrate est souvent trop haute, on prend la taille totale des sources
    total_source_bytes = sum(p.stat().st_size for p in mp4_files)
    margin_bytes = total_source_bytes * 0.8  # Le HEVC compresse bien, on estime à 80% de la source
    try:
        free_space = shutil.disk_usage(temp_dir).free
        if free_space < margin_bytes:
            msg = f"Attention : Espace disque potentiellement insuffisant pour le cache ({temp_dir.anchor}). Requis estimé: {margin_bytes/1_000_000_000:.1f} Go, Disponible: {free_space/1_000_000_000:.1f} Go. Le traitement risque d'échouer."
            print(msg)
            if warning_callback:
                warning_callback(msg)
    except Exception:
        pass

    state_file = temp_dir / "state.json"
    completed_files = {}
    
    if state_file.exists():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state = json.load(f)
                if (state.get("width") == width and 
                    state.get("height") == height and 
                    state.get("fps") == fps and 
                    state.get("target_bitrate") == target_bitrate and
                    state.get("target_color_props") == target_color_props):
                    completed_files = state.get("completed_files", {})
        except Exception:
            pass

    phase1_s = 0.0
    p1_encoded_dur = 0.0
    p1_encoded_bytes = 0
    phase2_s = 0.0

    try:
        t_p1_start = get_active_time()
        if progress_callback:
            progress_callback(1, 0.0, 1, 1)

        completed_duration = 0.0
        for i, (p, s_seg, dur, cache_key) in enumerate(segment_jobs):
            temp_file = temp_dir / f"segment_{i:04d}.mp4"

            if cache_key in completed_files:
                cached_file = Path(completed_files[cache_key])
                if cached_file.exists() and cached_file.stat().st_size > 0:
                    temp_files.append(cached_file)
                    completed_duration += dur
                    if progress_callback and total_duration > 0.0:
                        phase_pct = min(100.0, (completed_duration / total_duration) * 100.0)
                        progress_callback(1, phase_pct, 1, 1)
                    continue

            # Callback local pour cette vidéo qui met à jour la progression globale de la Phase 1
            def make_local_cb(offset, file_dur):
                def cb(pct: float):
                    if total_duration > 0.0:
                        done = (pct / 100.0) * file_dur
                        phase_pct = min(100.0, ((offset + done) / total_duration) * 100.0)
                        if progress_callback:
                            progress_callback(1, phase_pct, 1, 1)

                return cb

            is_seg_trimmed = (s_seg > 0.01) or (cache_key != str(p.resolve()))
            reencode_single_video(
                input_path=p,
                output_path=temp_file,
                width=width,
                height=height,
                fps=fps,
                target_bitrate=target_bitrate,
                progress_callback=make_local_cb(completed_duration, dur),
                underwater_filter=underwater_filter,
                warning_callback=warning_callback,
                eco_mode=eco_mode,
                set_process_callback=set_process_callback,
                target_color_props=target_color_props,
                force_reencode=force_reencode_all,
                trim_start=s_seg if is_seg_trimmed else 0.0,
                trim_duration=dur if is_seg_trimmed else None,
            )
            temp_files.append(temp_file)
            completed_duration += dur
            if force_reencode_all or underwater_filter or is_seg_trimmed:
                p1_encoded_dur += dur
                p1_encoded_bytes += p.stat().st_size if p.exists() else 0
            
            # Sauvegarder la progression
            completed_files[cache_key] = str(temp_file)
            try:
                with open(state_file, "w", encoding="utf-8") as f:
                    json.dump({
                        "width": width, "height": height, "fps": fps,
                        "target_bitrate": target_bitrate, 
                        "target_color_props": target_color_props,
                        "completed_files": completed_files
                    }, f, indent=2)
            except Exception:
                pass

        if progress_callback:
            progress_callback(1, 100.0, 1, 1)
        phase1_s = max(0.0, get_active_time() - t_p1_start)

        # 4. Concaténer les fichiers temporaires réencodés (copie de flux très rapide, Phase 2)
        output_dir = get_output_dir()
        output_path = build_output_path(folder_path, output_dir=output_dir)
        all_segments = ([cached_intro_path] if (generated_intro and cached_intro_path and cached_intro_path.exists()) else []) + temp_files
        concat_list_path = create_concat_file(all_segments)

        ffmpeg_cmd = [
            "ffmpeg",
            "-y" if overwrite else "-n",
            "-progress",
            "-",
            "-fflags", "+genpts",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list_path),
            "-i",
            str(mp4_files[0]),  # Pour copier les métadonnées globales
            "-map_metadata",
            "1",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            str(output_path),
        ]

        t_p2_start = get_active_time()
        if progress_callback:
            progress_callback(2, 0.0, 1, 1)

        try:
            process = subprocess.Popen(
                ffmpeg_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "ffmpeg est introuvable. Installe ffmpeg et vérifie qu'il est dans le PATH."
            ) from exc
            
        if set_process_callback:
            set_process_callback(process)

        concat_logs = []
        if process.stdout:
            for line in process.stdout:
                line = line.strip()
                if line.startswith("out_time_us="):
                    try:
                        us = int(line.split("=")[1])
                        current_secs = us / 1_000_000.0
                        if total_duration > 0.0:
                            pct = min(100.0, (current_secs / total_duration) * 100.0)
                            if progress_callback:
                                progress_callback(2, pct, 1, 1)
                    except (IndexError, ValueError):
                        pass
                elif not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time_ms=", "out_time=", "dup_frames=", "drop_frames=", "speed=", "progress=")):
                    concat_logs.append(line)
                    if len(concat_logs) > 30:
                        concat_logs.pop(0)

        process.wait()
        if process.returncode != 0:
            log_str = "\n".join(concat_logs[-15:])
            raise RuntimeError(
                f"La concaténation du dossier {Path(folder_path).name} a échoué.\n\nDétails de l'erreur FFmpeg :\n{log_str}"
            )

        if progress_callback:
            progress_callback(2, 100.0, 1, 1)
        phase2_s = max(0.0, get_active_time() - t_p2_start)

    finally:
        # Nettoyage minimal : on ne supprime que le fichier .txt de concaténation
        if "concat_list_path" in locals() and concat_list_path.exists():
            concat_list_path.unlink(missing_ok=True)

    # 5. Vérifier s'il y a des portions figées dans le fichier concaténé final (Phase 3)
    t_p3_start = get_active_time()
    if progress_callback:
        progress_callback(3, 0.0, 1, 1)

    def make_freeze_cb(pct: float):
        if progress_callback:
            progress_callback(3, pct, 1, 1)

    all_input_videos = ([cached_intro_path] if (generated_intro and cached_intro_path and cached_intro_path.exists()) else []) + temp_files
    all_input_durations = ([intro_clip_dur] if (generated_intro and intro_clip_dur > 0.0) else []) + file_durations
    frozen_intervals = check_video_for_freezes(
        output_path,
        all_input_videos,
        progress_callback=make_freeze_cb,
        known_durations=all_input_durations,
        known_total_duration=total_duration,
    )
    if progress_callback:
        progress_callback(3, 100.0, 1, 1)
    phase3_s = max(0.0, get_active_time() - t_p3_start)
    phase3_checks = len(_compute_freeze_timestamps(all_input_durations, total_duration))

    if stats_out is not None:
        stats_out["phase0_s"] = stats_out.get("phase0_s", 0.0) + phase0_s
        stats_out["intro_encoded_duration_s"] = stats_out.get("intro_encoded_duration_s", 0.0) + intro_encoded_dur
        stats_out["intro_encoded_size_bytes"] = stats_out.get("intro_encoded_size_bytes", 0) + intro_encoded_bytes
        stats_out["phase1_s"] = stats_out.get("phase1_s", 0.0) + phase1_s
        stats_out["phase1_encoded_duration_s"] = stats_out.get("phase1_encoded_duration_s", 0.0) + p1_encoded_dur
        stats_out["phase1_encoded_size_bytes"] = stats_out.get("phase1_encoded_size_bytes", 0) + p1_encoded_bytes
        stats_out["phase2_s"] = stats_out.get("phase2_s", 0.0) + phase2_s
        stats_out["phase3_s"] = stats_out.get("phase3_s", 0.0) + phase3_s
        stats_out["phase3_checks"] = stats_out.get("phase3_checks", 0) + phase3_checks
    
    # Succès total : on peut nettoyer le cache pour ce dossier et purger les anciens caches inutiles
    try:
        shutil.rmtree(temp_dir, ignore_errors=True)
        cleanup_unused_video_cache(CACHE_DIR, keep_temp_dir=None, max_intro_files=2, stale_hours=24.0)
    except Exception:
        pass

    return output_path, frozen_intervals, target_bitrate


def concatenate_subfolders(
    parent_folder_path: str | Path,
    get_output_dir: Callable[[], str | Path | None] = lambda: None,
    overwrite: bool = True,
    progress_callback: Callable[[int, float, int, int], None] | None = None,
    underwater_filter: bool = False,
    exclude_files: set[Path] | None = None,
    warning_callback: Callable[[str], None] | None = None,
    eco_mode: bool = False,
    get_intro_video: Callable[[], Path | None] = lambda: None,
    set_process_callback: Callable[[subprocess.Popen], None] | None = None,
    get_intro_bg: Callable[[], Path | None] = lambda: None,
    get_intro_font: Callable[[], Path | None] = lambda: None,
    get_intro_texts: Callable[[], tuple[str, str, str]] = lambda: ("", "", ""),
    stats_out: dict | None = None,
    get_active_time: Callable[[], float] = time.time,
    cut_intervals_by_file: dict[str, list[tuple[float, float]]] | None = None,
) -> tuple[list[Path], dict[Path, list[tuple[float, float]]], int]:
    """
    Concatène les vidéos pour chaque sous-dossier direct d'un dossier parent.
    Les sorties sont déposées dans le dossier parent (ou output_dir), avec le nom du sous-dossier.
    Retourne (liste_des_fichiers_crees, dict_dossier_vers_zones_figees, moyenne_bitrate_cible).
    """
    parent = Path(parent_folder_path).expanduser().resolve()
    if not parent.exists() or not parent.is_dir():
        raise FileNotFoundError(f"Dossier parent introuvable ou invalide: {parent}")

    subfolders = [p for p in parent.iterdir() if p.is_dir()]
    subfolders.sort(key=lambda p: p.name.lower())

    # Filtrer les sous-dossiers valides et calculer la durée totale de toutes les vidéos
    valid_subfolders: list[Path] = []
    global_total_duration = 0.0
    subfolder_durations: dict[Path, float] = {}

    for subfolder in subfolders:
        mp4_files = get_video_files_sorted(subfolder)
        if exclude_files:
            mp4_files = [p for p in mp4_files if p not in exclude_files]
        if not mp4_files:
            continue
        valid_subfolders.append(subfolder)
        subfolder_dur = 0.0
        for p in mp4_files:
            try:
                subfolder_dur += get_video_duration(p)
            except Exception:
                pass
        subfolder_durations[subfolder] = subfolder_dur
        global_total_duration += subfolder_dur

    created_outputs: list[Path] = []
    frozen_reports: dict[Path, list[tuple[float, float]]] = {}
    total_bitrate = 0
    completed_duration = 0.0
    
    total_folders = len(valid_subfolders)

    for i, subfolder in enumerate(valid_subfolders):
        subfolder_dur = subfolder_durations[subfolder]

        # Callback de progression globale par phase
        def make_cb(offset, s_dur, folder_idx, tot_folders):
            def cb(phase: int, pct: float, _, __):
                if phase == 0:
                    # Le générique est mis en cache centralisé et généré une seule fois
                    if progress_callback:
                        progress_callback(0, pct, folder_idx, tot_folders)
                elif global_total_duration > 0.0:
                    current_folder_done = (pct / 100.0) * s_dur
                    global_pct = min(
                        100.0,
                        ((offset + current_folder_done) / global_total_duration) * 100.0,
                    )
                    if progress_callback:
                        progress_callback(phase, global_pct, folder_idx, tot_folders)

            return cb

        output, frozen, bitrate = concatenate_videos(
            folder_path=subfolder,
            get_output_dir=lambda s=subfolder: get_output_dir() or s.parent,
            overwrite=overwrite,
            progress_callback=make_cb(completed_duration, subfolder_dur, i + 1, total_folders),
            underwater_filter=underwater_filter,
            exclude_files=exclude_files,
            warning_callback=warning_callback,
            eco_mode=eco_mode,
            get_intro_video=get_intro_video,
            set_process_callback=set_process_callback,
            get_intro_bg=get_intro_bg,
            get_intro_font=get_intro_font,
            get_intro_texts=lambda s=subfolder: (*get_intro_texts()[:3], s.name),
            stats_out=stats_out,
            get_active_time=get_active_time,
            cut_intervals_by_file=cut_intervals_by_file,
        )
        created_outputs.append(output)
        if frozen:
            frozen_reports[output] = frozen
        total_bitrate += bitrate

        completed_duration += subfolder_dur

    if not created_outputs:
        raise ValueError(
            "Aucun sous-dossier contenant des fichiers vidéo n'a été trouvé."
        )

    avg_bitrate = total_bitrate // total_folders if total_folders > 0 else 0
    return created_outputs, frozen_reports, avg_bitrate


def run_gui() -> None:
    root = tk.Tk()
    root.title("Concaténation Vidéos (HEVC)")
    root.resizable(True, True)

    settings = load_ui_settings()

    def _valid_path(key: str, must_be_dir: bool = False) -> str:
        """Retourne le chemin sauvegardé seulement s'il existe encore sur le disque."""
        p = settings.get(key, "")
        if not p:
            return ""
        path = Path(p)
        if must_be_dir:
            return p if path.is_dir() else ""
        return p if path.exists() else ""

    selected_folder = tk.StringVar(master=root, value=_valid_path("folder", must_be_dir=True))
    selected_output_folder = tk.StringVar(master=root, value=_valid_path("output_folder", must_be_dir=True))
    selected_intro_video = tk.StringVar(master=root, value=_valid_path("intro_video"))
    selected_intro_bg = tk.StringVar(master=root, value=_valid_path("intro_bg"))
    selected_intro_font = tk.StringVar(master=root, value=_valid_path("intro_font"))
    intro_text_saison = tk.StringVar(master=root, value=settings.get("intro_text_saison", "Saison 1"))
    intro_text_date = tk.StringVar(master=root, value=settings.get("intro_text_date", datetime.date.today().strftime("%d/%m/%Y")))
    intro_text_episode = tk.StringVar(master=root, value=settings.get("intro_text_episode", "Episode 1"))
    
    process_subfolders = tk.BooleanVar(master=root, value=settings.get("subfolders", False))
    process_underwater_filter = tk.BooleanVar(master=root, value=settings.get("underwater", True))
    process_eco_mode = tk.BooleanVar(master=root, value=settings.get("eco", False))
    status_text = tk.StringVar(master=root, value="Sélectionne un dossier puis lance.")
    folder_progress_text = tk.StringVar(master=root, value="")

    cut_intervals_by_file: dict[str, list[tuple[float, float]]] = {}
    raw_saved_cuts = settings.get("cut_intervals_by_file", {})
    if isinstance(raw_saved_cuts, dict):
        for k, pairs in raw_saved_cuts.items():
            if isinstance(pairs, list):
                norm = normalize_cut_intervals([
                    (float(pair[0]), float(pair[1]))
                    for pair in pairs
                    if isinstance(pair, (list, tuple)) and len(pair) == 2
                ])
                if norm:
                    cut_intervals_by_file[str(k)] = norm

    def save_current_ui_settings(
        folder_override: str | None = None,
        saison_override: str | None = None,
        date_override: str | None = None,
        episode_override: str | None = None,
    ) -> None:
        save_ui_settings({
            "folder": folder_override if folder_override is not None else selected_folder.get(),
            "output_folder": selected_output_folder.get(),
            "intro_video": selected_intro_video.get(),
            "intro_bg": selected_intro_bg.get(),
            "intro_font": selected_intro_font.get(),
            "intro_text_saison": saison_override if saison_override is not None else intro_text_saison.get(),
            "intro_text_date": date_override if date_override is not None else intro_text_date.get(),
            "intro_text_episode": episode_override if episode_override is not None else intro_text_episode.get(),
            "subfolders": process_subfolders.get(),
            "underwater": process_underwater_filter.get(),
            "eco": process_eco_mode.get(),
            "cut_intervals_by_file": {
                k: [[round(s, 3), round(e, 3)] for s, e in v]
                for k, v in cut_intervals_by_file.items()
                if v
            },
        })
    
    current_ffmpeg_process = None
    is_paused = False
    active_tracker: MontageProgressTracker | None = None
    is_job_running = False

    def set_current_process(proc: subprocess.Popen) -> None:
        nonlocal current_ffmpeg_process
        current_ffmpeg_process = proc

    def toggle_pause() -> None:
        nonlocal is_paused
        if not current_ffmpeg_process:
            return
            
        if is_paused:
            # Reprendre
            try:
                current_ffmpeg_process.send_signal(signal.SIGCONT)
                if active_tracker is not None:
                    active_tracker.resume()
                pause_btn.config(text="Mettre en pause")
                status_text.set("Traitement repris...")
                is_paused = False
            except Exception:
                pass
        else:
            # Mettre en pause
            try:
                current_ffmpeg_process.send_signal(signal.SIGSTOP)
                if active_tracker is not None:
                    active_tracker.pause()
                pause_btn.config(text="Reprendre")
                status_text.set("Traitement en pause (Processus gelé).")
                is_paused = True
            except Exception:
                pass

    def choose_folder() -> None:
        folder = filedialog.askdirectory(title="Choisir le dossier de vidéos")
        if folder:
            selected_folder.set(folder)
            if process_subfolders.get():
                status_text.set(
                    "Dossier parent prêt. Clique sur 'Lancer la concaténation'."
                )
            else:
                status_text.set("Dossier prêt. Clique sur 'Lancer la concaténation'.")

    def choose_output_folder() -> None:
        folder = filedialog.askdirectory(title="Choisir le dossier de destination (optionnel)")
        if folder:
            selected_output_folder.set(folder)
        else:
            selected_output_folder.set("")

    def reset_output_folder() -> None:
        selected_output_folder.set("")

    def choose_intro_video() -> None:
        video = filedialog.askopenfilename(
            title="Choisir une vidéo de générique (optionnel)",
            filetypes=[("Vidéos", "*.mp4 *.mts"), ("Tous les fichiers", "*.*")]
        )
        if video:
            selected_intro_video.set(video)
            choose_intro_btn.config(text=f"Générique : {Path(video).name}")
        else:
            selected_intro_video.set("")
            choose_intro_btn.config(text="Générique : Non sélectionné")

    def on_mode_change() -> None:
        if process_subfolders.get():
            status_text.set(
                "Mode sous-dossiers activé: 1 vidéo sera créée par sous-dossier."
            )
        else:
            status_text.set("Mode simple activé: 1 vidéo créée pour le dossier choisi.")

    def launch_intro_only() -> None:
        """Génère uniquement le générique sans dossier source."""
        intro_path_str = selected_intro_video.get().strip()
        if not intro_path_str:
            messagebox.showwarning("Générique manquant", "Sélectionne d'abord un fichier de générique.")
            return

        intro_video_path = Path(intro_path_str)
        if not intro_video_path.exists():
            messagebox.showwarning("Fichier introuvable", f"Le fichier générique est introuvable :\n{intro_video_path}")
            return

        output_dir_str = selected_output_folder.get().strip()
        if not output_dir_str:
            output_dir_path = intro_video_path.parent
        else:
            output_dir_path = Path(output_dir_str)
        output_dir_path.mkdir(parents=True, exist_ok=True)
        output_path = output_dir_path / "Generique.mp4"

        save_current_ui_settings()

        choose_btn.configure(state="disabled")
        launch_btn.configure(state="disabled")
        launch_intro_btn.configure(state="disabled")
        pause_btn.configure(state="normal")
        subfolders_check.configure(state="disabled")
        underwater_check.configure(state="disabled")
        eco_check.configure(state="disabled")

        progress0["value"] = 0
        progress0_label.config(text="[0/1] Générique (0.0%)")
        progress1["value"] = 0
        progress1_label.config(text="[1/3] Réencodage (0.0%)")
        progress2["value"] = 0
        progress2_label.config(text="[2/3] Concaténation (0.0%)")
        progress3["value"] = 0
        progress3_label.config(text="[3/3] Vérification (0.0%)")

        status_text.set("Génération du générique en cours...")

        def update_intro_progress(phase: int, pct: float, folder_idx: int, total_folders: int) -> None:
            progress0["value"] = pct
            progress0_label.config(text=f"[0/1] Générique ({pct:.1f}%)")

        def gui_intro_progress(phase: int, pct: float, folder_idx: int, total_folders: int) -> None:
            root.after(0, lambda: update_intro_progress(phase, pct, folder_idx, total_folders))

        intro_warnings: list[str] = []
        def gui_intro_warning(msg: str) -> None:
            intro_warnings.append(msg)
            root.after(0, lambda: status_text.set("⚠️ " + msg))

        def worker_intro() -> None:
            try:
                bg_str = selected_intro_bg.get().strip()
                font_str = selected_intro_font.get().strip()
                bg_path = Path(bg_str) if bg_str else None
                font_path = Path(font_str) if font_str else None
                texts = (intro_text_saison.get(), intro_text_date.get(), intro_text_episode.get())
                run_eco = process_eco_mode.get()

                result = generate_intro_only(
                    intro_video=intro_video_path,
                    output_path=output_path,
                    intro_bg=bg_path,
                    intro_font=font_path,
                    intro_texts=texts,
                    progress_callback=gui_intro_progress,
                    warning_callback=gui_intro_warning,
                    eco_mode=run_eco,
                    set_process_callback=set_current_process,
                )
                root.after(0, lambda r=result: on_intro_only_success(r, intro_warnings))
            except Exception as exc:
                root.after(0, lambda err=exc: on_concat_error(err))

        threading.Thread(target=worker_intro, daemon=True).start()

    def on_intro_only_success(output: Path, warnings: list[str]) -> None:
        progress0["value"] = 100
        progress0_label.config(text="[0/1] Générique (100.0%)")
        choose_btn.configure(state="normal")
        launch_btn.configure(state="normal")
        launch_intro_btn.configure(state="normal")
        pause_btn.configure(state="disabled")
        subfolders_check.configure(state="normal")
        underwater_check.configure(state="normal")
        eco_check.configure(state="normal")
        warnings_str = ""
        if warnings:
            warnings_str = "\n\n⚠️ AVERTISSEMENTS :\n" + "\n".join(f"- {w}" for w in set(warnings))
        status_text.set("Générique créé avec succès.")
        messagebox.showinfo(
            "Succès",
            f"Générique créé avec succès :\n{output}{warnings_str}"
        )

    def launch_concat() -> None:
        folder = selected_folder.get().strip()
        if not folder:
            messagebox.showwarning("Dossier manquant", "Sélectionne d'abord un dossier.")
            return
            
        save_current_ui_settings()
        cuts_snapshot = {k: list(v) for k, v in cut_intervals_by_file.items() if v}
        
        # On passe directement la lecture dynamique au sein de l'exécution
        def dynamic_get_output_dir() -> Path | None:
            folder = selected_output_folder.get().strip()
            return Path(folder) if folder else None

        def dynamic_get_intro_video() -> Path | None:
            path_str = selected_intro_video.get().strip()
            return Path(path_str) if path_str else None

        def dynamic_get_intro_bg() -> Path | None:
            path_str = selected_intro_bg.get().strip()
            return Path(path_str) if path_str else None

        def dynamic_get_intro_font() -> Path | None:
            path_str = selected_intro_font.get().strip()
            return Path(path_str) if path_str else None
            
        def dynamic_get_intro_texts() -> tuple[str, str, str]:
            return (intro_text_saison.get(), intro_text_date.get(), intro_text_episode.get())

        run_subfolders_mode = process_subfolders.get()
        run_underwater_filter = process_underwater_filter.get()
        run_eco_mode = process_eco_mode.get()

        # PRE-SCAN pour les vidéos courtes (< 10s)
        exclude_files = set()
        files_to_scan = []
        prescan_durations: dict[Path, float] = {}
        if run_subfolders_mode:
            parent = Path(folder).expanduser().resolve()
            if parent.exists() and parent.is_dir():
                for sub in parent.iterdir():
                    if sub.is_dir():
                        files_to_scan.extend(get_video_files_sorted(sub))
        else:
            files_to_scan.extend(get_video_files_sorted(folder))
            
        for p in files_to_scan:
            try:
                dur = get_video_duration(p)
                prescan_durations[p] = dur
                if dur > 0.0 and dur < 10.0:
                    keep = messagebox.askyesno(
                        "Vidéo très courte détectée", 
                        f"La vidéo '{p.name}' dure seulement {dur:.1f} secondes.\nIl s'agit souvent d'une fausse manipulation.\n\nSouhaitez-vous la CONSERVER dans le montage final ?"
                    )
                    if not keep:
                        exclude_files.add(p)
            except Exception:
                pass

        choose_btn.configure(state="disabled")
        launch_btn.configure(state="disabled")
        launch_intro_btn.configure(state="disabled")
        pause_btn.configure(state="normal")
        subfolders_check.configure(state="disabled")
        underwater_check.configure(state="disabled")
        eco_check.configure(state="disabled")
        
        progress0["value"] = 0
        progress0_label.config(text="[0/3] Générique (0.0%)")
        progress1["value"] = 0
        progress1_label.config(text="[1/3] Réencodage (0.0%)")
        progress2["value"] = 0
        progress2_label.config(text="[2/3] Concaténation (0.0%)")
        progress3["value"] = 0
        progress3_label.config(text="[3/3] Vérification (0.0%)")
        
        status_text.set("Traitement en cours... Calcul de l'estimation...")

        nonlocal active_tracker, is_job_running
        tracker = MontageProgressTracker()
        active_tracker = tracker
        is_job_running = True
        estimates_ready = [False]

        def refresh_status_bar() -> None:
            if not is_job_running or is_paused:
                return
            if not estimates_ready[0]:
                status_text.set("Traitement en cours... Calcul de l'estimation...")
                return
            elapsed, remaining = tracker.get_elapsed_and_remaining()
            if progress3["value"] >= 100.0:
                status_text.set(f"Écoulé : {format_time(elapsed)} | Finalisation...")
            else:
                status_text.set(
                    f"Écoulé : {format_time(elapsed)} | Reste : {format_time(remaining)} | "
                    f"Taille estimée : {tracker.est_size_bytes / (1024**3):.2f} Go"
                )

        def tick_progress_timer() -> None:
            if not is_job_running:
                return
            if not is_paused and estimates_ready[0]:
                refresh_status_bar()
            root.after(1000, tick_progress_timer)

        root.after(1000, tick_progress_timer)

        def update_progress(phase: int, pct: float, folder_idx: int, total_folders: int) -> None:
            if total_folders > 1:
                folder_progress_text.set(
                    f"avancement par rapport au nombre de dossier à traité :\n"
                    f"[{folder_idx} / {total_folders}]\n"
                )
            else:
                folder_progress_text.set("")

            if phase == 0:
                progress0["value"] = pct
                progress0_label.config(text=f"[0/3] Générique ({pct:.1f}%)")
            elif phase == 1:
                progress1["value"] = pct
                progress1_label.config(text=f"[1/3] Réencodage ({pct:.1f}%)")
            elif phase == 2:
                progress2["value"] = pct
                progress2_label.config(text=f"[2/3] Concaténation ({pct:.1f}%)")
            elif phase == 3:
                progress3["value"] = pct
                progress3_label.config(text=f"[3/3] Vérification ({pct:.1f}%)")

            tracker.update_phase(phase, pct)
            refresh_status_bar()

        def gui_progress_callback(phase: int, pct: float, folder_idx: int, total_folders: int) -> None:
            root.after(0, lambda: update_progress(phase, pct, folder_idx, total_folders))

        hw_warnings = []
        def gui_warning_callback(msg: str) -> None:
            hw_warnings.append(msg)
            root.after(0, lambda: status_text.set("⚠️ " + msg))

        def worker() -> None:
            workload = compute_workload_metrics(
                folder_path=folder,
                subfolders_mode=run_subfolders_mode,
                exclude_files=exclude_files,
                output_dir=dynamic_get_output_dir(),
                intro_video=dynamic_get_intro_video(),
                intro_font=dynamic_get_intro_font(),
                intro_texts=dynamic_get_intro_texts(),
                duration_cache=prescan_durations,
                cut_intervals_by_file=cuts_snapshot,
            )
            total_size_bytes = int(workload["total_size_bytes"])
            total_video_duration = float(workload["total_video_duration_s"])

            est_phases, est_size = estimate_phases_from_history(
                total_size_bytes=total_size_bytes,
                total_duration_s=total_video_duration,
                underwater_filter=run_underwater_filter,
                eco_mode=run_eco_mode,
                subfolders_mode=run_subfolders_mode,
                intro_encode_duration_s=float(workload["intro_encode_duration_s"]),
                intro_encode_size_bytes=int(workload["intro_encode_size_bytes"]),
                p1_encode_duration_s=float(workload["p1_encode_duration_s"]),
                p1_encode_size_bytes=int(workload["p1_encode_size_bytes"]),
                p3_total_checks=int(workload["p3_total_checks"]),
            )
            tracker.set_initial_estimates(est_phases, est_size)
            tracker.start()
            estimates_ready[0] = True
            root.after(0, refresh_status_bar)

            phase_stats: dict = {}

            try:
                if run_subfolders_mode:
                    outputs, frozen_reports, bitrate = concatenate_subfolders(
                        parent_folder_path=folder,
                        get_output_dir=dynamic_get_output_dir,
                        overwrite=True,
                        progress_callback=gui_progress_callback,
                        underwater_filter=run_underwater_filter,
                        exclude_files=exclude_files,
                        warning_callback=gui_warning_callback,
                        eco_mode=run_eco_mode,
                        get_intro_video=dynamic_get_intro_video,
                        set_process_callback=set_current_process,
                        get_intro_bg=dynamic_get_intro_bg,
                        get_intro_font=dynamic_get_intro_font,
                        get_intro_texts=dynamic_get_intro_texts,
                        stats_out=phase_stats,
                        get_active_time=tracker.get_active_time,
                        cut_intervals_by_file=cuts_snapshot,
                    )
                    
                    processing_time, _ = tracker.get_elapsed_and_remaining()
                    output_size_bytes = sum(p.stat().st_size for p in outputs if p.exists())
                    save_processing_history(
                        duration_s=processing_time,
                        total_size_bytes=total_size_bytes,
                        total_video_duration_s=total_video_duration,
                        output_size_bytes=output_size_bytes,
                        target_bitrate_bps=bitrate,
                        underwater_filter=run_underwater_filter,
                        eco_mode=run_eco_mode,
                        subfolders_mode=run_subfolders_mode,
                        phase_stats=phase_stats,
                    )
                    
                    root.after(0, lambda: on_concat_success_multi((outputs, frozen_reports, hw_warnings)))
                else:
                    output, frozen, bitrate = concatenate_videos(
                        folder_path=folder,
                        get_output_dir=dynamic_get_output_dir,
                        overwrite=True,
                        progress_callback=gui_progress_callback,
                        underwater_filter=run_underwater_filter,
                        exclude_files=exclude_files,
                        warning_callback=gui_warning_callback,
                        eco_mode=run_eco_mode,
                        get_intro_video=dynamic_get_intro_video,
                        set_process_callback=set_current_process,
                        get_intro_bg=dynamic_get_intro_bg,
                        get_intro_font=dynamic_get_intro_font,
                        get_intro_texts=dynamic_get_intro_texts,
                        stats_out=phase_stats,
                        get_active_time=tracker.get_active_time,
                        cut_intervals_by_file=cuts_snapshot,
                    )
                    
                    processing_time, _ = tracker.get_elapsed_and_remaining()
                    output_size_bytes = output.stat().st_size if output.exists() else 0
                    save_processing_history(
                        duration_s=processing_time,
                        total_size_bytes=total_size_bytes,
                        total_video_duration_s=total_video_duration,
                        output_size_bytes=output_size_bytes,
                        target_bitrate_bps=bitrate,
                        underwater_filter=run_underwater_filter,
                        eco_mode=run_eco_mode,
                        subfolders_mode=run_subfolders_mode,
                        phase_stats=phase_stats,
                    )
                    
                    root.after(0, lambda: on_concat_success_single((output, frozen, hw_warnings)))
            except Exception as exc:
                root.after(0, lambda err=exc: on_concat_error(err))

        threading.Thread(target=worker, daemon=True).start()

    def on_concat_success_single(result: tuple[Path, list[tuple[float, float]], list[str]]) -> None:
        nonlocal is_job_running
        is_job_running = False
        output, frozen, hw_warnings = result
        progress1["value"] = 100
        progress1_label.config(text="[1/3] Réencodage (100.0%)")
        progress2["value"] = 100
        progress2_label.config(text="[2/3] Concaténation (100.0%)")
        progress3["value"] = 100
        progress3_label.config(text="[3/3] Vérification (100.0%)")
        choose_btn.configure(state="normal")
        launch_btn.configure(state="normal")
        launch_intro_btn.configure(state="normal")
        pause_btn.configure(state="disabled")
        subfolders_check.configure(state="normal")
        underwater_check.configure(state="normal")
        eco_check.configure(state="normal")

        elapsed_str = ""
        if active_tracker is not None:
            el, _ = active_tracker.get_elapsed_and_remaining()
            elapsed_str = f" (Écoulé : {format_time(el)})"

        warnings_str = ""
        if hw_warnings:
            warnings_str = "\n\n⚠️ AVERTISSEMENTS MATÉRIELS :\n" + "\n".join(f"- {w}" for w in set(hw_warnings))

        if frozen:
            status_text.set(f"Terminé avec avertissements.{elapsed_str}")
            intervals_str = "\n".join(f"  - De {t_start:.1f}s à {t_end:.1f}s" for t_start, t_end in frozen)
            messagebox.showwarning(
                "Attention",
                f"Vidéo concaténée créée avec succès :\n{output}\n\n"
                f"⚠️ Gels d'images détectés aux intervalles suivants :\n"
                f"{intervals_str}{warnings_str}\n\n"
                f"Veuillez vérifier le fichier."
            )
        else:
            status_text.set(f"Terminé avec succès.{elapsed_str}")
            if hw_warnings:
                messagebox.showwarning(
                    "Terminé avec avertissement",
                    f"Vidéo créée avec succès (aucune portion figée) :\n{output}{warnings_str}"
                )
            else:
                messagebox.showinfo(
                    "Succès",
                    f"Vidéo créée avec succès (aucune portion figée détectée) :\n{output}\n\nTout s'est bien passé."
                )

    def on_concat_success_multi(result: tuple[list[Path], dict[Path, list[tuple[float, float]]], list[str]]) -> None:
        nonlocal is_job_running
        is_job_running = False
        outputs, frozen_reports, hw_warnings = result
        progress1["value"] = 100
        progress1_label.config(text="[1/3] Réencodage (100.0%)")
        progress2["value"] = 100
        progress2_label.config(text="[2/3] Concaténation (100.0%)")
        progress3["value"] = 100
        progress3_label.config(text="[3/3] Vérification (100.0%)")
        choose_btn.configure(state="normal")
        launch_btn.configure(state="normal")
        launch_intro_btn.configure(state="normal")
        pause_btn.configure(state="disabled")
        subfolders_check.configure(state="normal")
        underwater_check.configure(state="normal")
        eco_check.configure(state="normal")

        elapsed_str = ""
        if active_tracker is not None:
            el, _ = active_tracker.get_elapsed_and_remaining()
            elapsed_str = f" (Écoulé : {format_time(el)})"

        preview = "\n".join(str(p) for p in outputs[:6])
        extra = f"\n... et {len(outputs) - 6} autres" if len(outputs) > 6 else ""
        
        warnings_str = ""
        if hw_warnings:
            warnings_str = "\n\n⚠️ AVERTISSEMENTS MATÉRIELS :\n" + "\n".join(f"- {w}" for w in set(hw_warnings))

        if frozen_reports:
            status_text.set(f"Terminé avec avertissements ({len(outputs)} vidéos créées).{elapsed_str}")
            warn_details = []
            for path, intervals in list(frozen_reports.items())[:3]:
                intervals_str = ", ".join(f"{t_start:.1f}s-{t_end:.1f}s" for t_start, t_end in intervals[:3])
                warn_details.append(f"- {path.name} : figé à {intervals_str}")
            warn_msg = "\n".join(warn_details)
            if len(frozen_reports) > 3:
                warn_msg += f"\n... et {len(frozen_reports) - 3} autres vidéos avec gels."

            messagebox.showwarning(
                "Attention",
                f"{len(outputs)} vidéos créées dans le dossier parent :\n\n{preview}{extra}\n\n"
                f"⚠️ AVERTISSEMENT : Des portions figées ont été détectées dans certaines vidéos :\n"
                f"{warn_msg}{warnings_str}"
            )
        else:
            status_text.set(f"Terminé avec succès ({len(outputs)} vidéos créées).{elapsed_str}")
            if hw_warnings:
                messagebox.showwarning(
                    "Terminé avec avertissement",
                    f"{len(outputs)} vidéos créées avec succès :\n{preview}{extra}{warnings_str}"
                )
            else:
                messagebox.showinfo(
                    "Succès",
                    f"{len(outputs)} vidéos créées avec succès :\n{preview}{extra}\n\nTout s'est bien passé."
                )

    def on_concat_error(exc: Exception) -> None:
        nonlocal is_job_running
        is_job_running = False
        choose_btn.configure(state="normal")
        launch_btn.configure(state="normal")
        launch_intro_btn.configure(state="normal")
        pause_btn.configure(state="disabled")
        subfolders_check.configure(state="normal")
        underwater_check.configure(state="normal")
        eco_check.configure(state="normal")
        status_text.set("Erreur pendant la concaténation.")
        messagebox.showerror("Erreur", str(exc))

    main_canvas = tk.Canvas(root, highlightthickness=0)
    main_scrollbar = ttk.Scrollbar(root, orient="vertical", command=main_canvas.yview)
    main_canvas.configure(yscrollcommand=main_scrollbar.set)
    main_scrollbar.pack(side="right", fill="y")
    main_canvas.pack(side="left", fill="both", expand=True)

    frame = tk.Frame(main_canvas, padx=14, pady=14)
    canvas_window_id = main_canvas.create_window((0, 0), window=frame, anchor="nw")

    def _on_frame_configure(_event=None) -> None:
        main_canvas.configure(scrollregion=main_canvas.bbox("all"))

    def _on_canvas_configure(event) -> None:
        main_canvas.itemconfigure(canvas_window_id, width=event.width)

    def _on_mousewheel(event) -> None:
        if getattr(event, "num", None) == 4:
            main_canvas.yview_scroll(-1, "units")
        elif getattr(event, "num", None) == 5:
            main_canvas.yview_scroll(1, "units")
        elif getattr(event, "delta", 0):
            step = -1 if event.delta > 0 else 1
            if abs(event.delta) >= 120:
                step = int(-event.delta / 120)
            main_canvas.yview_scroll(step, "units")

    frame.bind("<Configure>", _on_frame_configure)
    main_canvas.bind("<Configure>", _on_canvas_configure)
    root.bind_all("<MouseWheel>", _on_mousewheel)
    root.bind_all("<Button-4>", _on_mousewheel)
    root.bind_all("<Button-5>", _on_mousewheel)

    title = tk.Label(
        frame,
        text="Assembler toutes les vidéos d'un dossier en HEVC",
        font=("Arial", 12, "bold"),
    )
    title.pack(anchor="w", pady=(0, 10))

    choose_btn = tk.Button(
        frame,
        text="Charger un dossier",
        command=choose_folder,
        width=22,
        height=1,
        relief="raised",
        bd=1,
    )
    choose_btn.pack(anchor="w", pady=(0, 10))

    selected_path_label = tk.Label(
        frame,
        textvariable=selected_folder,
        anchor="w",
        justify="left",
        wraplength=780,
        fg="#666666",
    )
    selected_path_label.pack(fill="x", pady=(0, 12))

    out_btn_frame = tk.Frame(frame)
    out_btn_frame.pack(anchor="w", pady=(0, 6))

    choose_out_btn = tk.Button(
        out_btn_frame,
        text="Dossier de destination (Optionnel)",
        command=choose_output_folder,
        width=30,
        height=1,
        relief="raised",
        bd=1,
    )
    choose_out_btn.pack(side="left")

    reset_out_btn = tk.Button(
        out_btn_frame,
        text="✕ Par défaut (dossier source)",
        command=reset_output_folder,
        height=1,
        relief="raised",
        bd=1,
    )
    reset_out_btn.pack(side="left", padx=(8, 0))

    selected_output_display = tk.StringVar(master=root, value="")
    selected_output_path_label = tk.Label(
        frame,
        textvariable=selected_output_display,
        anchor="w",
        justify="left",
        wraplength=780,
        fg="#666666",
    )
    selected_output_path_label.pack(fill="x", pady=(0, 12))

    def update_output_folder_display(*_args: object) -> None:
        out_val = selected_output_folder.get().strip()
        src_val = selected_folder.get().strip()
        if out_val:
            selected_output_display.set(f"Destination personnalisée : {out_val}")
            selected_output_path_label.config(fg="#D32F2F")
            choose_out_btn.config(text=f"Destination : {Path(out_val).name}")
            reset_out_btn.configure(state="normal")
        else:
            if src_val:
                selected_output_display.set(f"Par défaut (dans le dossier source) : {src_val}")
            else:
                selected_output_display.set("Par défaut : dans le dossier source")
            selected_output_path_label.config(fg="#666666")
            choose_out_btn.config(text="Dossier de destination (Optionnel)")
            reset_out_btn.configure(state="disabled")

    selected_output_folder.trace_add("write", update_output_folder_display)
    selected_folder.trace_add("write", update_output_folder_display)
    update_output_folder_display()

    choose_intro_btn_text = f"Générique : {Path(selected_intro_video.get()).name}" if selected_intro_video.get() else "Générique de début (Optionnel)"
    choose_intro_btn = tk.Button(
        frame,
        text=choose_intro_btn_text,
        command=choose_intro_video,
        width=30,
        height=1,
        relief="raised",
        bd=1,
    )
    choose_intro_btn.pack(anchor="w", pady=(0, 10))

    selected_intro_path_label = tk.Label(
        frame,
        textvariable=selected_intro_video,
        anchor="w",
        justify="left",
        wraplength=780,
        fg="#666666",
    )
    selected_intro_path_label.pack(fill="x", pady=(0, 12))

    # -- Cadre Texte sur les 5 dernières secondes du générique --
    intro_frame = tk.LabelFrame(
        frame,
        text="Texte affiché sur les 5 dernières secondes du générique (Optionnel)",
        padx=10,
        pady=10,
    )
    intro_frame.pack(fill="x", pady=(0, 10))

    def choose_intro_font() -> None:
        file = filedialog.askopenfilename(
            title="Choisir la Police",
            filetypes=[("Polices", "*.ttf *.TTF *.otf *.OTF"), ("Tous les fichiers", "*.*")],
        )
        if file:
            selected_intro_font.set(file)
            choose_intro_font_btn.config(text=f"Police : {Path(file).name}")

    choose_intro_font_btn_text = f"Police : {Path(selected_intro_font.get()).name}" if selected_intro_font.get() else "Police de Texte (.ttf) : Non sélectionné"
    choose_intro_font_btn = tk.Button(
        intro_frame,
        text=choose_intro_font_btn_text,
        command=choose_intro_font,
        width=30,
    )
    choose_intro_font_btn.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

    tk.Label(intro_frame, text="Saison :").grid(row=1, column=0, sticky="e")
    tk.Entry(intro_frame, textvariable=intro_text_saison, width=20).grid(row=1, column=1, sticky="w")

    tk.Label(intro_frame, text="Date :").grid(row=2, column=0, sticky="e")
    tk.Entry(intro_frame, textvariable=intro_text_date, width=20).grid(row=2, column=1, sticky="w")

    tk.Label(intro_frame, text="Épisode :").grid(row=3, column=0, sticky="e")
    tk.Entry(intro_frame, textvariable=intro_text_episode, width=20).grid(row=3, column=1, sticky="w")

    def preview_text() -> None:
        """Génère et ouvre l'aperçu PNG du texte sur fond transparent."""
        font_str = selected_intro_font.get().strip()
        if not font_str:
            messagebox.showwarning(
                "Police manquante",
                "Sélectionne d'abord une police (.ttf / .otf) pour prévisualiser le texte.",
            )
            return
        font_path = Path(font_str)
        if not font_path.exists():
            messagebox.showwarning("Police introuvable", f"Le fichier police est introuvable :\n{font_path}")
            return

        saison = intro_text_saison.get()
        date = intro_text_date.get()
        episode = intro_text_episode.get()
        subtitle = ""
        if process_subfolders.get():
            folder_str = selected_folder.get().strip()
            if folder_str and Path(folder_str).is_dir():
                subs = sorted([d for d in Path(folder_str).iterdir() if d.is_dir()], key=lambda d: d.name.lower())
                if subs:
                    subtitle = subs[0].name
            if not subtitle:
                subtitle = "Nom du sous-dossier"

        if not (saison or date or episode or subtitle):
            messagebox.showwarning(
                "Texte vide",
                "Remplis au moins un champ (Saison, Date ou Épisode) pour générer l'aperçu.",
            )
            return

        preview_path = font_path.parent / "apercu_texte.png"
        try:
            ok = generate_text_overlay(saison, date, episode, str(font_path), str(preview_path), subtitle=subtitle)
        except Exception as exc:
            messagebox.showerror("Erreur", f"Impossible de générer l'aperçu :\n{exc}")
            return

        if not ok:
            messagebox.showerror(
                "Erreur",
                "Impossible de générer l'aperçu.\n"
                "Vérifie que Pillow est installé (pip install pillow).",
            )
            return

        status_text.set(f"Aperçu créé : {preview_path}")

        # Ouvrir automatiquement l'image avec le visualiseur du système
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(preview_path)])
            elif sys.platform == "win32":
                os.startfile(str(preview_path))
            else:
                subprocess.Popen(["xdg-open", str(preview_path)])
        except Exception:
            pass

        messagebox.showinfo(
            "Aperçu généré",
            f"L'aperçu du texte a été enregistré dans le dossier de la police :\n{preview_path}\n\nL'image a été ouverte automatiquement.",
        )

    preview_text_btn = tk.Button(
        intro_frame,
        text="🔍 Aperçu du texte (PNG)",
        command=preview_text,
        width=30,
    )
    preview_text_btn.grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))
    
    # --- Section Découpage (optionnel) ---
    cuts_frame = tk.LabelFrame(
        frame,
        text=" ✂️ Découpage : Intervalles à tronquer avant montage (optionnel) ",
        padx=8,
        pady=8,
    )
    cuts_frame.pack(fill="x", pady=(0, 10))

    cuts_entry_start = tk.StringVar(master=root, value="00:00.00")
    cuts_entry_end = tk.StringVar(master=root, value="00:10.00")
    cuts_summary_var = tk.StringVar(master=root, value="Aucune coupe configurée (100% conservé)")
    cuts_listbox_index_map: list[tuple[str, int]] = []

    def _refresh_cuts_ui() -> None:
        cuts_listbox.delete(0, tk.END)
        cuts_listbox_index_map.clear()
        total_cuts = 0
        total_removed = 0.0
        for file_key, intervals in cut_intervals_by_file.items():
            label_prefix = "Toutes vidéos" if file_key == "__default__" else file_key
            for idx, (s_val, e_val) in enumerate(intervals):
                dur = max(0.0, e_val - s_val)
                total_cuts += 1
                total_removed += dur
                cuts_listbox.insert(
                    tk.END,
                    f"[{label_prefix}]  {format_timecode_mmss(s_val)}  →  {format_timecode_mmss(e_val)}  (-{dur:.1f}s)",
                )
                cuts_listbox_index_map.append((file_key, idx))
        if total_cuts == 0:
            cuts_summary_var.set("Aucune coupe configurée (100% conservé)")
        else:
            cuts_summary_var.set(f"{total_cuts} intervalle(s) à tronquer — {format_time(total_removed)} retirée(s) avant encodage")

    def _import_cuts_from_sbs() -> None:
        initial_dir = str(UI_SETTINGS_FILE.parent)
        json_path_str = filedialog.askopenfilename(
            title="Importer les découpes depuis Monteur 3D SbS (.json)",
            initialdir=initial_dir,
            filetypes=[("Fichiers JSON", "*.json"), ("Tous les fichiers", "*.*")],
        )
        if not json_path_str:
            return

        target_names: list[str] = []
        folder_str = selected_folder.get().strip()
        if folder_str and Path(folder_str).is_dir():
            folder_p = Path(folder_str)
            if process_subfolders.get():
                for sub in sorted([d for d in folder_p.iterdir() if d.is_dir()], key=lambda x: x.name.lower()):
                    target_names.extend([v.name for v in get_video_files_sorted(sub)])
            else:
                target_names = [v.name for v in get_video_files_sorted(folder_p)]

        try:
            imported, notes = load_cuts_from_sbs_json(
                Path(json_path_str),
                target_video_names=target_names or None,
            )
        except Exception as exc:
            messagebox.showerror("Erreur d'import", f"Impossible de lire le fichier JSON :\n{exc}")
            return

        if not imported:
            messagebox.showinfo(
                "Aucune coupe importée",
                "Aucun intervalle compatible n'a été trouvé dans ce fichier JSON pour les vidéos du dossier sélectionné.",
            )
            return

        cut_intervals_by_file.update(imported)
        _refresh_cuts_ui()
        save_current_ui_settings()
        messagebox.showinfo("Import réussi", "Découpes importées :\n\n" + "\n".join(notes))

    def _add_manual_cut() -> None:
        s_val = parse_timecode_str(cuts_entry_start.get())
        e_val = parse_timecode_str(cuts_entry_end.get())
        if s_val is None or e_val is None or e_val <= s_val:
            messagebox.showwarning(
                "Intervalle invalide",
                "Saisis un début et une fin valides (ex: 01:20.42 et 01:49.71) avec Fin > Début.",
            )
            return
        target_key = "__default__"
        sel = cuts_listbox.curselection()
        if sel and 0 <= sel[0] < len(cuts_listbox_index_map):
            target_key = cuts_listbox_index_map[sel[0]][0]
        elif len(cut_intervals_by_file) == 1:
            target_key = next(iter(cut_intervals_by_file.keys()))
        merged = normalize_cut_intervals(cut_intervals_by_file.get(target_key, []) + [(s_val, e_val)])
        cut_intervals_by_file[target_key] = merged
        _refresh_cuts_ui()
        save_current_ui_settings()

    def _delete_selected_cut() -> None:
        sel = cuts_listbox.curselection()
        if not sel:
            return
        idx_sel = sel[0]
        if idx_sel < 0 or idx_sel >= len(cuts_listbox_index_map):
            return
        file_key, item_idx = cuts_listbox_index_map[idx_sel]
        lst = cut_intervals_by_file.get(file_key, [])
        if 0 <= item_idx < len(lst):
            lst.pop(item_idx)
        if not lst and file_key in cut_intervals_by_file:
            del cut_intervals_by_file[file_key]
        _refresh_cuts_ui()
        save_current_ui_settings()

    def _clear_all_cuts() -> None:
        if not cut_intervals_by_file:
            return
        cut_intervals_by_file.clear()
        _refresh_cuts_ui()
        save_current_ui_settings()

    cuts_top_row = tk.Frame(cuts_frame)
    cuts_top_row.pack(fill="x", pady=(0, 6))
    tk.Button(
        cuts_top_row,
        text="📥 Importer depuis Monteur 3D SbS (.json)...",
        command=_import_cuts_from_sbs,
    ).pack(side="left")

    cuts_manual_row = tk.Frame(cuts_frame)
    cuts_manual_row.pack(fill="x", pady=(0, 6))
    tk.Label(cuts_manual_row, text="De :").pack(side="left")
    tk.Entry(cuts_manual_row, textvariable=cuts_entry_start, width=8).pack(side="left", padx=(2, 6))
    tk.Label(cuts_manual_row, text="À :").pack(side="left")
    tk.Entry(cuts_manual_row, textvariable=cuts_entry_end, width=8).pack(side="left", padx=(2, 6))
    tk.Button(cuts_manual_row, text="➕ Ajouter", command=_add_manual_cut).pack(side="left", padx=(0, 4))
    tk.Button(cuts_manual_row, text="🗑️ Supprimer", command=_delete_selected_cut).pack(side="left", padx=(0, 4))
    tk.Button(cuts_manual_row, text="🧹 Effacer", command=_clear_all_cuts).pack(side="left")

    cuts_listbox = tk.Listbox(cuts_frame, height=3, exportselection=False)
    cuts_listbox.pack(fill="x", pady=(0, 4))
    tk.Label(cuts_frame, textvariable=cuts_summary_var, anchor="w", fg="#2e7d32").pack(fill="x")
    _refresh_cuts_ui()

    # ------------------------------------

    subfolders_check = tk.Checkbutton(
        frame,
        text="Traiter chaque sous-dossier (1 vidéo par sous-dossier)",
        variable=process_subfolders,
        command=on_mode_change,
        anchor="w",
    )
    subfolders_check.pack(anchor="w", pady=(0, 12))

    underwater_check = tk.Checkbutton(
        frame,
        text="Appliquer la correction des couleurs de plongée",
        variable=process_underwater_filter,
        anchor="w",
    )
    underwater_check.pack(anchor="w", pady=(0, 12))

    eco_check = tk.Checkbutton(
        frame,
        text="Mode Éco (Évite la surchauffe du Mac, limite à 4 cœurs max)",
        variable=process_eco_mode,
        anchor="w",
    )
    eco_check.pack(anchor="w", pady=(0, 12))

    launch_btn = tk.Button(
        frame,
        text="Lancer la concaténation",
        command=launch_concat,
        width=30,
        height=1,
        relief="raised",
        bd=1,
    )
    launch_btn.pack(anchor="w", pady=(0, 6))

    launch_intro_btn = tk.Button(
        frame,
        text="⬜ Exporter le générique seul",
        command=launch_intro_only,
        width=30,
        height=1,
        relief="raised",
        bd=1,
    )
    launch_intro_btn.pack(anchor="w", pady=(0, 10))

    pause_btn = tk.Button(
        frame,
        text="Mettre en pause",
        command=toggle_pause,
        width=30,
        height=1,
        relief="raised",
        bd=1,
        state="disabled"
    )
    pause_btn.pack(anchor="w", pady=(0, 10))

    folder_progress_label = tk.Label(frame, textvariable=folder_progress_text, fg="#444444", justify="left")
    folder_progress_label.pack(anchor="w")

    progress0_label = tk.Label(frame, text="[0/3] Générique (0.0%)", fg="#444444")
    progress0_label.pack(anchor="w")
    progress0 = ttk.Progressbar(frame, mode="determinate", length=500, maximum=100)
    progress0.pack(anchor="w", fill="x", pady=(0, 4))

    progress1_label = tk.Label(frame, text="[1/3] Réencodage (0.0%)", fg="#444444")
    progress1_label.pack(anchor="w")
    progress1 = ttk.Progressbar(frame, mode="determinate", length=500, maximum=100)
    progress1.pack(anchor="w", fill="x", pady=(0, 4))

    progress2_label = tk.Label(frame, text="[2/3] Concaténation (0.0%)", fg="#444444")
    progress2_label.pack(anchor="w")
    progress2 = ttk.Progressbar(frame, mode="determinate", length=500, maximum=100)
    progress2.pack(anchor="w", fill="x", pady=(0, 4))

    progress3_label = tk.Label(frame, text="[3/3] Vérification (0.0%)", fg="#444444")
    progress3_label.pack(anchor="w")
    progress3 = ttk.Progressbar(frame, mode="determinate", length=500, maximum=100)
    progress3.pack(anchor="w", fill="x", pady=(0, 8))

    status_label = tk.Label(frame, textvariable=status_text, fg="#444444")
    status_label.pack(anchor="w")

    def check_sd_card_on_startup() -> None:
        if not SD_CARD_DIR.exists() or not SD_CARD_DIR.is_dir():
            return

        session_label, ref_date = get_training_session_info()
        if not session_label or not ref_date:
            return

        use_sd = messagebox.askyesno(
            "Carte SD DJI détectée",
            f"Une carte SD DJI a été détectée pour la séance :\n\n"
            f"👉 {session_label} ({ref_date.strftime('%d/%m/%Y')})\n\n"
            f"Voulez-vous ranger les nouvelles vidéos dans un dossier dédié\n"
            f"et lancer automatiquement le montage ?",
            parent=root,
        )
        if not use_sd:
            return

        # 1. Supprimer les fichiers .lrf à la racine de DJI_001
        lrf_count = 0
        try:
            for item in SD_CARD_DIR.iterdir():
                if item.is_file() and item.suffix.lower() == ".lrf":
                    try:
                        item.unlink()
                        lrf_count += 1
                    except Exception as e:
                        logging.warning(f"Impossible de supprimer {item.name}: {e}")
        except Exception as e:
            logging.warning(f"Erreur lors du nettoyage .lrf : {e}")

        # 2. Chercher les fichiers .mp4 non classés à la racine de DJI_001
        mp4_files = []
        try:
            mp4_files = sorted([f for f in SD_CARD_DIR.iterdir() if f.is_file() and f.suffix.lower() == ".mp4"])
        except Exception as e:
            logging.warning(f"Erreur lors du scan .mp4 : {e}")

        if not mp4_files:
            msg = "Aucun nouveau fichier vidéo .mp4 n'est présent à la racine de la carte SD."
            if lrf_count > 0:
                msg += f"\n({lrf_count} fichier(s) .lrf nettoyé(s))."
            messagebox.showinfo("Aucune vidéo à traiter", msg, parent=root)
            return

        # 3. Créer le sous-dossier de la séance
        folder_name = f"{ref_date.strftime('%Y %m %d')} {session_label} {ref_date.day} {MOIS_FR[ref_date.month]} {ref_date.year}"
        target_folder = SD_CARD_DIR / folder_name
        try:
            target_folder.mkdir(exist_ok=True)
        except Exception as exc:
            messagebox.showerror("Erreur de création", f"Impossible de créer le dossier :\n{exc}", parent=root)
            return

        # 4. Déplacer les fichiers .mp4 dans le nouveau dossier
        status_text.set("Déplacement des vidéos vers le dossier de la séance...")
        root.update_idletasks()
        for f in mp4_files:
            try:
                shutil.move(str(f), str(target_folder / f.name))
            except Exception as exc:
                messagebox.showerror("Erreur de déplacement", f"Impossible de déplacer {f.name} :\n{exc}", parent=root)
                return

        # 5. Calculer Saison, Épisode et Date
        new_season, new_episode = compute_season_and_episode(ref_date, settings)
        new_date_str = ref_date.strftime("%d/%m/%Y")

        # 6. Mettre à jour l'interface (et remettre le dossier de destination par défaut = dossier de la séance)
        selected_folder.set(str(target_folder))
        selected_output_folder.set("")
        intro_text_saison.set(new_season)
        intro_text_date.set(new_date_str)
        intro_text_episode.set(new_episode)

        save_current_ui_settings(
            folder_override=str(target_folder),
            saison_override=new_season,
            date_override=new_date_str,
            episode_override=new_episode,
        )

        # 7. Lancer la concaténation
        root.after(300, launch_concat)

    root.update_idletasks()
    req_w = max(frame.winfo_reqwidth() + 24, 640)
    req_h = frame.winfo_reqheight() + 12
    screen_w = root.winfo_screenwidth()
    screen_h = root.winfo_screenheight()
    init_w = min(req_w, max(640, screen_w - 80))
    init_h = min(req_h, max(520, screen_h - 110))
    root.geometry(f"{init_w}x{init_h}")
    root.minsize(560, 420)

    root.after(200, check_sd_card_on_startup)
    root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Concatène les vidéos d'un dossier par ordre alphabétique "
            "et produit un fichier HEVC (H.265) nommé comme le dossier."
        )
    )
    parser.add_argument(
        "folder",
        nargs="?",
        help="Dossier contenant les vidéos (si absent: interface graphique)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Dossier de sortie (par défaut: dossier source)",
    )
    parser.add_argument(
        "--no-overwrite",
        action="store_true",
        help="N'écrase pas un fichier de sortie existant",
    )
    parser.add_argument(
        "--subfolders",
        action="store_true",
        help=(
            "Traite chaque sous-dossier direct: crée une vidéo par sous-dossier "
            "dans le dossier parent"
        ),
    )
    parser.add_argument(
        "--simplify",
        action="store_true",
        help="Ignoré (toujours activé)",
    )
    parser.add_argument(
        "--reencode",
        action="store_true",
        help="Ignoré (toujours activé)",
    )
    parser.add_argument(
        "--underwater-filter",
        action="store_true",
        help="Applique un filtre de correction des couleurs sous-marines",
    )
    parser.add_argument(
        "--intro",
        default=None,
        help="Chemin vers une vidéo de générique de début (concaténée en premier)",
    )
    parser.add_argument(
        "--intro-only",
        action="store_true",
        help="Génère uniquement le générique (--intro requis). Aucun dossier source nécessaire.",
    )
    parser.add_argument(
        "--intro-bg",
        default=None,
        help="Fond animé pour le générique dynamique (vidéo .mp4/.mov)",
    )
    parser.add_argument(
        "--intro-font",
        default=None,
        help="Police (.ttf/.otf) pour le générique dynamique",
    )
    parser.add_argument(
        "--intro-saison",
        default="",
        help="Texte Saison pour le générique dynamique",
    )
    parser.add_argument(
        "--intro-date",
        default="",
        help="Texte Date pour le générique dynamique",
    )
    parser.add_argument(
        "--intro-episode",
        default="",
        help="Texte Épisode pour le générique dynamique",
    )
    parser.add_argument(
        "--preview-text",
        action="store_true",
        help=(
            "Génère uniquement l'image PNG du texte sur fond transparent (--intro-font requis). "
            "Ouvre l'image avec l'aperçu système. Aucun dossier source nécessaire."
        ),
    )
    args = parser.parse_args()

    if args.preview_text:
        if not args.intro_font:
            print("Erreur : --preview-text nécessite --intro-font <police.ttf>", file=sys.stderr)
            sys.exit(1)
        font_path = Path(args.intro_font)
        if not font_path.exists():
            print(f"Erreur : police introuvable : {font_path}", file=sys.stderr)
            sys.exit(1)
        output_dir_path = Path(args.output_dir) if args.output_dir else font_path.parent
        output_dir_path.mkdir(parents=True, exist_ok=True)
        preview_path = output_dir_path / "apercu_texte.png"
        saison = args.intro_saison
        date = args.intro_date
        episode = args.intro_episode
        if not (saison or date or episode):
            print("Erreur : remplis au moins --intro-saison, --intro-date ou --intro-episode.", file=sys.stderr)
            sys.exit(1)
        ok = generate_text_overlay(saison, date, episode, str(font_path), str(preview_path))
        if not ok:
            print("Erreur : impossible de générer l'image (Pillow installé ?)", file=sys.stderr)
            sys.exit(1)
        print(f"Image générée : {preview_path}")
        return

    if args.intro_only:
        if not args.intro:
            print("Erreur : --intro-only nécessite --intro <chemin_vidéo>", file=sys.stderr)
            sys.exit(1)
        intro_video_path = Path(args.intro)
        output_dir_path = Path(args.output_dir) if args.output_dir else intro_video_path.parent
        output_dir_path.mkdir(parents=True, exist_ok=True)
        output_path = output_dir_path / "Generique.mp4"

        bg_path = Path(args.intro_bg) if args.intro_bg else None
        font_path = Path(args.intro_font) if args.intro_font else None
        texts = (args.intro_saison, args.intro_date, args.intro_episode)

        print(f"Génération du générique seul : {intro_video_path.name} -> {output_path}")

        def cli_intro_progress(phase: int, pct: float, folder_idx: int, total_folders: int) -> None:
            sys.stdout.write(f"\r[Générique] {pct:.1f}%  ")
            sys.stdout.flush()

        result = generate_intro_only(
            intro_video=intro_video_path,
            output_path=output_path,
            intro_bg=bg_path,
            intro_font=font_path,
            intro_texts=texts,
            progress_callback=cli_intro_progress,
        )
        print(f"\nGénérique créé : {result}")
        return

    if not args.folder:
        run_gui()
        return

    # PRE-SCAN pour les vidéos courtes (< 10s) en CLI
    exclude_files = set()
    files_to_scan = []
    prescan_durations: dict[Path, float] = {}
    if args.subfolders:
        parent = Path(args.folder).expanduser().resolve()
        if parent.exists() and parent.is_dir():
            for sub in parent.iterdir():
                if sub.is_dir():
                    try:
                        files_to_scan.extend(get_video_files_sorted(sub))
                    except FileNotFoundError:
                        pass
    else:
        try:
            files_to_scan.extend(get_video_files_sorted(args.folder))
        except FileNotFoundError:
            pass
            
    for p in files_to_scan:
        try:
            dur = get_video_duration(p)
            prescan_durations[p] = dur
            if 0.0 < dur < 10.0:
                print(f"\n⚠️ Vidéo très courte détectée : '{p.name}' ({dur:.1f} secondes).")
                ans = input("Il s'agit souvent d'une fausse manipulation. Souhaitez-vous la CONSERVER dans le montage ? [o/N] : ")
                if ans.strip().lower() not in ('o', 'oui', 'y', 'yes'):
                    exclude_files.add(p)
        except Exception:
            pass

    intro_video = Path(args.intro) if args.intro else None
    intro_bg = Path(args.intro_bg) if args.intro_bg else None
    intro_font = Path(args.intro_font) if args.intro_font else None
    intro_texts = (args.intro_saison, args.intro_date, args.intro_episode)
    output_dir = Path(args.output_dir) if args.output_dir else None

    workload = compute_workload_metrics(
        folder_path=args.folder,
        subfolders_mode=args.subfolders,
        exclude_files=exclude_files,
        output_dir=output_dir,
        intro_video=intro_video,
        intro_font=intro_font,
        intro_texts=intro_texts,
        duration_cache=prescan_durations,
    )
    total_size_bytes = int(workload["total_size_bytes"])
    total_video_duration = float(workload["total_video_duration_s"])

    est_phases, est_size = estimate_phases_from_history(
        total_size_bytes=total_size_bytes,
        total_duration_s=total_video_duration,
        underwater_filter=args.underwater_filter,
        eco_mode=False,
        subfolders_mode=args.subfolders,
        intro_encode_duration_s=float(workload["intro_encode_duration_s"]),
        intro_encode_size_bytes=int(workload["intro_encode_size_bytes"]),
        p1_encode_duration_s=float(workload["p1_encode_duration_s"]),
        p1_encode_size_bytes=int(workload["p1_encode_size_bytes"]),
        p3_total_checks=int(workload["p3_total_checks"]),
    )
    est_time = sum(est_phases.values())
    print(f"\n--- Estimations basées sur l'historique ---")
    print(f"Durée de traitement : ~{format_time(est_time)}")
    print(f"Taille de sortie    : ~{est_size / (1024**3):.2f} Go\n")

    cli_tracker = MontageProgressTracker(est_phases=est_phases, est_size_bytes=est_size)
    cli_tracker.start()
    cli_state = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}

    def cli_progress_callback(phase: int, pct: float, folder_idx: int, total_folders: int) -> None:
        cli_state[phase] = pct
        cli_tracker.update_phase(phase, pct)
        elapsed, remaining = cli_tracker.get_elapsed_and_remaining()

        prefix = f"[{folder_idx}/{total_folders}] " if total_folders > 1 else ""
        sys.stdout.write(
            f"\r{prefix}[0/3] Gén: {cli_state[0]:.1f}% | [1/3] Réenc: {cli_state[1]:.1f}% | "
            f"[2/3] Concat: {cli_state[2]:.1f}% | [3/3] Vérif: {cli_state[3]:.1f}% | "
            f"Écoulé: {format_time(elapsed)} | Reste: {format_time(remaining)} "
        )
        sys.stdout.flush()

    phase_stats: dict = {}

    if args.subfolders:
        outputs, frozen_reports, bitrate = concatenate_subfolders(
            parent_folder_path=args.folder,
            get_output_dir=lambda: output_dir,
            overwrite=not args.no_overwrite,
            progress_callback=cli_progress_callback,
            underwater_filter=args.underwater_filter,
            exclude_files=exclude_files,
            get_intro_video=lambda: intro_video,
            get_intro_bg=lambda: intro_bg,
            get_intro_font=lambda: intro_font,
            get_intro_texts=lambda: intro_texts,
            stats_out=phase_stats,
            get_active_time=cli_tracker.get_active_time,
        )
        
        processing_time, _ = cli_tracker.get_elapsed_and_remaining()
        output_size_bytes = sum(p.stat().st_size for p in outputs if p.exists())
        save_processing_history(
            duration_s=processing_time,
            total_size_bytes=total_size_bytes,
            total_video_duration_s=total_video_duration,
            output_size_bytes=output_size_bytes,
            target_bitrate_bps=bitrate,
            underwater_filter=args.underwater_filter,
            eco_mode=False,
            subfolders_mode=args.subfolders,
            phase_stats=phase_stats,
        )
        
        print()  # saut de ligne après la progression
        print(f"{len(outputs)} vidéos créées:")
        for output in outputs:
            print(f"- {output}")
            if output in frozen_reports:
                intervals_str = ", ".join(f"{t_start:.1f}s à {t_end:.1f}s" for t_start, t_end in frozen_reports[output])
                print(f"  ⚠️ WARNING : Portions figées détectées : {intervals_str}")
            else:
                print("  Tout s'est bien passé.")
    else:
        output, frozen, bitrate = concatenate_videos(
            folder_path=args.folder,
            get_output_dir=lambda: output_dir,
            overwrite=not args.no_overwrite,
            progress_callback=cli_progress_callback,
            underwater_filter=args.underwater_filter,
            exclude_files=exclude_files,
            get_intro_video=lambda: intro_video,
            get_intro_bg=lambda: intro_bg,
            get_intro_font=lambda: intro_font,
            get_intro_texts=lambda: intro_texts,
            stats_out=phase_stats,
            get_active_time=cli_tracker.get_active_time,
        )
        
        processing_time, _ = cli_tracker.get_elapsed_and_remaining()
        output_size_bytes = output.stat().st_size if output.exists() else 0
        save_processing_history(
            duration_s=processing_time,
            total_size_bytes=total_size_bytes,
            total_video_duration_s=total_video_duration,
            output_size_bytes=output_size_bytes,
            target_bitrate_bps=bitrate,
            underwater_filter=args.underwater_filter,
            eco_mode=False,
            subfolders_mode=args.subfolders,
            phase_stats=phase_stats,
        )
        
        print()  # saut de ligne après la progression
        print(f"Vidéo concaténée créée: {output}")
        if frozen:
            intervals_str = ", ".join(f"{t_start:.1f}s à {t_end:.1f}s" for t_start, t_end in frozen)
            print(f"⚠️ WARNING : Portions figées détectées : {intervals_str}")
        else:
            print("Tout s'est bien passé.")


if __name__ == "__main__":
    main()
