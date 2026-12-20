#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monteur_3D_SbS.py - Montage Stéréoscopique 3D Side-by-Side (SbS) à 120 FPS
Fusionne 2 flux vidéo (Caméra Gauche & Caméra Droite) de mêmes réglages :
- Synchronisation audio ultra-précise à la frame près (détection de clap sonore dans les 10 premières secondes).
- Ajustement visuel interactif (+/- frames) avec aperçu direct des deux images.
- Mixage audio stéréo réel : Caméra Gauche -> Canal Gauche (FL), Caméra Droite -> Canal Droit (FR).
- Encodage HEVC matériel haute qualité (hevc_videotoolbox sur macOS / libx265 / vaapi).
- Formats : Full SbS (résolution doublée pour qualité maximale) ou Half SbS (16:9 standard pour vidéoprojecteur DLP-Link).
- Supporte soit une paire unique de vidéos, soit deux dossiers complets de caméras à assembler en une vidéo finale.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import io
import json
import logging
import math
import os

# Désactive les avertissements de sécurité de fork CoreFoundation sous macOS
os.environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from PIL import Image, ImageDraw, ImageTk
except ModuleNotFoundError:
    # Si le python3 par défaut de Homebrew (ex: 3.15) n'a pas python-tk ou Pillow installé,
    # bascule automatiquement vers une version de Python Homebrew disposant des modules (ex: python3.14).
    if not os.environ.get("_MONTEUR_TK_REEXEC"):
        for _cand in ("/opt/homebrew/bin/python3.14", "/opt/homebrew/bin/python3.13", "/opt/homebrew/bin/python3.12"):
            if Path(_cand).exists() and os.access(_cand, os.X_OK):
                os.environ["_MONTEUR_TK_REEXEC"] = "1"
                os.execv(_cand, [_cand, *sys.argv])
    raise

try:
    import numpy as np
except ImportError:
    np = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

SETTINGS_FILE = Path(__file__).resolve().parent / "ui_settings_3d.json"
CACHE_DIR = Path(__file__).resolve().parent / "Cache_Monteur_3D"

DEFAULT_BITRATE_MACOS_HEVC = 60_000_000  # 60 Mbps pour SbS haute résolution / 120 fps
CALIBRATIONS_FILENAME = "calibrations_3d.json"
GLOBAL_CALIBRATIONS_FILE = SETTINGS_FILE.parent / CALIBRATIONS_FILENAME


def load_calibrations_from_file(file_path: Path) -> dict[str, dict]:
    """Charge un dictionnaire de calages depuis un fichier JSON (supporte format direct ou projet)."""
    if not file_path.exists():
        return {}
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if "calibrations" in data and isinstance(data["calibrations"], list):
                res = {}
                for c in data["calibrations"]:
                    k = c.get("key") or f"{c.get('left_name')}___{c.get('right_name')}"
                    res[k] = c
                return res
            # Format dictionnaire direct {key: calib_dict}
            return data
        elif isinstance(data, list):
            return {c.get("key", f"{c.get('left_name')}___{c.get('right_name')}"): c for c in data}
    except Exception as exc:
        logging.warning(f"Impossible de lire le fichier de calages {file_path}: {exc}")
    return {}


def save_calibrations_to_file(calibs: dict[str, dict], file_path: Path) -> bool:
    """Enregistre un dictionnaire de calages dans un fichier JSON sans écraser d'autres paires existantes."""
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        existing = load_calibrations_from_file(file_path)
        existing.update(calibs)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
        return True
    except Exception as exc:
        logging.warning(f"Impossible d'enregistrer les calages dans {file_path}: {exc}")
        return False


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


def parse_timecode_str(
    val_str: str,
    max_dur: Optional[float] = None,
    max_duration: Optional[float] = None,
) -> Optional[float]:
    """
    Convertit une chaîne de temps saisie par l'utilisateur en secondes :
    - 'debut', 'start', '0' -> 0.0
    - 'fin', 'end', 'max' -> max_dur
    - 'MM:SS' ou 'HH:MM:SS' (avec décimales optionnelles, ex: '02:15.5' ou '1:04:10')
    - Format avec unités '2m15s', '1h02m10s', '135s'
    - Nombre de secondes direct '135.5'
    """
    if max_dur is None and max_duration is not None:
        max_dur = max_duration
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

    # Support du format ex: 1h02m15s ou 2m30s
    import re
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
    total_duration: Optional[float] = None,
    max_duration: Optional[float] = None,
) -> list[tuple[float, float]]:
    """
    Trie, borne dans [0, total_duration] et fusionne les intervalles à tronquer qui se chevauchent.
    """
    if total_duration is None and max_duration is not None:
        total_duration = max_duration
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
    """
    Calcule la liste ordonnée des segments temporels [début, fin] CONSERVÉS
    après suppression des intervalles `cut_intervals` sur [0, total_duration].
    """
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


def pair_to_calib_dict(pair: SbSPairItem) -> dict:
    """Convertit une paire et ses réglages actuels en dictionnaire de métadonnées de calage."""
    insp_t = getattr(pair, "inspection_time", None)
    raw_cuts = getattr(pair, "cut_intervals", []) or []
    cuts_serialized = [[round(float(a), 3), round(float(b), 3)] for a, b in raw_cuts]
    return {
        "key": f"{pair.left_path.name}___{pair.right_path.name}",
        "left_name": pair.left_path.name,
        "right_name": pair.right_path.name,
        "left_path": str(pair.left_path.resolve()),
        "right_path": str(pair.right_path.resolve()),
        "sync_time_left": round(float(pair.sync_time_left), 4),
        "sync_time_right": round(float(pair.sync_time_right), 4),
        "offset_frames": int(pair.offset_frames),
        "offset_seconds": round(float(pair.sync_time_left - pair.sync_time_right), 4),
        "align_dx": int(pair.align_dx),
        "align_dy": int(pair.align_dy),
        "align_confidence": round(float(pair.align_confidence), 4),
        "inspection_time": round(float(insp_t if insp_t is not None else 0.0), 3),
        "cut_intervals": cuts_serialized,
        "calibrated": bool(getattr(pair, "calibrated", False)),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
    }


def apply_calib_to_pair(pair: SbSPairItem, calib: dict) -> None:
    """Applique les paramètres de calage sauvegardés à une paire SbSPairItem."""
    pair.sync_time_left = float(calib["sync_time_left"])
    pair.sync_time_right = float(calib["sync_time_right"])
    pair.clap_time_left = pair.sync_time_left
    pair.clap_time_right = pair.sync_time_right
    pair.align_dx = int(calib.get("align_dx", 0))
    pair.align_dy = int(calib.get("align_dy", 0))
    pair.align_confidence = float(calib.get("align_confidence", 1.0))
    pair.align_computed = True
    pair.calibrated = bool(calib.get("calibrated", True))
    if "inspection_time" in calib and calib["inspection_time"] is not None:
        pair.inspection_time = float(calib["inspection_time"])
    if "cut_intervals" in calib and isinstance(calib["cut_intervals"], list):
        pair.cut_intervals = normalize_cut_intervals(calib["cut_intervals"])


# ==============================================================================
# ANALYSE D'ALIGNEMENT OPTIQUE (AUTOCORRÉLATION / CORRÉLATION DE PHASE 2D)
# ==============================================================================

def compute_phase_correlation(arr_l: np.ndarray, arr_r: np.ndarray, max_offset: int = 250) -> tuple[int, int, float]:
    """
    Calcule le décalage (dx, dy) entre l'image Gauche et l'image Droite
    par corrélation de phase normalisée 2D sur le centre des images.
    dx = x_R - x_L : décalage horizontal (en pixels natifs)
    dy = y_R - y_L : décalage vertical (en pixels natifs)
    Retourne (dx, dy, indice_de_confiance).
    """
    if np is None:
        return 0, 0, 0.0

    h, w = arr_l.shape
    # Fenêtre de Hanning 2D pour éliminer les artéfacts de bords lors de la FFT
    win = np.hanning(h)[:, None] * np.hanning(w)[None, :]
    l_win = (arr_l - np.mean(arr_l)) * win
    r_win = (arr_r - np.mean(arr_r)) * win

    F_l = np.fft.rfft2(l_win)
    F_r = np.fft.rfft2(r_win)

    cross_power = F_r * np.conj(F_l)
    norm = np.abs(cross_power) + 1e-9
    normalized_cps = cross_power / norm

    corr = np.fft.irfft2(normalized_cps, s=(h, w))
    corr_shifted = np.fft.fftshift(corr)
    cy, cx = h // 2, w // 2

    # Recherche restreinte au voisinage du centre pour éviter tout repliement spectral
    max_dy = min(max_offset, cy)
    max_dx = min(max_offset, cx)
    search_area = corr_shifted[cy - max_dy : cy + max_dy + 1, cx - max_dx : cx + max_dx + 1]

    py, px = np.unravel_index(np.argmax(search_area), search_area.shape)
    dy = int(py - max_dy)
    dx = int(px - max_dx)
    confidence = float(search_area[py, px])
    return dx, dy, confidence


def extract_center_crop_raw(
    video_path: Path,
    timestamp: float,
    native_w: int,
    native_h: int,
    crop_factor: float = 0.5,
    crop_rect: Optional[tuple[float, float, float, float]] = None,
) -> Optional[np.ndarray]:
    """
    Extrait la zone centrale (ou le rectangle normalisé crop_rect) d'une frame à l'échelle 1:1 (pixels natifs)
    en niveaux de gris pour le calcul d'autocorrélation/inter-corrélation 2D.
    """
    if not video_path.exists() or np is None:
        return None
    ts = max(0.0, timestamp)
    if crop_rect is not None and crop_rect != (0.0, 0.0, 1.0, 1.0):
        rx0, ry0, rx1, ry1 = crop_rect
        cx = max(0, ((int(native_w * rx0)) // 2) * 2)
        cy = max(0, ((int(native_h * ry0)) // 2) * 2)
        cw = max(32, ((int(native_w * (rx1 - rx0))) // 2) * 2)
        ch = max(32, ((int(native_h * (ry1 - ry0))) // 2) * 2)
        if cx + cw > native_w:
            cw = ((native_w - cx) // 2) * 2
        if cy + ch > native_h:
            ch = ((native_h - cy) // 2) * 2
    else:
        crop_factor = max(0.1, min(1.0, float(crop_factor)))
        cw = ((int(native_w * crop_factor)) // 2) * 2
        ch = ((int(native_h * crop_factor)) // 2) * 2
        cx = (((native_w - cw) // 2) // 2) * 2
        cy = (((native_h - ch) // 2) // 2) * 2

    for use_hwaccel in ([True, False] if sys.platform == "darwin" else [False]):
        cmd = ["ffmpeg", "-y"]
        if use_hwaccel:
            cmd.extend(["-hwaccel", "videotoolbox"])
        cmd.extend([
            "-ss", f"{ts:.4f}",
            "-i", str(video_path),
            "-vframes", "1",
            "-vf", f"crop={cw}:{ch}:{cx}:{cy},format=gray",
            "-f", "image2pipe",
            "-vcodec", "rawvideo",
            "-"
        ])
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            raw_data, _ = proc.communicate(timeout=10)
            expected_bytes = cw * ch
            if len(raw_data) >= expected_bytes:
                arr = np.frombuffer(raw_data[:expected_bytes], dtype=np.uint8).reshape((ch, cw))
                return arr.astype(np.float32)
        except Exception:
            continue
    return None


def extract_center_crop_rgb(
    video_path: Path,
    timestamp: float,
    native_w: int,
    native_h: int,
    crop_factor: float = 1.0,
) -> Optional[Image.Image]:
    """
    Extrait une frame (entière par défaut ou zone centrale) à l'échelle 1:1 en couleur RGB (JPEG haute qualité)
    pour l'affichage du viseur anaglyphe 3D et le zoom interactif par rectangle.
    """
    if not video_path.exists():
        return None
    crop_factor = max(0.1, min(1.0, float(crop_factor)))
    ts = max(0.0, timestamp)
    cw = ((int(native_w * crop_factor)) // 2) * 2
    ch = ((int(native_h * crop_factor)) // 2) * 2
    cx = (((native_w - cw) // 2) // 2) * 2
    cy = (((native_h - ch) // 2) // 2) * 2

    for use_hwaccel in ([True, False] if sys.platform == "darwin" else [False]):
        cmd = ["ffmpeg", "-y"]
        if use_hwaccel:
            cmd.extend(["-hwaccel", "videotoolbox"])
        cmd.extend([
            "-ss", f"{ts:.4f}",
            "-i", str(video_path),
            "-vframes", "1",
        ])
        if crop_factor < 0.999:
            cmd.extend(["-vf", f"crop={cw}:{ch}:{cx}:{cy}"])
        cmd.extend([
            "-f", "image2",
            "-c:v", "mjpeg",
            "-q:v", "2",
            "-"
        ])
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            raw_data, _ = proc.communicate(timeout=10)
            if raw_data and len(raw_data) > 100:
                return Image.open(io.BytesIO(raw_data)).convert("RGB")
        except Exception:
            continue
    return None


def make_anaglyph_crop(
    crop_l: Image.Image,
    crop_r: Image.Image,
    dx: int,
    dy: int,
    color_mode: str = "red_green",
    draw_crosshair: bool = True,
    zoom_rect: Optional[tuple[float, float, float, float]] = None,
) -> Image.Image:
    """
    Combine deux images (Gauche et Droite) en une image anaglyphe 3D
    décalée de (dx, dy) pixels et éventuellement recadrée sur le rectangle zoom_rect=(rx0, ry0, rx1, ry1)
    pour vérifier et régler la convergence au pixel près.
    """
    w = min(crop_l.width, crop_r.width)
    h = min(crop_l.height, crop_r.height)

    min_xl = max(0, -dx)
    max_xl = max(min_xl + 10, min(w, w - dx))
    min_yl = max(0, -dy)
    max_yl = max(min_yl + 10, min(h, h - dy))

    if zoom_rect is not None and zoom_rect != (0.0, 0.0, 1.0, 1.0):
        rx0, ry0, rx1, ry1 = zoom_rect
        x0_l = int(round(rx0 * w))
        y0_l = int(round(ry0 * h))
        x1_l = int(round(rx1 * w))
        y1_l = int(round(ry1 * h))
        bx0 = max(min_xl, min(max_xl - 8, x0_l))
        by0 = max(min_yl, min(max_yl - 8, y0_l))
        bx1 = max(bx0 + 8, min(max_xl, x1_l))
        by1 = max(by0 + 8, min(max_yl, y1_l))
    else:
        bx0, by0 = min_xl, min_yl
        bx1, by1 = max_xl, max_yl

    w_crop = max(8, bx1 - bx0)
    h_crop = max(8, by1 - by0)
    xl, yl = bx0, by0
    xr = max(0, min(w - w_crop, bx0 + dx))
    yr = max(0, min(h - h_crop, by0 + dy))

    sub_l = crop_l.crop((xl, yl, xl + w_crop, yl + h_crop))
    sub_r = crop_r.crop((xr, yr, xr + w_crop, yr + h_crop))

    if color_mode == "red_green":
        # Rouge = Gauche, Vert = Droite, Bleu = 0 (idéal pour régler sans ambiguïté)
        r_chan = sub_l.convert("L")
        g_chan = sub_r.convert("L")
        b_chan = Image.new("L", (w_crop, h_crop), 0)
        anaglyph = Image.merge("RGB", (r_chan, g_chan, b_chan))
    elif color_mode in ("monochrome", "red_cyan"):
        # Rouge = Gauche, Cyan (Vert + Bleu) = Droite (anaglyphe monochrome)
        r_chan = sub_l.convert("L")
        g_chan = sub_r.convert("L")
        anaglyph = Image.merge("RGB", (r_chan, g_chan, g_chan))
    elif color_mode in ("optimized", "color_cyan"):
        # Couleurs réelles : R de Gauche, G et B de Droite
        r_l, _, _ = sub_l.split()
        _, g_r, b_r = sub_r.split()
        anaglyph = Image.merge("RGB", (r_l, g_r, b_r))
    elif color_mode == "side_by_side":
        anaglyph = Image.new("RGB", (w_crop * 2, h_crop))
        anaglyph.paste(sub_l, (0, 0))
        anaglyph.paste(sub_r, (w_crop, 0))
    else:
        r_chan = sub_l.convert("L")
        g_chan = sub_r.convert("L")
        b_chan = Image.new("L", (w_crop, h_crop), 0)
        anaglyph = Image.merge("RGB", (r_chan, g_chan, b_chan))

    if draw_crosshair:
        d = ImageDraw.Draw(anaglyph)
        cx, cy = anaglyph.width // 2, anaglyph.height // 2
        d.line((cx - 15, cy, cx + 15, cy), fill="#ffffff", width=1)
        d.line((cx, cy - 15, cx, cy + 15), fill="#ffffff", width=1)
        d.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), outline="#ffffff", width=1)

    anaglyph.info["crop_box"] = (bx0, by0, w_crop, h_crop, w, h)
    return anaglyph



# ==============================================================================
# GESTION DES RÉGLAGES
# ==============================================================================

def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_settings(data: dict) -> None:
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def format_time(seconds: float) -> str:
    if seconds < 0:
        return "inconnu"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}h {mins:02d}m {secs:02d}s"
    if mins > 0:
        return f"{mins}m {secs:02d}s"
    return f"{secs}s"


# ==============================================================================
# HISTORIQUE DE TRAITEMENT 3D & ESTIMATION DYNAMIQUE DU TEMPS RESTANT
# ==============================================================================

HISTORY_3D_COLUMNS = [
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
    "Format 3D",
    "Alignement optique",
    "Filtre plongee",
    "Mode eco (4 coeurs)",
    "Nb paires",
    "Echantillon test",
    "Codec",
    "Temps Phase 1 Rendu SbS (s)",
    "Duree encodee Phase 1 (s)",
    "Taille encodee Phase 1 (octets)",
    "Temps Phase 2 Concat (s)",
]

MIN_DETAILED_3D_ROWS_TO_DROP_LEGACY = 10
HISTORY_3D_FILE = Path(__file__).resolve().parent / "historique_traitement_3d.csv"
HISTORY_2D_FALLBACK_FILE = Path(__file__).resolve().parent / "historique_traitement.csv"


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


def _weighted_average(items: list[tuple[float, float]]) -> Optional[float]:
    if not items:
        return None
    total_w = sum(w for _, w in items)
    if total_w <= 0.0:
        return None
    return sum(v * w for v, w in items) / total_w


def _is_detailed_3d_row(row: dict[str, str]) -> bool:
    p1_str = (row.get("Temps Phase 1 Rendu SbS (s)") or "").strip()
    dur_str = (row.get("Duree encodee Phase 1 (s)") or "").strip()
    return bool(p1_str and dur_str)


def _read_csv_rows(csv_file: Path, expected_columns: list[str]) -> list[dict[str, str]]:
    if not csv_file.exists():
        return []
    rows: list[dict[str, str]] = []
    try:
        with open(csv_file, mode="r", encoding="utf-8", newline="") as f:
            raw_rows = list(csv.reader(f))
        if not raw_rows:
            return []
        header = raw_rows[0]
        for raw in raw_rows[1:]:
            if not any(cell.strip() for cell in raw):
                continue
            row_dict: dict[str, str] = {}
            for idx, col_name in enumerate(expected_columns):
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


def save_3d_processing_history(
    duration_s: float,
    total_size_bytes: int,
    total_video_duration_s: float,
    output_size_bytes: int,
    target_bitrate_bps: int,
    is_full_sbs: bool,
    align_optique: bool,
    underwater_filter: bool,
    eco_mode: bool,
    nb_pairs: int,
    is_sample: bool,
    phase1_s: float,
    phase2_s: float = 0.0,
) -> None:
    """
    Enregistre chaque rendu 3D SbS dans historique_traitement_3d.csv.
    Dès que 10 montages détaillés sont présents, les éventuelles anciennes lignes
    incomplètes sont purgées automatiquement.
    """
    if total_video_duration_s <= 0.0 or duration_s <= 0.0:
        return
    history_file = HISTORY_3D_FILE
    existing_rows = _read_csv_rows(history_file, HISTORY_3D_COLUMNS)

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
        "Format 3D": "FullSbS" if is_full_sbs else "HalfSbS",
        "Alignement optique": "Oui" if align_optique else "Non",
        "Filtre plongee": "Oui" if underwater_filter else "Non",
        "Mode eco (4 coeurs)": "Oui" if eco_mode else "Non",
        "Nb paires": str(nb_pairs),
        "Echantillon test": "Oui" if is_sample else "Non",
        "Codec": "HEVC",
        "Temps Phase 1 Rendu SbS (s)": f"{phase1_s:.2f}",
        "Duree encodee Phase 1 (s)": f"{total_video_duration_s:.2f}",
        "Taille encodee Phase 1 (octets)": str(total_size_bytes),
        "Temps Phase 2 Concat (s)": f"{phase2_s:.2f}",
    }

    all_rows = existing_rows + [new_row]
    detailed_rows = [r for r in all_rows if _is_detailed_3d_row(r)]
    rows_to_save = detailed_rows if len(detailed_rows) >= MIN_DETAILED_3D_ROWS_TO_DROP_LEGACY else all_rows

    try:
        with open(history_file, mode="w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(HISTORY_3D_COLUMNS)
            for r in rows_to_save:
                writer.writerow([r.get(col, "") for col in HISTORY_3D_COLUMNS])
    except Exception as exc:
        logging.warning(f"Impossible d'enregistrer l'historique 3D : {exc}")


def compute_3d_workload_metrics(
    pairs_to_process: list["SbSPairItem"],
    cut_at_clap: bool,
    sample_duration: Optional[float] = None,
) -> dict:
    """
    Calcule la durée exacte à encoder et le volume d'octets sources effectivement traité
    pour chaque paire (en tenant compte du rognage au clap, des intervalles tronqués
    et d'un éventuel échantillon court).
    """
    pair_durations_s: list[float] = []
    pair_sizes_bytes: list[int] = []

    for pair in pairs_to_process:
        start_l, start_r, res_dur, _ = pair.get_montage_params(cut_at_clap=cut_at_clap)
        dur_l = max(0.1, pair.get_duration_left())
        dur_r = max(0.1, pair.get_duration_right())
        base_res_dur = max(0.5, res_dur if res_dur > 0 else min(dur_l, dur_r))
        kept_segs = compute_kept_segments(getattr(pair, "cut_intervals", []) or [], base_res_dur)
        kept_dur = sum(e - s for s, e in kept_segs) if kept_segs else 0.5
        eff_dur = max(0.5, kept_dur)
        if sample_duration is not None and sample_duration > 0:
            eff_dur = min(eff_dur, float(sample_duration))

        try:
            sz_l = pair.left_path.stat().st_size
        except Exception:
            sz_l = 0
        try:
            sz_r = pair.right_path.stat().st_size
        except Exception:
            sz_r = 0

        frac_l = min(1.0, eff_dur / dur_l)
        frac_r = min(1.0, eff_dur / dur_r)
        eff_bytes = int(sz_l * frac_l + sz_r * frac_r)

        pair_durations_s.append(eff_dur)
        pair_sizes_bytes.append(max(1, eff_bytes))

    return {
        "pair_durations_s": pair_durations_s,
        "pair_sizes_bytes": pair_sizes_bytes,
        "total_duration_s": sum(pair_durations_s),
        "total_size_bytes": sum(pair_sizes_bytes),
    }


def estimate_3d_phases_from_history(
    total_size_bytes: int,
    total_duration_s: float,
    is_full_sbs: bool,
    underwater_filter: bool,
    eco_mode: bool,
    concat_mode: bool = False,
) -> tuple[dict[int, float], int]:
    """
    Estime la durée de la Phase 1 (Rendu SbS) et de la Phase 2 (Concaténation éventuelle)
    ainsi que la taille finale en octets :
    - Moins de 10 montages 3D détaillés : pondération exponentielle favorisant les rendus récents.
    - 10 montages 3D détaillés ou plus : moyenne arithmétique simple sur les rendus détaillés.
    - Si aucun historique 3D n'existe encore, s'appuie en repli sur l'historique 2D (historique_traitement.csv).
    """
    rows = _read_csv_rows(HISTORY_3D_FILE, HISTORY_3D_COLUMNS)
    detailed_rows = [r for r in rows if _is_detailed_3d_row(r)]
    use_only_detailed = len(detailed_rows) >= MIN_DETAILED_3D_ROWS_TO_DROP_LEGACY
    source_rows = detailed_rows if use_only_detailed else rows

    weighted_rows: list[tuple[dict[str, str], float]] = []
    for idx, r in enumerate(source_rows):
        w = 1.0 if use_only_detailed else (1.25 ** idx)
        weighted_rows.append((r, w))

    target_fmt = "FullSbS" if is_full_sbs else "HalfSbS"
    target_uw = "Oui" if underwater_filter else "Non"
    target_eco = "Oui" if eco_mode else "Non"

    def collect_3d_rates(strict_level: int):
        p1_dur_rates: list[tuple[float, float]] = []
        p1_size_rates: list[tuple[float, float]] = []
        p2_size_rates: list[tuple[float, float]] = []
        comp_ratios: list[tuple[float, float]] = []

        for r, w in weighted_rows:
            if strict_level >= 2:
                if r.get("Format 3D") != target_fmt or r.get("Filtre plongee") != target_uw or r.get("Mode eco (4 coeurs)") != target_eco:
                    continue
            elif strict_level == 1:
                if r.get("Format 3D") != target_fmt:
                    continue

            t_p1 = _safe_float(r.get("Temps Phase 1 Rendu SbS (s)"), _safe_float(r.get("Temps de traitement (s)")))
            d_p1 = _safe_float(r.get("Duree encodee Phase 1 (s)"), _safe_float(r.get("Duree source (s)")))
            s_p1 = _safe_int(r.get("Taille encodee Phase 1 (octets)"), _safe_int(r.get("Taille source (octets)")))
            s_out = _safe_int(r.get("Taille sortie (octets)"))
            t_p2 = _safe_float(r.get("Temps Phase 2 Concat (s)"))

            if t_p1 > 0.0 and d_p1 > 0.0:
                p1_dur_rates.append((t_p1 / d_p1, w))
                if s_p1 > 0:
                    p1_size_rates.append((t_p1 / s_p1, w))
            if s_p1 > 0 and s_out > 0:
                comp_ratios.append((s_out / s_p1, w))
            if t_p2 > 0.0 and s_p1 > 0:
                p2_size_rates.append((t_p2 / s_p1, w))

        return p1_dur_rates, p1_size_rates, p2_size_rates, comp_ratios

    p1_dur_rates, p1_size_rates, p2_size_rates, comp_ratios = collect_3d_rates(strict_level=2)
    if not p1_dur_rates:
        p1_dur_rates, p1_size_rates, p2_size_rates, comp_ratios = collect_3d_rates(strict_level=1)
    if not p1_dur_rates:
        p1_dur_rates, p1_size_rates, p2_size_rates, comp_ratios = collect_3d_rates(strict_level=0)

    avg_p1_dur_rate = _weighted_average(p1_dur_rates)
    avg_p1_size_rate = _weighted_average(p1_size_rates)
    avg_p2_size_rate = _weighted_average(p2_size_rates)
    avg_comp = _weighted_average(comp_ratios)

    # Repli initial sur historique_traitement.csv (2D) si aucun rendu 3D n'a encore été enregistré
    if avg_p1_dur_rate is None and HISTORY_2D_FALLBACK_FILE.exists():
        try:
            with open(HISTORY_2D_FALLBACK_FILE, mode="r", encoding="utf-8", newline="") as f:
                raw_2d = list(csv.reader(f))
            if len(raw_2d) > 1:
                fb_dur_rates: list[tuple[float, float]] = []
                fb_size_rates: list[tuple[float, float]] = []
                sbs_mult = 1.35 if is_full_sbs else 1.05
                for idx, r in enumerate(raw_2d[1:]):
                    if len(r) >= 6:
                        t_tot = _safe_float(r[1])
                        s_src = _safe_int(r[3])
                        d_src = _safe_float(r[5])
                        t_enc = _safe_float(r[17]) if len(r) > 17 and r[17].strip() else (0.92 * t_tot)
                        w = 1.25 ** idx
                        if t_enc > 0 and d_src > 0:
                            fb_dur_rates.append(((t_enc / d_src) * sbs_mult, w))
                        if t_enc > 0 and s_src > 0:
                            # En 3D, total_size_bytes inclut déjà Gauche + Droite (2 flux)
                            fb_size_rates.append(((t_enc / (s_src * 2.0)) * sbs_mult, w))
                avg_p1_dur_rate = _weighted_average(fb_dur_rates)
                avg_p1_size_rate = _weighted_average(fb_size_rates)
        except Exception:
            pass

    if total_duration_s <= 0.0 and total_size_bytes <= 0:
        est_p1 = 0.0
    elif avg_p1_dur_rate is not None and avg_p1_size_rate is not None and total_size_bytes > 0:
        est_p1 = 0.5 * (total_duration_s * avg_p1_dur_rate) + 0.5 * (total_size_bytes * avg_p1_size_rate)
    elif avg_p1_dur_rate is not None:
        est_p1 = total_duration_s * avg_p1_dur_rate
    else:
        base_mult = 1.75 if is_full_sbs else 1.25
        if underwater_filter:
            base_mult *= 1.2
        est_p1 = total_duration_s * base_mult

    if not concat_mode:
        est_p2 = 0.0
    elif avg_p2_size_rate is not None and total_size_bytes > 0:
        est_p2 = total_size_bytes * avg_p2_size_rate
    else:
        est_p2 = max(1.0, (total_size_bytes / (1024**3)) * 2.0)

    est_size = int(total_size_bytes * avg_comp) if avg_comp is not None else int(total_size_bytes * (0.45 if is_full_sbs else 0.30))
    return {1: max(0.5, est_p1), 2: max(0.0, est_p2)}, est_size


class SbSProgressTracker:
    """
    Suit en temps réel l'avancement du rendu 3D SbS et fusionne de manière bayésienne
    l'estimation historique avec la vitesse réelle mesurée sur le montage en cours.
    """

    def __init__(self, est_phases: Optional[dict[int, float]] = None, est_size_bytes: int = 0) -> None:
        self.est_phases: dict[int, float] = {1: 0.0, 2: 0.0}
        self.est_size_bytes: int = est_size_bytes
        self.phase_pct: dict[int, float] = {1: 0.0, 2: 0.0}
        self.phase_elapsed: dict[int, float] = {1: 0.0, 2: 0.0}
        self.rem_at_last_pct: dict[int, float] = {1: 0.0, 2: 0.0}
        self.time_at_last_pct: dict[int, float] = {1: 0.0, 2: 0.0}
        self.dyn_phase_total: dict[int, float] = {1: 0.0, 2: 0.0}

        self.active_phase: Optional[int] = None
        self.start_active_time: Optional[float] = None
        self.last_tick_active: Optional[float] = None
        self.is_paused: bool = False
        self.pause_start_wall: Optional[float] = None
        self.total_paused_s: float = 0.0

        if est_phases:
            self.set_initial_estimates(est_phases, est_size_bytes)

    def set_initial_estimates(self, est_phases: dict[int, float], est_size_bytes: int) -> None:
        self.est_size_bytes = est_size_bytes
        for k in (1, 2):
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
        self.active_phase = 1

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
        if phase not in (1, 2):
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
                prior_w = 0.15 * (1.0 - f_k)
                dyn_tot = (prior_w * T_k + t_k) / (prior_w + f_k)
            else:
                dyn_tot = t_k / f_k
            self.dyn_phase_total[phase] = dyn_tot
            self.rem_at_last_pct[phase] = max(0.0, (1.0 - f_k) * dyn_tot)

    def get_elapsed_and_remaining(self) -> tuple[float, float]:
        elapsed = self._sync_clock()
        remaining = 0.0
        for k in (1, 2):
            f_k = self.phase_pct[k] / 100.0
            t_k = self.phase_elapsed[k]
            if f_k >= 1.0:
                rem_k = 0.0
            elif f_k <= 0.0:
                rem_k = max(0.0, self.est_phases[k] - t_k)
            else:
                dt_since_pct = max(0.0, t_k - self.time_at_last_pct[k])
                rem_k = max(0.0, self.rem_at_last_pct[k] - dt_since_pct)
            remaining += rem_k
        return elapsed, remaining


# ==============================================================================
# FFPROBE & MÉTADONNÉES VIDÉO
# ==============================================================================

def get_video_files_sorted(folder: Path) -> list[Path]:
    """Retourne la liste triée des vidéos (.mp4, .mov, etc.) d'un dossier en excluant les fichiers cachés et .lrf."""
    valid_exts = {".mp4", ".mov", ".m4v", ".mkv", ".mts"}
    files = []
    for p in folder.iterdir():
        if p.is_file() and not p.name.startswith("."):
            if p.suffix.lower() in valid_exts and not p.name.lower().endswith(".lrf"):
                files.append(p)
    files.sort(key=lambda x: x.name.lower())
    return files


list_video_files = get_video_files_sorted


def get_video_duration(media_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(media_path)
    ]
    try:
        raw = subprocess.check_output(cmd, text=True).strip()
        return float(raw)
    except Exception as exc:
        raise RuntimeError(f"Impossible de lire la durée de {media_path.name}") from exc


def get_video_properties(media_path: Path) -> tuple[int, int, str]:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate:stream_side_data=rotation:stream_tags=rotate",
        "-of", "json",
        str(media_path)
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
        data = json.loads(raw)
        stream = data.get("streams", [])[0]
        w = int(stream["width"])
        h = int(stream["height"])
        fps_str = str(stream["r_frame_rate"])

        # Tenir compte de l'orientation (rotation 90° / 270°) appliquée automatiquement par FFmpeg
        rot = 0
        for sd in stream.get("side_data_list", []):
            if "rotation" in sd:
                try:
                    rot = int(round(float(sd["rotation"])))
                    break
                except (ValueError, TypeError):
                    pass
        if rot == 0:
            rot_tag = stream.get("tags", {}).get("rotate")
            if rot_tag is not None:
                try:
                    rot = int(round(float(rot_tag)))
                except (ValueError, TypeError):
                    pass
        if abs(rot) % 180 == 90:
            w, h = h, w

        return w, h, fps_str
    except Exception as exc:
        raise RuntimeError(f"Impossible de lire les dimensions de {media_path.name}") from exc


def parse_fps(fps_str: str) -> float:
    try:
        if "/" in fps_str:
            num, den = fps_str.split("/")
            return float(num) / float(den)
        return float(fps_str)
    except Exception:
        return 120.0


def get_color_properties(media_path: Path) -> dict[str, str]:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=color_space,color_transfer,color_primaries,pix_fmt,color_range",
        "-of", "json",
        str(media_path)
    ]
    try:
        raw = subprocess.check_output(cmd, text=True)
        data = json.loads(raw)
        return data.get("streams", [{}])[0]
    except Exception:
        return {}


def estimate_bitrate(files_left: list[Path], files_right: list[Path], is_full_sbs: bool) -> int:
    """Estime le débit binaire HEVC cible pour préserver la qualité maximale."""
    total_size = sum(p.stat().st_size for p in files_left + files_right)
    total_dur = 0.0
    for p in files_left:
        try:
            total_dur += get_video_duration(p)
        except Exception:
            pass

    if total_dur > 0:
        base_bps = int((total_size * 8) / total_dur)
    else:
        base_bps = DEFAULT_BITRATE_MACOS_HEVC

    # Pour du Full SbS (deux images 4K côte à côte), on garantit un débit très généreux
    multiplier = 1.6 if is_full_sbs else 1.1
    chosen = int(base_bps * multiplier)
    return max(chosen, DEFAULT_BITRATE_MACOS_HEVC)


# ==============================================================================
# DÉTECTION DU CLAP SONORE (AUDIO ANALYSIS)
# ==============================================================================

def extract_audio_chunk(
    video_path: Path,
    start_s: float = 0.0,
    duration_s: float = 10.0,
    sample_rate: int = 16000
) -> list[float]:
    """
    Extrait une tranche audio en mono PCM 16-bit 16kHz via FFmpeg.
    Permet un chargement dynamique par morceaux successifs (ex: 0-10s, 10-20s, etc.).
    """
    start_s = max(0.0, start_s)
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start_s:.4f}",
        "-t", f"{duration_s:.4f}",
        "-i", str(video_path),
        "-vn",
        "-ac", "1",
        "-ar", str(sample_rate),
        "-f", "s16le",
        "-"
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        raw_data, _ = proc.communicate(timeout=15)
        if not raw_data:
            return []
        count = len(raw_data) // 2
        samples = struct.unpack(f"<{count}h", raw_data[:count * 2])
        return [s / 32768.0 for s in samples]
    except Exception as exc:
        logging.warning(f"Erreur d'extraction audio ({start_s:.1f}s+{duration_s:.1f}s) pour {video_path.name}: {exc}")
        return []


def extract_audio_samples(video_path: Path, max_duration_s: float = 10.0, sample_rate: int = 16000) -> list[float]:
    """Extrait l'audio des premières secondes en mono PCM 16-bit 16kHz."""
    return extract_audio_chunk(video_path, start_s=0.0, duration_s=max_duration_s, sample_rate=sample_rate)


def detect_clap_time(samples: list[float], sample_rate: int = 16000, start_offset_s: float = 0.0) -> float:
    """
    Repère le clap sonore dans les échantillons audio.
    Un clap se caractérise par une brusque transition d'énergie supérieure au niveau ambiant.
    start_offset_s permet de retourner un temps absolu si l'analyse porte sur une tranche.
    """
    if not samples:
        return start_offset_s

    win_size = int(sample_rate * 0.005)  # fenêtre de 5 ms (~80 échantillons)
    if win_size <= 0:
        win_size = 1

    num_windows = len(samples) // win_size
    energies = []
    for i in range(num_windows):
        chunk = samples[i * win_size : (i + 1) * win_size]
        e = sum(c * c for c in chunk) / win_size
        energies.append(e)

    if not energies:
        return start_offset_s

    avg_energy = sum(energies) / len(energies)
    max_energy = max(energies)
    threshold = max(avg_energy * 3.5, max_energy * 0.4)

    clap_win_idx = 0
    for idx, e in enumerate(energies):
        if e >= threshold:
            clap_win_idx = idx
            break
    else:
        clap_win_idx = energies.index(max_energy)

    # Localisation précise de l'échantillon maximal dans la fenêtre du clap
    start_s = max(0, (clap_win_idx - 2) * win_size)
    end_s = min(len(samples), (clap_win_idx + 3) * win_size)
    local_chunk = samples[start_s:end_s]
    if local_chunk:
        peak_offset = max(range(len(local_chunk)), key=lambda k: abs(local_chunk[k]))
        exact_sample = start_s + peak_offset
    else:
        exact_sample = clap_win_idx * win_size

    return start_offset_s + (exact_sample / sample_rate)


def extract_frame_thumbnail(video_path: Path, timestamp: float, output_path: Path, width: int = 380) -> bool:
    """Extrait une image précise à un timestamp donné pour l'affichage de l'aperçu Tkinter."""
    ts = max(0.0, timestamp)
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{ts:.4f}",
        "-i", str(video_path),
        "-vframes", "1",
        "-vf", f"scale={width}:-1",
        "-q:v", "2",
        str(output_path)
    ]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=10)
        return output_path.exists()
    except Exception:
        return False


# ==============================================================================
# MOTEUR DE RENDU 3D SIDE-BY-SIDE (SbS)
# ==============================================================================

class SbSPairItem:
    """Représente une paire de vidéos (Gauche et Droite) avec leurs calages."""
    def __init__(self, left_path: Path, right_path: Path, fps: float = 120.0):
        self.left_path = left_path
        self.right_path = right_path
        self.fps = fps
        self.clap_time_left: float = 0.0
        self.clap_time_right: float = 0.0
        self.sync_time_left: float = 0.0
        self.sync_time_right: float = 0.0
        self.audio_samples_left: list[float] = []
        self.audio_samples_right: list[float] = []
        self.loaded_duration_left: float = 0.0
        self.loaded_duration_right: float = 0.0
        self.eof_left: bool = False
        self.eof_right: bool = False
        self._duration_left: float = 0.0
        self._duration_right: float = 0.0
        self.analyzed: bool = False

        # Propriétés d'alignement optique (dx = x_R - x_L, dy = y_R - y_L)
        self.align_dx: int = 0
        self.align_dy: int = 0
        self.align_confidence: float = 0.0
        self.align_computed: bool = False
        self.align_crop_factor: float = 0.5
        self.calibrated: bool = False
        self.inspection_time: Optional[float] = None
        # Liste des intervalles de temps (t_start, t_end) en secondes (dans la vidéo résultante) à tronquer/exclure
        self.cut_intervals: list[tuple[float, float]] = []

    def get_duration_left(self) -> float:
        if self._duration_left <= 0:
            try:
                self._duration_left = get_video_duration(self.left_path)
            except Exception:
                self._duration_left = 3600.0
        return self._duration_left

    def get_duration_right(self) -> float:
        if self._duration_right <= 0:
            try:
                self._duration_right = get_video_duration(self.right_path)
            except Exception:
                self._duration_right = 3600.0
        return self._duration_right

    def get_montage_params(self, cut_at_clap: bool = False) -> tuple[float, float, float, float]:
        """
        Calcule les points de départ et durées pour le montage :
        - cut_at_clap = False (défaut) : commence au début commun synchronisé (préserve la vidéo avant le clap).
        - cut_at_clap = True : commence directement à l'instant du clap.
        Retourne (start_left, start_right, res_duration, clap_montage_time)
        """
        if cut_at_clap:
            start_left = max(0.0, self.sync_time_left)
            start_right = max(0.0, self.sync_time_right)
            clap_montage_time = 0.0
        else:
            offset_s = self.sync_time_left - self.sync_time_right
            if offset_s >= 0:
                start_left = offset_s
                start_right = 0.0
            else:
                start_left = 0.0
                start_right = abs(offset_s)
            clap_montage_time = min(self.sync_time_left, self.sync_time_right)

        dur_l = max(0.0, self.get_duration_left() - start_left)
        dur_r = max(0.0, self.get_duration_right() - start_right)
        res_duration = min(dur_l, dur_r)
        return start_left, start_right, res_duration, clap_montage_time

    def max_video_duration(self) -> float:
        return max(self.get_duration_left(), self.get_duration_right())

    def auto_sync(self) -> None:
        """Détecte les claps sonores dans les 10 premières secondes et initialise les points de synchro."""
        # 1. Extraction initiale limitée aux 10 premières secondes (ultra rapide)
        self.audio_samples_left = extract_audio_chunk(self.left_path, start_s=0.0, duration_s=10.0)
        self.loaded_duration_left = len(self.audio_samples_left) / 16000.0
        self.eof_left = (len(self.audio_samples_left) < int(10.0 * 16000 - 50))

        self.audio_samples_right = extract_audio_chunk(self.right_path, start_s=0.0, duration_s=10.0)
        self.loaded_duration_right = len(self.audio_samples_right) / 16000.0
        self.eof_right = (len(self.audio_samples_right) < int(10.0 * 16000 - 50))

        # 2. Détection du clap dans ces 10 premières secondes
        self.clap_time_left = detect_clap_time(self.audio_samples_left)
        self.clap_time_right = detect_clap_time(self.audio_samples_right)
        self.sync_time_left = self.clap_time_left
        self.sync_time_right = self.clap_time_right
        self.analyzed = True

    def auto_align(
        self,
        max_duration_s: float = 20.0,
        num_samples: int = 3,
        crop_factor: float = 0.5,
        at_timestamp: Optional[float] = None,
        crop_rect: Optional[tuple[float, float, float, float]] = None,
    ) -> tuple[int, int, float]:
        """
        Calcule automatiquement le décalage (dx, dy) par autocorrélation / corrélation de phase
        sur le rectangle zoomé (crop_rect) ou sur le centre des images.
        Si at_timestamp est fourni, analyse la scène choisie (ex: plan lointain).
        """
        crop_factor = max(0.1, min(1.0, float(crop_factor)))
        self.align_crop_factor = crop_factor
        try:
            w_l, h_l, _ = get_video_properties(self.left_path)
        except Exception:
            w_l, h_l = 3840, 2160

        dur_l = self.get_duration_left()
        dur_r = self.get_duration_right()
        offset_s = self.sync_time_left - self.sync_time_right

        sample_shifts: list[tuple[int, int, float]] = []

        if at_timestamp is not None and at_timestamp >= 0.0:
            # Échantillons centrés sur la scène d'inspection choisie par l'utilisateur (même avant le clap)
            t_center = min(dur_l - 0.2, max(0.0, at_timestamp))
            t_center_r = t_center - offset_s
            test_offsets = [0.0, -0.2, 0.2] if (t_center >= 0.3 and t_center_r >= 0.3) else [0.0]
            for dt in test_offsets:
                t_l = t_center + dt
                t_r = t_center + dt - offset_s
                if t_l < 0.0 or t_l > dur_l - 0.1 or t_r < 0.0 or t_r > dur_r - 0.1:
                    continue
                crop_l = extract_center_crop_raw(self.left_path, t_l, w_l, h_l, crop_factor=crop_factor, crop_rect=crop_rect)
                crop_r = extract_center_crop_raw(self.right_path, t_r, w_l, h_l, crop_factor=crop_factor, crop_rect=crop_rect)
                if crop_l is not None and crop_r is not None:
                    dx, dy, conf = compute_phase_correlation(crop_l, crop_r, max_offset=min(300, h_l // 4))
                    if conf > 0.05:
                        sample_shifts.append((dx, dy, conf))
        else:
            valid_dur = min(max_duration_s, dur_l, dur_r)
            start_t_l = self.sync_time_left
            start_t_r = self.sync_time_right
            timestamps = []
            if valid_dur > 3.0:
                step = min(5.0, max(1.5, (valid_dur - 1.5) / float(num_samples)))
                for i in range(num_samples):
                    t_offset = 1.0 + (i * step)
                    if t_offset < valid_dur:
                        timestamps.append(t_offset)
            else:
                timestamps = [0.5]

            for offset in timestamps:
                t_l = min(dur_l - 0.2, start_t_l + offset)
                t_r = min(dur_r - 0.2, start_t_r + offset)

                crop_l = extract_center_crop_raw(self.left_path, t_l, w_l, h_l, crop_factor=crop_factor, crop_rect=crop_rect)
                crop_r = extract_center_crop_raw(self.right_path, t_r, w_l, h_l, crop_factor=crop_factor, crop_rect=crop_rect)

                if crop_l is not None and crop_r is not None:
                    dx, dy, conf = compute_phase_correlation(crop_l, crop_r, max_offset=min(300, h_l // 4))
                    if conf > 0.05:
                        sample_shifts.append((dx, dy, conf))

        if sample_shifts and np is not None:
            med_dx = int(np.median([s[0] for s in sample_shifts]))
            med_dy = int(np.median([s[1] for s in sample_shifts]))
            avg_conf = float(np.mean([s[2] for s in sample_shifts]))
            self.align_dx = med_dx
            self.align_dy = med_dy
            self.align_confidence = avg_conf
            self.align_computed = True
            logging.info(f"Alignement optique calculé pour {self.left_path.name} (zone {int(crop_factor*100)}%) : dx={med_dx} px, dy={med_dy} px (conf={avg_conf:.3f})")
            return med_dx, med_dy, avg_conf

        # Secours via les vignettes de prévisualisation en cache si les fichiers vidéos directs sont inaccessibles
        thumb_l = CACHE_DIR / f"thumb_L_{self.left_path.stem}.jpg"
        thumb_r = CACHE_DIR / f"thumb_R_{self.right_path.stem}.jpg"
        if thumb_l.exists() and thumb_r.exists() and np is not None:
            try:
                im_l = Image.open(thumb_l).convert("L")
                im_r = Image.open(thumb_r).convert("L")
                w_th, h_th = im_l.size
                cw_th = max(20, int(w_th * crop_factor))
                ch_th = max(20, int(h_th * crop_factor))
                x0 = (w_th - cw_th) // 2
                y0 = (h_th - ch_th) // 2
                box = (x0, y0, x0 + cw_th, y0 + ch_th)
                arr_l = np.array(im_l.crop(box), dtype=np.float32)
                arr_r = np.array(im_r.crop(box), dtype=np.float32)
                dx_th, dy_th, conf = compute_phase_correlation(arr_l, arr_r, max_offset=min(60, h_th // 4))
                scale_x = w_l / float(w_th)
                scale_y = h_l / float(h_th)
                med_dx = int(round(dx_th * scale_x))
                med_dy = int(round(dy_th * scale_y))
                self.align_dx = med_dx
                self.align_dy = med_dy
                self.align_confidence = conf
                self.align_computed = True
                logging.info(f"Alignement optique (vignettes zone {int(crop_factor*100)}%) pour {self.left_path.name} : dx={med_dx} px, dy={med_dy} px")
                return med_dx, med_dy, conf
            except Exception as exc:
                logging.warning(f"Erreur alignement via vignettes: {exc}")

        self.align_dx = 0
        self.align_dy = 0
        self.align_confidence = 0.0
        self.align_computed = True
        return 0, 0, 0.0

    def load_next_chunk_left(self, chunk_s: float = 10.0) -> bool:
        """Extrait les 10 secondes suivantes pour la caméra gauche."""
        if self.eof_left:
            return False
        start_s = self.loaded_duration_left
        new_samples = extract_audio_chunk(self.left_path, start_s=start_s, duration_s=chunk_s)
        if not new_samples:
            self.eof_left = True
            return False
        self.audio_samples_left.extend(new_samples)
        self.loaded_duration_left += len(new_samples) / 16000.0
        if len(new_samples) < int(chunk_s * 16000 - 50):
            self.eof_left = True
        return True

    def load_next_chunk_right(self, chunk_s: float = 10.0) -> bool:
        """Extrait les 10 secondes suivantes pour la caméra droite."""
        if self.eof_right:
            return False
        start_s = self.loaded_duration_right
        new_samples = extract_audio_chunk(self.right_path, start_s=start_s, duration_s=chunk_s)
        if not new_samples:
            self.eof_right = True
            return False
        self.audio_samples_right.extend(new_samples)
        self.loaded_duration_right += len(new_samples) / 16000.0
        if len(new_samples) < int(chunk_s * 16000 - 50):
            self.eof_right = True
        return True

    def ensure_audio_loaded_up_to(self, target_time_s: float, camera: str = "both") -> bool:
        """
        Charge l'audio par blocs successifs de 10 secondes jusqu'à dépasser target_time_s.
        Garantit que l'extraction progressive ne s'active que si l'utilisateur avance dans le temps.
        """
        loaded_any = False
        if camera in ("left", "both"):
            while self.loaded_duration_left < target_time_s and not self.eof_left:
                if not self.load_next_chunk_left(10.0):
                    break
                loaded_any = True

        if camera in ("right", "both"):
            while self.loaded_duration_right < target_time_s and not self.eof_right:
                if not self.load_next_chunk_right(10.0):
                    break
                loaded_any = True

        return loaded_any

    @property
    def offset_frames(self) -> int:
        """Décalage relatif en nombre de frames (Gauche - Droite)."""
        diff_s = self.sync_time_left - self.sync_time_right
        return int(round(diff_s * self.fps))


def _encode_sbs_segment(
    pair: SbSPairItem,
    seg_output_path: Path,
    start_left_abs: float,
    start_right_abs: float,
    seg_duration: float,
    w_l: int,
    h_l: int,
    c_props: dict[str, str],
    is_full_sbs: bool,
    underwater_filter: bool,
    eco_mode: bool,
    target_bitrate: int,
    align_optique: bool = True,
    progress_callback: Optional[Callable[[float], None]] = None,
    set_process_callback: Optional[Callable[[subprocess.Popen], None]] = None,
) -> Path:
    """
    Encode un segment temporel unique [start_left_abs, start_left_abs + seg_duration] (et idem à droite)
    en sautant directement au timestamp cible via -ss avant -i (aucun décodage ni encodage des parties tronquées).
    """
    fps = pair.fps
    cmd = ["ffmpeg", "-y", "-progress", "-"]
    if eco_mode:
        cmd.extend(["-threads", "4", "-filter_threads", "4"])

    # Seek précis et rapide en amont de chaque entrée (-ss avant -i)
    cmd.extend(["-ss", f"{max(0.0, start_left_abs):.4f}", "-i", str(pair.left_path)])
    cmd.extend(["-ss", f"{max(0.0, start_right_abs):.4f}", "-i", str(pair.right_path)])

    filter_parts = []
    filter_parts.append("[0:v]setpts=PTS-STARTPTS[v0_trimmed]")
    filter_parts.append("[1:v]setpts=PTS-STARTPTS[v1_trimmed]")

    if align_optique and (pair.align_dx != 0 or pair.align_dy != 0):
        dx = pair.align_dx
        dy = pair.align_dy
        if abs(dx) > w_l // 4 or abs(dy) > h_l // 4:
            logging.warning(f"Décalage optique hors norme ({dx}, {dy}) ignoré.")
            dx, dy = 0, 0

        w_crop = ((w_l - abs(dx)) // 2) * 2
        h_crop = ((h_l - abs(dy)) // 2) * 2
        xl = max(0, -dx)
        yl = max(0, -dy)
        xr = max(0, dx)
        yr = max(0, dy)

        filter_parts.append(f"[v0_trimmed]crop={w_crop}:{h_crop}:{xl}:{yl}[v0_cropped]")
        filter_parts.append(f"[v1_trimmed]crop={w_crop}:{h_crop}:{xr}:{yr}[v1_cropped]")
        v0_base = "v0_cropped"
        v1_base = "v1_cropped"
    else:
        v0_base = "v0_trimmed"
        v1_base = "v1_trimmed"

    if underwater_filter:
        uw_filter = "colorchannelmixer=rr=1:rg=0:rb=0.3:bb=0.8,eq=contrast=1.15:saturation=1.15:brightness=0.1"
        filter_parts.append(f"[{v0_base}]{uw_filter}[v0_proc]")
        filter_parts.append(f"[{v1_base}]{uw_filter}[v1_proc]")
        v0_label = "v0_proc"
        v1_label = "v1_proc"
    else:
        v0_label = v0_base
        v1_label = v1_base

    if is_full_sbs:
        filter_parts.append(f"[{v0_label}]scale={w_l}:{h_l}[v0_scaled]")
        filter_parts.append(f"[{v1_label}]scale={w_l}:{h_l}[v1_scaled]")
        filter_parts.append(f"[v0_scaled][v1_scaled]hstack=inputs=2,format=yuv420p[vout]")
    else:
        half_w = w_l // 2
        filter_parts.append(f"[{v0_label}]scale={half_w}:{h_l}[v0_scaled]")
        filter_parts.append(f"[{v1_label}]scale={half_w}:{h_l}[v1_scaled]")
        filter_parts.append(f"[v0_scaled][v1_scaled]hstack=inputs=2,format=yuv420p[vout]")

    filter_parts.append("[0:a]asetpts=PTS-STARTPTS,pan=mono|c0=c0[a0]")
    filter_parts.append("[1:a]asetpts=PTS-STARTPTS,pan=mono|c0=c0[a1]")
    filter_parts.append("[a0][a1]join=inputs=2:channel_layout=stereo:map=0.0-FL|1.0-FR[aout]")

    cmd.extend(["-filter_complex", ";".join(filter_parts)])
    cmd.extend(["-map", "[vout]", "-map", "[aout]"])
    cmd.extend(["-fps_mode", "cfr", "-r", str(fps)])

    if sys.platform == "darwin":
        cmd.extend(["-c:v", "hevc_videotoolbox", "-b:v", str(target_bitrate)])
    elif sys.platform.startswith("linux"):
        cmd.extend(["-c:v", "hevc_vaapi", "-b:v", str(target_bitrate)])
    else:
        cmd.extend(["-c:v", "libx265", "-preset", "fast", "-b:v", str(target_bitrate)])

    cmd.extend(["-tag:v", "hvc1", "-video_track_timescale", "90000"])

    if c_props.get("color_primaries") and c_props["color_primaries"] != "unknown":
        cmd.extend(["-color_primaries", c_props["color_primaries"]])
    if c_props.get("color_transfer") and c_props["color_transfer"] != "unknown":
        cmd.extend(["-color_trc", c_props["color_transfer"]])
    if c_props.get("color_space") and c_props["color_space"] != "unknown":
        cmd.extend(["-colorspace", c_props["color_space"]])
    if c_props.get("color_range") and c_props["color_range"] != "unknown":
        cmd.extend(["-color_range", "pc" if c_props["color_range"] == "pc" else "tv"])

    cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ar", "48000"])
    cmd.extend(["-t", f"{max(0.1, seg_duration):.4f}"])
    cmd.extend(["-shortest", str(seg_output_path)])

    estimated_duration = max(0.5, seg_duration)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    if set_process_callback:
        set_process_callback(proc)

    tail_logs: list[str] = []
    for line in proc.stdout:
        line = line.strip()
        if line and not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time", "dup_frames=", "drop_frames=", "speed=", "progress=")):
            tail_logs.append(line)
            if len(tail_logs) > 8:
                tail_logs.pop(0)
        if line.startswith("out_time_us="):
            try:
                time_us = float(line.split("=")[1])
                curr_s = time_us / 1_000_000.0
                pct = min(99.0, (curr_s / estimated_duration) * 100.0)
                if progress_callback:
                    progress_callback(pct)
            except Exception:
                pass

    proc.wait()
    if proc.returncode != 0:
        detail = ("\n" + "\n".join(tail_logs[-5:])) if tail_logs else ""
        raise RuntimeError(f"Erreur d'encodage FFmpeg (code {proc.returncode}) pour {pair.left_path.name}{detail}")

    if progress_callback:
        progress_callback(100.0)
    return seg_output_path


def inject_mp4_st3d_metadata(mp4_path: Path, stereo_mode: int = 2) -> bool:
    """
    Injecte l'atome ISOBMFF Stereoscopic 3D Video Box ('st3d', 13 octets) directement dans
    l'entrée vidéo (hvc1/hev1/avc1) de l'atome 'moov' du fichier MP4 (sans charger 'mdat' en mémoire).
    Permet à YouTube et aux casques VR de reconnaître nativement le fichier .mp4 comme une vidéo 3D :
      - stereo_mode = 2 : Côte-à-Côte (Left-Right / Side-by-Side)
      - stereo_mode = 1 : Dessus-Dessous (Top-Bottom / Over-Under)
    """
    if not mp4_path.exists():
        return False
    st3d_box = struct.pack(">I4sBBBBB", 13, b"st3d", 0, 0, 0, 0, int(stereo_mode) & 0xFF)
    container_boxes = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
    sample_entries = {b"hvc1", b"hev1", b"avc1", b"vp09", b"av01", b"mp4v"}

    def _patch_moov_tree(buf: bytes, offset: int, end: int) -> tuple[bytes, bool]:
        out = bytearray()
        pos = offset
        changed = False
        while pos + 8 <= end:
            size = struct.unpack(">I", buf[pos:pos + 4])[0]
            btype = buf[pos + 4:pos + 8]
            hdr_len = 8
            if size == 1:
                if pos + 16 > end:
                    out.extend(buf[pos:end])
                    break
                size = struct.unpack(">Q", buf[pos + 8:pos + 16])[0]
                hdr_len = 16
            elif size == 0:
                size = end - pos
            box_end = pos + size
            if box_end > end or size < hdr_len:
                out.extend(buf[pos:end])
                break

            if btype in container_boxes:
                child_bytes, c_changed = _patch_moov_tree(buf, pos + hdr_len, box_end)
                if c_changed:
                    changed = True
                    out.extend(struct.pack(">I", hdr_len + len(child_bytes)) + btype + child_bytes)
                else:
                    out.extend(buf[pos:box_end])
            elif btype == b"stsd":
                if pos + hdr_len + 8 <= box_end:
                    prefix = buf[pos + hdr_len:pos + hdr_len + 8]
                    child_bytes, c_changed = _patch_moov_tree(buf, pos + hdr_len + 8, box_end)
                    if c_changed:
                        changed = True
                        out.extend(struct.pack(">I", hdr_len + 8 + len(child_bytes)) + btype + prefix + child_bytes)
                    else:
                        out.extend(buf[pos:box_end])
                else:
                    out.extend(buf[pos:box_end])
            elif btype in sample_entries:
                fixed_end = pos + hdr_len + 78
                if fixed_end <= box_end and b"st3d" not in buf[fixed_end:box_end]:
                    changed = True
                    new_payload = buf[pos + hdr_len:box_end] + st3d_box
                    out.extend(struct.pack(">I", hdr_len + len(new_payload)) + btype + new_payload)
                else:
                    out.extend(buf[pos:box_end])
            else:
                out.extend(buf[pos:box_end])
            pos = box_end
        return bytes(out), changed

    try:
        file_size = mp4_path.stat().st_size
        with open(mp4_path, "r+b") as fp:
            pos = 0
            moov_offset = -1
            moov_size = 0
            mdat_offset = -1
            while pos + 8 <= file_size:
                fp.seek(pos)
                hdr = fp.read(16)
                if len(hdr) < 8:
                    break
                sz = struct.unpack(">I", hdr[:4])[0]
                btype = hdr[4:8]
                if sz == 1:
                    if len(hdr) < 16:
                        break
                    sz = struct.unpack(">Q", hdr[8:16])[0]
                elif sz == 0:
                    sz = file_size - pos
                if sz < 8:
                    break
                if btype == b"mdat":
                    mdat_offset = pos
                elif btype == b"moov":
                    moov_offset = pos
                    moov_size = sz
                pos += sz

            if moov_offset < 0 or moov_size <= 8:
                return False
            # Dans les MP4 générés par FFmpeg sans +faststart, 'moov' est situé après 'mdat' :
            # on peut donc réécrire uniquement 'moov' à la fin du fichier en quelques millisecondes.
            if mdat_offset >= 0 and moov_offset > mdat_offset:
                fp.seek(moov_offset)
                moov_bytes = fp.read(moov_size)
                new_moov, changed = _patch_moov_tree(moov_bytes, 0, len(moov_bytes))
                if changed:
                    fp.seek(moov_offset)
                    fp.write(new_moov)
                    fp.truncate()
                    return True
        return False
    except Exception as exc:
        logging.warning(f"Impossible d'injecter la métadonnée st3d dans {mp4_path}: {exc}")
        return False


def render_sbs_pair(
    pair: SbSPairItem,
    output_path: Path,
    is_full_sbs: bool,
    cut_at_clap: bool,
    underwater_filter: bool,
    eco_mode: bool,
    target_bitrate: int,
    align_optique: bool = True,
    sample_duration: Optional[float] = None,
    youtube_3d_meta: bool = False,
    progress_callback: Optional[Callable[[float], None]] = None,
    set_process_callback: Optional[Callable[[subprocess.Popen], None]] = None,
) -> Path:
    """
    Rend une paire de vidéos Gauche + Droite en vidéo stéréoscopique Side-by-Side (SbS).
    - Mixage audio : Gauche (mono) -> Canal Gauche, Droite (mono) -> Canal Droit.
    - Synchronisation précise selon sync_time_left et sync_time_right.
    - Réalignement optique horizontal/vertical et rognage automatique des bords non superposés.
    - Troncature directe des intervalles exclus (pair.cut_intervals) avant encodage :
      seuls les segments conservés sont décodés/encodés, puis assemblés sans perte (-c copy).
    - Maintien rigoureux du framerate natif (120 fps).
    - Limitation possible à un échantillon de test (ex: 10 ou 20 premières secondes conservées).
    """
    start_left, start_right, res_dur, _ = pair.get_montage_params(cut_at_clap=cut_at_clap)
    w_l, h_l, _ = get_video_properties(pair.left_path)
    c_props = get_color_properties(pair.left_path)

    dur_l = max(0.1, get_video_duration(pair.left_path) - start_left)
    dur_r = max(0.1, get_video_duration(pair.right_path) - start_right)
    full_res_dur = max(0.5, res_dur if res_dur > 0 else min(dur_l, dur_r))

    kept_segments = compute_kept_segments(getattr(pair, "cut_intervals", []) or [], full_res_dur)
    if not kept_segments:
        raise RuntimeError(
            f"Tous les intervalles de la vidéo ({pair.left_path.name}) ont été tronqués : "
            f"il ne reste aucune seconde à encoder."
        )

    # Si mode échantillon actif, on ne garde que les premières `sample_duration` secondes conservées
    if sample_duration is not None and sample_duration > 0:
        sampled: list[tuple[float, float]] = []
        rem = float(sample_duration)
        for s_seg, e_seg in kept_segments:
            seg_len = e_seg - s_seg
            if seg_len <= rem + 1e-4:
                sampled.append((s_seg, e_seg))
                rem -= seg_len
            else:
                sampled.append((s_seg, s_seg + rem))
                rem = 0.0
            if rem <= 1e-3:
                break
        kept_segments = sampled

    total_kept_dur = max(0.5, sum(e - s for s, e in kept_segments))

    # Cas 1 : un seul segment continu conservé -> encodage direct vers output_path
    if len(kept_segments) == 1:
        s_seg, e_seg = kept_segments[0]
        res_p = _encode_sbs_segment(
            pair=pair,
            seg_output_path=output_path,
            start_left_abs=start_left + s_seg,
            start_right_abs=start_right + s_seg,
            seg_duration=e_seg - s_seg,
            w_l=w_l,
            h_l=h_l,
            c_props=c_props,
            is_full_sbs=is_full_sbs,
            underwater_filter=underwater_filter,
            eco_mode=eco_mode,
            target_bitrate=target_bitrate,
            align_optique=align_optique,
            progress_callback=progress_callback,
            set_process_callback=set_process_callback,
        )
        if youtube_3d_meta:
            inject_mp4_st3d_metadata(res_p, stereo_mode=2)
        return res_p

    # Cas 2 : plusieurs segments conservés (suite à un ou plusieurs intervalles tronqués au milieu)
    # -> on encode uniquement chaque segment conservé puis on les concatène sans perte (-c copy)
    temp_segments: list[Path] = []
    cumul_dur = 0.0
    try:
        for idx, (s_seg, e_seg) in enumerate(kept_segments):
            seg_dur = e_seg - s_seg
            tmp_path = output_path.parent / f".tmp_seg_{output_path.stem}_{idx+1:03d}.mp4"
            temp_segments.append(tmp_path)

            def on_sub_progress(sub_pct: float, base_d=cumul_dur, cur_d=seg_dur):
                if progress_callback:
                    done_d = base_d + (max(0.0, min(100.0, sub_pct)) / 100.0) * cur_d
                    overall_pct = min(99.0, (done_d / total_kept_dur) * 100.0)
                    progress_callback(overall_pct)

            _encode_sbs_segment(
                pair=pair,
                seg_output_path=tmp_path,
                start_left_abs=start_left + s_seg,
                start_right_abs=start_right + s_seg,
                seg_duration=seg_dur,
                w_l=w_l,
                h_l=h_l,
                c_props=c_props,
                is_full_sbs=is_full_sbs,
                underwater_filter=underwater_filter,
                eco_mode=eco_mode,
                target_bitrate=target_bitrate,
                align_optique=align_optique,
                progress_callback=on_sub_progress,
                set_process_callback=set_process_callback,
            )
            cumul_dur += seg_dur

        concat_sbs_segments(temp_segments, output_path, youtube_3d_meta=youtube_3d_meta)
    finally:
        for tmp_p in temp_segments:
            if tmp_p.exists():
                tmp_p.unlink(missing_ok=True)

    if progress_callback:
        progress_callback(100.0)

    return output_path


def concat_sbs_segments(
    segment_paths: list[Path],
    final_output: Path,
    youtube_3d_meta: bool = False,
) -> Path:
    """Concatène sans perte tous les segments SbS en un seul fichier final."""
    if len(segment_paths) == 1:
        shutil.copy2(str(segment_paths[0]), str(final_output))
        if youtube_3d_meta:
            inject_mp4_st3d_metadata(final_output, stereo_mode=2)
        return final_output

    list_file = final_output.parent / "concat_sbs_list.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for p in segment_paths:
            escaped = str(p.resolve()).replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(list_file),
        "-c", "copy",
        str(final_output)
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        if list_file.exists():
            list_file.unlink(missing_ok=True)

    if youtube_3d_meta:
        inject_mp4_st3d_metadata(final_output, stereo_mode=2)

    return final_output


# ==============================================================================
# INTERFACE GRAPHIQUE (TKINTER)
# ==============================================================================

class CopySettingsDialog(tk.Toplevel):
    """
    Dialogue modal permettant de dupliquer les réglages d'une paire
    (alignement optique 2D, décalage audio relatif, instant d'inspection 3D)
    vers d'autres paires du projet (toutes, suivantes, ou sélection personnalisée).
    """
    def __init__(self, parent: "Monteur3DApp", source_idx: int):
        super().__init__(parent.root)
        self.app = parent
        self.source_idx = source_idx
        self.source_pair = parent.pairs[source_idx]

        self.title(f"📋 Copier les réglages — Paire #{source_idx + 1}")
        self.transient(parent.root)
        self.resizable(True, True)

        # Variables de sélection des paramètres
        self.copy_optical_var = tk.BooleanVar(value=True)
        self.copy_offset_var = tk.BooleanVar(value=False)
        self.copy_insp_var = tk.BooleanVar(value=False)

        # Mode de sélection des cibles : "all", "following", "custom"
        self.target_mode_var = tk.StringVar(value="all")

        # Variables pour chaque paire cible
        self.target_vars: dict[int, tk.BooleanVar] = {}
        for idx in range(len(parent.pairs)):
            if idx != source_idx:
                self.target_vars[idx] = tk.BooleanVar(value=True)

        self._build_ui()

        # Calcul robuste de la position et dimensions garanties 100% sur l'écran visible
        self.update_idletasks()
        try:
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()

            diag_w = min(620, max(520, sw - 80))
            diag_h = min(560, max(460, sh - 100))
            self.minsize(500, 420)

            # Tenter de centrer sur la fenêtre parente
            pw = parent.root.winfo_width()
            ph = parent.root.winfo_height()
            px = parent.root.winfo_x()
            py = parent.root.winfo_y()

            target_x = px + (pw - diag_w) // 2
            target_y = py + (ph - diag_h) // 2

            # Clamp strict pour TOUJOURS rester dans l'écran visible
            x = max(30, min(target_x, sw - diag_w - 30))
            y = max(40, min(target_y, sh - diag_h - 50))

            # Si le parent est hors limites (multi-écran ou espace décalé), forcer le centrage écran
            if x < 30 or x > sw - diag_w or y < 40 or y > sh - diag_h:
                x = max(30, (sw - diag_w) // 2)
                y = max(40, (sh - diag_h) // 2)

            self.geometry(f"{diag_w}x{diag_h}+{x}+{y}")
        except Exception:
            self.geometry(f"600x560+100+100")

        # Mise au premier plan et focus
        self.deiconify()
        self.lift()
        self.focus_force()
        try:
            self.grab_set()
        except Exception:
            pass

        self.protocol("WM_DELETE_WINDOW", self.destroy)

    def _build_ui(self) -> None:
        main_pad = ttk.Frame(self, padding="14")
        main_pad.pack(fill="both", expand=True)

        # 1. En-tête informatif avec détails de la source
        header_frame = ttk.Frame(main_pad)
        header_frame.pack(fill="x", pady=(0, 10))

        ttk.Label(
            header_frame,
            text="📋 Duplication des réglages de calibration",
            font=("Helvetica", 13, "bold"),
            foreground="#0369a1"
        ).pack(anchor="w")

        src_desc = (
            f"Source : Paire #{self.source_idx + 1} — "
            f"G: {self.source_pair.left_path.name}  |  D: {self.source_pair.right_path.name}"
        )
        ttk.Label(
            header_frame,
            text=src_desc,
            font=("Helvetica", 10, "italic"),
            foreground="#475569"
        ).pack(anchor="w", pady=(2, 0))

        # 2. Section Paramètres à copier
        params_box = ttk.LabelFrame(main_pad, text=" 1. Paramètres à copier ", padding="10")
        params_box.pack(fill="x", pady=(0, 10))

        # Alignement Optique
        dx = self.source_pair.align_dx
        dy = self.source_pair.align_dy
        opt_text = f"Alignement Optique 2D :  ΔX = {dx:+d} px,  ΔY = {dy:+d} px"
        if self.source_pair.align_confidence > 0:
            opt_text += f" (confiance {self.source_pair.align_confidence*100:.0f}%)"
        
        opt_cb = ttk.Checkbutton(
            params_box,
            text=opt_text,
            variable=self.copy_optical_var,
            command=self._update_summary_label
        )
        opt_cb.pack(anchor="w", pady=(2, 1))
        ttk.Label(
            params_box,
            text="   ↪ Recommandé : compense l'écart d'alignement physique entre les 2 caméras du rig 3D.",
            font=("Helvetica", 8),
            foreground="#64748b"
        ).pack(anchor="w", pady=(0, 6))

        # Décalage temporel relatif
        diff_s = self.source_pair.sync_time_left - self.source_pair.sync_time_right
        offset_frames = self.source_pair.offset_frames
        sync_text = f"Décalage Temporel Audio relatif :  ΔT = {diff_s:+.3f}s ({offset_frames:+d} images à {self.source_pair.fps:.0f} FPS)"
        sync_cb = ttk.Checkbutton(
            params_box,
            text=sync_text,
            variable=self.copy_offset_var,
            command=self._update_summary_label
        )
        sync_cb.pack(anchor="w", pady=(2, 1))
        ttk.Label(
            params_box,
            text="   ↪ Conserve le même décalage temporel (G - D) en adaptant la synchro de la caméra droite.",
            font=("Helvetica", 8),
            foreground="#64748b"
        ).pack(anchor="w", pady=(0, 6))

        # Instant d'inspection 3D
        insp_t = getattr(self.source_pair, "inspection_time", None)
        if insp_t is None or insp_t < 0:
            insp_t = 0.0
        insp_text = f"Instant de visualisation 3D :  t = {insp_t:.2f}s"
        insp_cb = ttk.Checkbutton(
            params_box,
            text=insp_text,
            variable=self.copy_insp_var,
            command=self._update_summary_label
        )
        insp_cb.pack(anchor="w", pady=(2, 1))
        ttk.Label(
            params_box,
            text="   ↪ Repositionne le curseur temporel d'inspection au même instant dans les vidéos.",
            font=("Helvetica", 8),
            foreground="#64748b"
        ).pack(anchor="w", pady=(0, 2))

        # 3. Section Paires Cibles
        targets_box = ttk.LabelFrame(main_pad, text=" 2. Paires cibles ", padding="10")
        targets_box.pack(fill="both", expand=True, pady=(0, 10))

        total_others = len(self.app.pairs) - 1
        following_count = len(self.app.pairs) - (self.source_idx + 1)

        radio_frame = ttk.Frame(targets_box)
        radio_frame.pack(fill="x", pady=(0, 6))

        ttk.Radiobutton(
            radio_frame,
            text=f"Toutes les autres paires du projet ({total_others} paire{'s' if total_others > 1 else ''})",
            variable=self.target_mode_var,
            value="all",
            command=self._on_target_mode_changed
        ).pack(anchor="w", pady=2)

        if following_count > 0:
            following_txt = f"Toutes les paires suivantes uniquement (paires #{self.source_idx + 2} à #{len(self.app.pairs)} — {following_count} paire{'s' if following_count > 1 else ''})"
            ttk.Radiobutton(
                radio_frame,
                text=following_txt,
                variable=self.target_mode_var,
                value="following",
                command=self._on_target_mode_changed
            ).pack(anchor="w", pady=2)

        ttk.Radiobutton(
            radio_frame,
            text="Sélection personnalisée par case à cocher :",
            variable=self.target_mode_var,
            value="custom",
            command=self._on_target_mode_changed
        ).pack(anchor="w", pady=2)

        # Outils pour la sélection personnalisée
        custom_tools = ttk.Frame(targets_box)
        custom_tools.pack(fill="x", pady=(2, 4))
        ttk.Button(custom_tools, text="Tout cocher", width=12, command=self._select_all_targets).pack(side="left", padx=(0, 4))
        ttk.Button(custom_tools, text="Tout décocher", width=12, command=self._deselect_all_targets).pack(side="left")

        # Liste déroulante des paires cibles avec Canvas + Scrollbar
        list_container = ttk.Frame(targets_box, relief="groove", borderwidth=1)
        list_container.pack(fill="both", expand=True, pady=(2, 0))

        canvas = tk.Canvas(list_container, height=130, highlightthickness=0, bg="#ffffff")
        scrollbar = ttk.Scrollbar(list_container, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)

        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas_window = canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")

        def _on_canvas_configure(event):
            canvas.itemconfig(canvas_window, width=event.width)
        canvas.bind("<Configure>", _on_canvas_configure)

        def _on_mousewheel(event):
            if sys.platform == "darwin":
                canvas.yview_scroll(int(-1 * event.delta), "units")
            else:
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        canvas.bind("<MouseWheel>", _on_mousewheel)
        scrollable_frame.bind("<MouseWheel>", _on_mousewheel)

        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # Remplir les paires cibles
        for idx, pair in enumerate(self.app.pairs):
            if idx == self.source_idx:
                continue
            row_frame = ttk.Frame(scrollable_frame, padding=(6, 3))
            row_frame.pack(fill="x")

            dx_str = f"X:{pair.align_dx:+d} Y:{pair.align_dy:+d}" if (pair.align_dx != 0 or pair.align_dy != 0) else "X:0 Y:0"
            stat_str = "💾 Calibré" if getattr(pair, "calibrated", False) else "Auto"
            label_text = f"Paire #{idx + 1:02d} : {pair.left_path.name} / {pair.right_path.name}  [{dx_str} | {stat_str}]"

            cb = ttk.Checkbutton(
                row_frame,
                text=label_text,
                variable=self.target_vars[idx],
                command=self._on_target_checkbox_toggled
            )
            cb.pack(side="left", anchor="w")

        # 4. Barre récapitulative et boutons d'action
        bottom_frame = ttk.Frame(main_pad)
        bottom_frame.pack(fill="x", pady=(10, 0))

        self.summary_label = ttk.Label(
            bottom_frame,
            text="",
            font=("Helvetica", 9, "bold"),
            foreground="#0284c7"
        )
        self.summary_label.pack(side="left", anchor="w")

        btn_box = ttk.Frame(bottom_frame)
        btn_box.pack(side="right")

        ttk.Button(btn_box, text="Annuler", command=self.destroy).pack(side="left", padx=4)
        self.apply_btn = ttk.Button(
            btn_box,
            text="📋 Appliquer la copie",
            command=self._apply_copy
        )
        self.apply_btn.pack(side="left", padx=4)

        self._update_summary_label()

    def _on_target_mode_changed(self) -> None:
        mode = self.target_mode_var.get()
        if mode == "all":
            for var in self.target_vars.values():
                var.set(True)
        elif mode == "following":
            for idx, var in self.target_vars.items():
                var.set(idx > self.source_idx)
        self._update_summary_label()

    def _on_target_checkbox_toggled(self) -> None:
        self.target_mode_var.set("custom")
        self._update_summary_label()

    def _select_all_targets(self) -> None:
        self.target_mode_var.set("custom")
        for var in self.target_vars.values():
            var.set(True)
        self._update_summary_label()

    def _deselect_all_targets(self) -> None:
        self.target_mode_var.set("custom")
        for var in self.target_vars.values():
            var.set(False)
        self._update_summary_label()

    def _get_selected_target_indices(self) -> list[int]:
        mode = self.target_mode_var.get()
        if mode == "all":
            return [idx for idx in range(len(self.app.pairs)) if idx != self.source_idx]
        elif mode == "following":
            return [idx for idx in range(self.source_idx + 1, len(self.app.pairs))]
        else:
            return [idx for idx, var in self.target_vars.items() if var.get()]

    def _update_summary_label(self) -> None:
        targets = self._get_selected_target_indices()
        nb = len(targets)
        params_count = sum([
            1 if self.copy_optical_var.get() else 0,
            1 if self.copy_offset_var.get() else 0,
            1 if self.copy_insp_var.get() else 0
        ])
        if nb == 0:
            self.summary_label.config(text="⚠️ Aucune paire cible sélectionnée", foreground="#dc2626")
            self.apply_btn.config(text="📋 Appliquer la copie (0 paire)")
        elif params_count == 0:
            self.summary_label.config(text="⚠️ Cochez au moins un paramètre à copier", foreground="#dc2626")
            self.apply_btn.config(text="📋 Appliquer la copie")
        else:
            self.summary_label.config(
                text=f"✓ Prêt : {params_count} paramètre(s) vers {nb} paire(s)",
                foreground="#16a34a"
            )
            self.apply_btn.config(text=f"📋 Appliquer la copie ({nb} paire{'s' if nb > 1 else ''})")

    def _apply_copy(self) -> None:
        targets = self._get_selected_target_indices()
        if not targets:
            messagebox.showwarning(
                "Aucune paire cible",
                "Veuillez sélectionner au moins une paire cible à laquelle appliquer les réglages.",
                parent=self
            )
            return

        copy_optical = self.copy_optical_var.get()
        copy_offset = self.copy_offset_var.get()
        copy_insp = self.copy_insp_var.get()

        if not (copy_optical or copy_offset or copy_insp):
            messagebox.showwarning(
                "Aucun paramètre sélectionné",
                "Veuillez cocher au moins un paramètre à copier (Alignement optique, Décalage audio, ou Instant d'inspection).",
                parent=self
            )
            return

        dx = self.source_pair.align_dx
        dy = self.source_pair.align_dy
        conf = self.source_pair.align_confidence
        offset_s = self.source_pair.sync_time_left - self.source_pair.sync_time_right
        insp_t = getattr(self.source_pair, "inspection_time", None)
        if insp_t is None or insp_t < 0:
            insp_t = 0.0

        for t_idx in targets:
            dst = self.app.pairs[t_idx]
            if copy_optical:
                dst.align_dx = dx
                dst.align_dy = dy
                dst.align_confidence = conf
                dst.align_computed = True
                dst.calibrated = True
            if copy_offset:
                dst.sync_time_right = max(0.0, dst.sync_time_left - offset_s)
                dst.clap_time_right = dst.sync_time_right
                dst.calibrated = True
            if copy_insp:
                dst.inspection_time = min(dst.max_video_duration(), max(0.0, float(insp_t)))

        # Actualiser l'interface principale
        self.app._refresh_tree_display()
        self.app._update_calib_summary()
        self.app._update_offset_labels()
        self.app._update_optical_labels()
        if hasattr(self.app, "_update_inspection_label"):
            self.app._update_inspection_label()

        # Sauvegarder immédiatement dans les fichiers calibrations_3d.json
        saved_paths = self.app._perform_save_calibrations()

        # Message de confirmation
        summary_parts = []
        if copy_optical:
            summary_parts.append(f"• Alignement Optique 2D (X:{dx:+d}, Y:{dy:+d} px)")
        if copy_offset:
            summary_parts.append(f"• Décalage Audio relatif (ΔT={offset_s:+.3f}s / {self.source_pair.offset_frames:+d} frames)")
        if copy_insp:
            summary_parts.append(f"• Instant d'inspection 3D ({insp_t:.2f}s)")
        nl = chr(10)
        details_str = nl.join(summary_parts)
        paths_str = (nl + "• ").join(str(p) for p in saved_paths)
        paths_info = f"{nl}{nl}Sauvegardé automatiquement dans :{nl}• {paths_str}" if saved_paths else ""
        self.app.status_var.set(f"✓ Réglages copiés avec succès sur {len(targets)} paire(s) et sauvegardés.")

        self.destroy()

        msg = f"Les réglages de la paire #{self.source_idx+1} ont été appliqués à {len(targets)} paire(s) :{nl}{nl}{details_str}{paths_info}"
        messagebox.showinfo("Réglages copiés avec succès", msg)


class Monteur3DApp:
    def __init__(self, root: tk.Tk, initial_left: Optional[str] = None, initial_right: Optional[str] = None, auto_load: bool = False):
        self.root = root
        self.root.title("Monteur 3D Side-by-Side (SbS) - 120 FPS")
        self.root.geometry("960x920")
        self.root.minsize(900, 680)
        self.root.resizable(True, True)

        self.settings = load_settings()
        self.pairs: list[SbSPairItem] = []
        self.current_pair_idx: int = -1
        self.current_ffmpeg_process: Optional[subprocess.Popen] = None
        self.is_paused: bool = False

        # Temps dans le montage résultant (pour la Zone 3)
        self.resulting_time: float = 0.0
        self.jump_time_var = tk.StringVar(value="0.00")
        self.cut_start_var = tk.StringVar(value="00:00.00")
        self.cut_end_var = tk.StringVar(value="")
        self._updating_slider: bool = False

        # Variables de configuration
        self.crop_percent_var = tk.IntVar(value=int(self.settings.get("crop_percent", 50)))
        self.show_anaglyph_var = tk.BooleanVar(value=self.settings.get("show_anaglyph", True))
        self.anaglyph_mode_var = tk.StringVar(value=self.settings.get("anaglyph_mode", "red_green"))
        self.anaglyph_zoom_var = tk.StringVar(value=self.settings.get("anaglyph_zoom", "fit"))
        self.full_sbs_var = tk.BooleanVar(value=(self.settings.get("format", "full_sbs") == "full_sbs"))
        self.format_var = tk.StringVar(value=self.settings.get("format", "full_sbs"))
        self.bitrate_var = tk.StringVar(value=str(self.settings.get("bitrate_mbps", 60)))
        self.fps_var = tk.StringVar(value="120")
        self.keep_pre_clap_var = tk.BooleanVar(value=self.settings.get("keep_pre_clap", True))
        self.cut_at_clap_var = tk.BooleanVar(value=not self.keep_pre_clap_var.get())
        self.underwater_var = tk.BooleanVar(value=self.settings.get("underwater", False))
        self.eco_var = tk.BooleanVar(value=self.settings.get("eco", False))
        self.align_optique_var = tk.BooleanVar(value=self.settings.get("align_optique", True))
        self.youtube_3d_meta_var = tk.BooleanVar(value=self.settings.get("youtube_3d_meta", False))
        self.test_sample_var = tk.BooleanVar(value=False)
        self.sample_duration_var = tk.StringVar(value=str(self.settings.get("sample_duration_s", 10)))
        self.concat_var = tk.BooleanVar(value=False)
        self.real_stereo_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="Prêt. Choisissez vos sources vidéo pour commencer.")

        # Audio et aperçus
        self.waveform_zoom: float = 240.0  # px par seconde
        self._drag_start_x_l: int = 0
        self._drag_start_x_r: int = 0
        self._thumb_timer_l = None
        self._thumb_timer_r = None
        self._anaglyph_timer = None
        self._save_calib_timer = None
        self._loaded_project_calibs: dict[str, dict] = {}

        # Caches d'images et rectangle de zoom interactif (x0, y0, x1, y1 normalisés dans [0.0, 1.0])
        self._crop_img_l: Optional[Image.Image] = None
        self._crop_img_r: Optional[Image.Image] = None
        self._anaglyph_frame_cache_key: Optional[tuple] = None
        self._anaglyph_req_id: int = 0
        self._zoom_rect: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
        self._anaglyph_disp_bbox: Optional[tuple[int, int, int, int, int, int, int, int, int, int]] = None
        self._rect_drag_start: Optional[tuple[int, int]] = None
        self._tk_img_sync_l: Optional[ImageTk.PhotoImage] = None
        self._tk_img_sync_r: Optional[ImageTk.PhotoImage] = None
        self._anaglyph_tk: Optional[ImageTk.PhotoImage] = None

        # Raccourcis clavier pour l'alignement optique
        self.root.bind("<Left>", lambda e: self._on_optical_key_adjust(-1, 0, e))
        self.root.bind("<Right>", lambda e: self._on_optical_key_adjust(1, 0, e))
        self.root.bind("<Up>", lambda e: self._on_optical_key_adjust(0, 1, e))
        self.root.bind("<Down>", lambda e: self._on_optical_key_adjust(0, -1, e))
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

        self._build_ui()
        self._load_initial_values()

        if initial_left:
            self.left_dir_var.set(initial_left)
        if initial_right:
            self.right_dir_var.set(initial_right)
        if auto_load and self.left_dir_var.get() and self.right_dir_var.get():
            self.root.after(200, self._scan_and_pair)

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root)
        container.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(container, highlightthickness=0, yscrollincrement=1)
        v_scroll = ttk.Scrollbar(container, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=v_scroll.set)

        v_scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        main_frame = ttk.Frame(self.canvas, padding="12")
        self.canvas_window = self.canvas.create_window((0, 0), window=main_frame, anchor="nw")

        def _on_frame_configure(event):
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))

        def _on_canvas_configure(event):
            self.canvas.itemconfig(self.canvas_window, width=event.width)

        main_frame.bind("<Configure>", _on_frame_configure)
        self.canvas.bind("<Configure>", _on_canvas_configure)

        def _on_mousewheel(event):
            # Si le curseur est dans un Treeview (paires ou intervalles), on laisse le Treeview défiler sa liste
            if (hasattr(self, "tree") and event.widget == self.tree) or (
                hasattr(self, "cut_tree") and event.widget == self.cut_tree
            ):
                return
            delta = getattr(event, "delta", 0)
            if not delta:
                return
            if sys.platform == "darwin":
                if abs(delta) >= 120:
                    step = int(-1 * (delta / 120) * 45)
                elif abs(delta) >= 1:
                    step = int(-1 * delta * 35)
                else:
                    step = -30 if delta > 0 else 30
                self.canvas.yview_scroll(step, "units")
            else:
                self.canvas.yview_scroll(int(-1 * (delta / 120) * 45), "units")

        def _on_touchpad_scroll(event):
            if (hasattr(self, "tree") and event.widget == self.tree) or (
                hasattr(self, "cut_tree") and event.widget == self.cut_tree
            ):
                return
            raw = getattr(event, "delta", 0)
            if not raw:
                return
            # Dans Tk 9 (macOS TIP 684) : le mot 32-bit contient deltaX (16 bits hauts) et deltaY (16 bits bas signés)
            low = raw & 0xFFFF
            delta_y = low if low < 0x8000 else low - 0x10000
            if delta_y != 0:
                self.canvas.yview_scroll(-delta_y, "units")

        self.root.bind_all("<MouseWheel>", _on_mousewheel, add="+")
        try:
            self.root.bind_all("<TouchpadScroll>", _on_touchpad_scroll, add="+")
        except Exception:
            pass
        self.root.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-45, "units"), add="+")
        self.root.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(45, "units"), add="+")

        # En-tête de l'application
        header_frame = ttk.Frame(main_frame)
        header_frame.pack(fill="x", pady=(0, 8))

        ttk.Label(
            header_frame,
            text="🎬 Monteur 3D Side-by-Side (SbS) — 120 FPS",
            font=("Helvetica", 14, "bold"),
            foreground="#0369a1"
        ).pack(anchor="w")

        ttk.Label(
            header_frame,
            text="Flux de travail 3D : 1. Entrées & Calibrages  →  2. Synchro Temporelle (Clap)  →  3. Alignement Optique  →  4. Options  →  5. Découpage  →  6. Export",
            font=("Helvetica", 9),
            foreground="#64748b"
        ).pack(anchor="w", pady=(2, 0))

        # ==============================================================================
        # ZONE 1 : ENTRÉES, SORTIE & GESTION DES PAIRES ET CALIBRAGES
        # ==============================================================================
        zone1 = ttk.LabelFrame(main_frame, text=" 📁 1. Fichiers Sources, Destination & Gestion des Paires ", padding="10")
        zone1.pack(fill="x", pady=(0, 10))
        zone1.columnconfigure(1, weight=1)

        # Ligne de raccourci sélection rapide paire unique
        quick_frame = ttk.Frame(zone1)
        quick_frame.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
        ttk.Label(quick_frame, text="Raccourci paire unique :", font=("Helvetica", 9, "bold")).pack(side="left", padx=(0, 6))
        ttk.Button(quick_frame, text="🎬 Sélectionner directement les 2 vidéos (G & D)...", command=self._choose_pair_files).pack(side="left", padx=2)
        ttk.Label(quick_frame, text="(sélectionne simultanément l'œil gauche et l'œil droit)", font=("Helvetica", 8, "italic"), foreground="#64748b").pack(side="left", padx=6)

        # Source Gauche
        ttk.Label(zone1, text="Caméra Gauche (L) :", font=("Helvetica", 9, "bold")).grid(row=1, column=0, sticky="w", pady=3)
        self.left_dir_var = tk.StringVar()
        ttk.Entry(zone1, textvariable=self.left_dir_var).grid(row=1, column=1, padx=6, pady=3, sticky="ew")
        btns_l = ttk.Frame(zone1)
        btns_l.grid(row=1, column=2, padx=4, pady=3, sticky="w")
        ttk.Button(btns_l, text="🎬 Fichier...", command=self._choose_left_file).pack(side="left", padx=2)
        ttk.Button(btns_l, text="📁 Dossier...", command=self._choose_left_dir).pack(side="left", padx=2)

        # Source Droite
        ttk.Label(zone1, text="Caméra Droite (R) :", font=("Helvetica", 9, "bold")).grid(row=2, column=0, sticky="w", pady=3)
        self.right_dir_var = tk.StringVar()
        ttk.Entry(zone1, textvariable=self.right_dir_var).grid(row=2, column=1, padx=6, pady=3, sticky="ew")
        btns_r = ttk.Frame(zone1)
        btns_r.grid(row=2, column=2, padx=4, pady=3, sticky="w")
        ttk.Button(btns_r, text="🎬 Fichier...", command=self._choose_right_file).pack(side="left", padx=2)
        ttk.Button(btns_r, text="📁 Dossier...", command=self._choose_right_dir).pack(side="left", padx=2)

        # Dossier de Sortie
        ttk.Label(zone1, text="Dossier d'exportation :", font=("Helvetica", 9, "bold")).grid(row=3, column=0, sticky="w", pady=3)
        self.out_dir_var = tk.StringVar()
        ttk.Entry(zone1, textvariable=self.out_dir_var).grid(row=3, column=1, padx=6, pady=3, sticky="ew")
        ttk.Button(zone1, text="📁 Parcourir...", command=self._choose_out_dir).grid(row=3, column=2, padx=6, pady=3, sticky="w")

        # Barre d'actions projets & calibrages
        proj_toolbar = ttk.Frame(zone1)
        proj_toolbar.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(8, 6))

        self.scan_btn = ttk.Button(proj_toolbar, text="🔍 Scanner / Charger les paires", command=self._scan_and_pair)
        self.scan_btn.pack(side="left", padx=(0, 4))

        ttk.Button(proj_toolbar, text="📂 Importer Calibrage (JSON)...", command=self._load_project_file_dialog).pack(side="left", padx=2)
        ttk.Button(proj_toolbar, text="💾 Exporter Calibrage (JSON)...", command=self._save_project_as).pack(side="left", padx=2)
        ttk.Button(proj_toolbar, text="💾 Enregistrer calages", command=self._manual_save_calibrations).pack(side="left", padx=2)
        ttk.Button(proj_toolbar, text="📋 Copier réglages d'une autre paire...", command=self._open_copy_settings_dialog).pack(side="left", padx=2)
        ttk.Button(proj_toolbar, text="🔄 Réinitialiser la paire", command=self._reset_current_pair_calib).pack(side="left", padx=2)

        self.calib_summary_lbl = ttk.Label(proj_toolbar, text="", font=("Helvetica", 9, "bold"))
        self.calib_summary_lbl.pack(side="right", padx=4)

        # Arborescence Treeview des paires
        tree_container = ttk.Frame(zone1)
        tree_container.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(2, 0))

        columns = ("id", "left", "right", "sync_l", "sync_r", "offset", "optique", "status")
        self.tree = ttk.Treeview(tree_container, columns=columns, show="headings", height=5)
        self.tree.heading("id", text="#")
        self.tree.heading("left", text="Caméra Gauche")
        self.tree.heading("right", text="Caméra Droite")
        self.tree.heading("sync_l", text="Synchro G")
        self.tree.heading("sync_r", text="Synchro D")
        self.tree.heading("offset", text="Décalage ΔT")
        self.tree.heading("optique", text="Alignement Optique")
        self.tree.heading("status", text="Statut")

        self.tree.column("id", width=32, anchor="center")
        self.tree.column("left", width=160)
        self.tree.column("right", width=160)
        self.tree.column("sync_l", width=80, anchor="center")
        self.tree.column("sync_r", width=80, anchor="center")
        self.tree.column("offset", width=120, anchor="center")
        self.tree.column("optique", width=125, anchor="center")
        self.tree.column("status", width=85, anchor="center")

        tree_scroll = ttk.Scrollbar(tree_container, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)

        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_pair_selected)
        # Empêcher les flèches du clavier de changer la paire sélectionnée dans la liste
        self.tree.bind("<Left>", lambda e: self._on_optical_key_adjust(-1, 0, e))
        self.tree.bind("<Right>", lambda e: self._on_optical_key_adjust(1, 0, e))
        self.tree.bind("<Up>", lambda e: self._on_optical_key_adjust(0, 1, e))
        self.tree.bind("<Down>", lambda e: self._on_optical_key_adjust(0, -1, e))
        self._create_tree_context_menu()

        # ==============================================================================
        # ZONE 2 : SYNCHRONISATION TEMPORELLE AUDIO & VISUELLE (FLUX G & D INDÉPENDANTS)
        # ==============================================================================
        zone2 = ttk.LabelFrame(main_frame, text=" ⏱️ 2. Synchronisation Temporelle Audio & Visuelle (Recherche du Clap) ", padding="10")
        zone2.pack(fill="x", pady=(0, 10))

        # Colonnes côte à côte : Gauche et Droite
        sync_cols = ttk.Frame(zone2)
        sync_cols.pack(fill="x", pady=(0, 6))

        # --- COLONNE GAUCHE ---
        col_l = ttk.Frame(sync_cols)
        col_l.pack(side="left", fill="both", expand=True, padx=(0, 6))

        header_l = ttk.Frame(col_l)
        header_l.pack(fill="x", pady=(0, 3))
        ttk.Label(header_l, text="🎬 Caméra Gauche (L)", font=("Helvetica", 10, "bold"), foreground="#0284c7").pack(side="left")
        self.sync_l_time_lbl = ttk.Label(header_l, text="Clap G : 0.000s", font=("Helvetica", 9, "bold"), foreground="#0284c7")
        self.sync_l_time_lbl.pack(side="right")

        self.left_thumb_lbl = tk.Label(col_l, text="[Vignette Gauche au Clap]", relief="groove", anchor="center", height=6, bg="#0f172a", fg="#94a3b8")
        self.left_thumb_lbl.pack(fill="x", pady=(0, 4))

        self.waveform_canvas_l = tk.Canvas(col_l, height=85, bg="#0f172a", highlightthickness=1, highlightbackground="#38bdf8")
        self.waveform_canvas_l.pack(fill="x", pady=(0, 4))
        self.waveform_canvas_l.bind("<Button-1>", self._on_click_waveform_l)
        self.waveform_canvas_l.bind("<B1-Motion>", self._on_drag_waveform_l)
        self.waveform_canvas_l.bind("<ButtonRelease-1>", self._on_release_waveform_l)

        ctrl_l = ttk.Frame(col_l)
        ctrl_l.pack(fill="x")
        ttk.Button(ctrl_l, text="<< -1s", width=5, command=lambda: self._step_sync_left(-1.0)).pack(side="left", padx=1)
        ttk.Button(ctrl_l, text="< -1f", width=4, command=lambda: self._step_sync_left(-1.0 / self._get_current_fps())).pack(side="left", padx=1)
        ttk.Button(ctrl_l, text="+1f >", width=4, command=lambda: self._step_sync_left(1.0 / self._get_current_fps())).pack(side="left", padx=1)
        ttk.Button(ctrl_l, text="+1s >>", width=5, command=lambda: self._step_sync_left(1.0)).pack(side="left", padx=1)
        ttk.Button(ctrl_l, text="⚡ Détecter Clap G", command=self._detect_clap_left).pack(side="right", padx=2)

        # --- COLONNE DROITE ---
        col_r = ttk.Frame(sync_cols)
        col_r.pack(side="right", fill="both", expand=True, padx=(6, 0))

        header_r = ttk.Frame(col_r)
        header_r.pack(fill="x", pady=(0, 3))
        ttk.Label(header_r, text="🎬 Caméra Droite (R)", font=("Helvetica", 10, "bold"), foreground="#d97706").pack(side="left")
        self.sync_r_time_lbl = ttk.Label(header_r, text="Clap D : 0.000s", font=("Helvetica", 9, "bold"), foreground="#d97706")
        self.sync_r_time_lbl.pack(side="right")

        self.right_thumb_lbl = tk.Label(col_r, text="[Vignette Droite au Clap]", relief="groove", anchor="center", height=6, bg="#1c1917", fg="#a8a29e")
        self.right_thumb_lbl.pack(fill="x", pady=(0, 4))

        self.waveform_canvas_r = tk.Canvas(col_r, height=85, bg="#1c1917", highlightthickness=1, highlightbackground="#fbbf24")
        self.waveform_canvas_r.pack(fill="x", pady=(0, 4))
        self.waveform_canvas_r.bind("<Button-1>", self._on_click_waveform_r)
        self.waveform_canvas_r.bind("<B1-Motion>", self._on_drag_waveform_r)
        self.waveform_canvas_r.bind("<ButtonRelease-1>", self._on_release_waveform_r)

        ctrl_r = ttk.Frame(col_r)
        ctrl_r.pack(fill="x")
        ttk.Button(ctrl_r, text="<< -1s", width=5, command=lambda: self._step_sync_right(-1.0)).pack(side="left", padx=1)
        ttk.Button(ctrl_r, text="< -1f", width=4, command=lambda: self._step_sync_right(-1.0 / self._get_current_fps())).pack(side="left", padx=1)
        ttk.Button(ctrl_r, text="+1f >", width=4, command=lambda: self._step_sync_right(1.0 / self._get_current_fps())).pack(side="left", padx=1)
        ttk.Button(ctrl_r, text="+1s >>", width=5, command=lambda: self._step_sync_right(1.0)).pack(side="left", padx=1)
        ttk.Button(ctrl_r, text="⚡ Détecter Clap D", command=self._detect_clap_right).pack(side="right", padx=2)

        # --- BANDEAU CENTRAL DE DÉCALAGE RELATIF ---
        offset_bar = ttk.Frame(zone2, padding=(4, 6))
        offset_bar.pack(fill="x", pady=(6, 0))

        self.offset_label = ttk.Label(
            offset_bar,
            text="🎯 Décalage Relatif : [Sélectionnez une paire]",
            font=("Helvetica", 10, "bold"),
            foreground="#047857"
        )
        self.offset_label.pack(side="left", padx=(0, 10))

        ttk.Label(offset_bar, text="Décaler Droite en bloc :", font=("Helvetica", 8, "bold")).pack(side="left", padx=(6, 2))
        ttk.Button(offset_bar, text="<< -5 f", width=6, command=lambda: self._adjust_offset(-5)).pack(side="left", padx=1)
        ttk.Button(offset_bar, text="< -1 f", width=5, command=lambda: self._adjust_offset(-1)).pack(side="left", padx=1)
        ttk.Button(offset_bar, text="+1 f >", width=5, command=lambda: self._adjust_offset(1)).pack(side="left", padx=1)
        ttk.Button(offset_bar, text="+5 f >>", width=6, command=lambda: self._adjust_offset(5)).pack(side="left", padx=1)

        ttk.Button(offset_bar, text="🔍 Détecter les 2 claps", command=self._detect_both_claps).pack(side="right", padx=(6, 0))
        ttk.Button(offset_bar, text="🔍+", width=4, command=self._zoom_in_audio).pack(side="right", padx=1)
        ttk.Button(offset_bar, text="🔍-", width=4, command=self._zoom_out_audio).pack(side="right", padx=1)
        ttk.Label(offset_bar, text="Zoom audio :", font=("Helvetica", 8)).pack(side="right", padx=(4, 2))

        # ==============================================================================
        # ZONE 3 : ALIGNEMENT OPTIQUE STÉRÉOSCOPIQUE 3D (AXE DU TEMPS DE LA VIDÉO MONTÉE)
        # ==============================================================================
        zone3 = ttk.LabelFrame(main_frame, text=" 👓 3. Alignement Optique Stéréoscopique 3D (Plan Lointain / Horizon) ", padding="10")
        zone3.pack(fill="x", pady=(0, 10))

        # 1. Axe du temps de la vidéo résultante
        time_row1 = ttk.Frame(zone3)
        time_row1.pack(fill="x", pady=(0, 2))

        ttk.Label(time_row1, text="⏱️ Temps dans la vidéo résultante :", font=("Helvetica", 9, "bold")).pack(side="left", padx=(0, 6))
        self.time_slider = ttk.Scale(time_row1, from_=0.0, to=60.0, orient="horizontal", command=self._on_timeline_slider_moved)
        self.time_slider.pack(side="left", fill="x", expand=True, padx=4)

        self.inspect_label = ttk.Label(time_row1, text="t = 0.00s", font=("Helvetica", 9, "bold"), foreground="#0369a1")
        self.inspect_label.pack(side="right", padx=4)

        time_row2 = ttk.Frame(zone3)
        time_row2.pack(fill="x", pady=(2, 6))

        ttk.Button(time_row2, text="⏮️ Début (0s)", command=lambda: self._adjust_resulting_time(-self.resulting_time)).pack(side="left", padx=2)
        ttk.Button(time_row2, text="🎯 Aller au clap", command=self._jump_to_clap).pack(side="left", padx=2)
        ttk.Button(time_row2, text="<< -10s", width=6, command=lambda: self._adjust_resulting_time(-10.0)).pack(side="left", padx=1)
        ttk.Button(time_row2, text="< -2s", width=5, command=lambda: self._adjust_resulting_time(-2.0)).pack(side="left", padx=1)
        ttk.Button(time_row2, text="+2s >", width=5, command=lambda: self._adjust_resulting_time(2.0)).pack(side="left", padx=1)
        ttk.Button(time_row2, text="+10s >>", width=6, command=lambda: self._adjust_resulting_time(10.0)).pack(side="left", padx=1)

        ttk.Label(time_row2, text="Aller à :", font=("Helvetica", 9)).pack(side="left", padx=(8, 2))
        self.jump_entry = ttk.Entry(time_row2, textvariable=self.jump_time_var, width=7)
        self.jump_entry.pack(side="left", padx=2)
        self.jump_entry.bind("<Return>", lambda _: self._on_jump_to_time())
        ttk.Button(time_row2, text="OK", width=4, command=self._on_jump_to_time).pack(side="left", padx=1)

        ttk.Label(
            time_row2,
            text="(Choisissez une scène avec l'horizon ou un plan lointain pour régler la disparité)",
            font=("Helvetica", 8, "italic"),
            foreground="#64748b"
        ).pack(side="right", padx=4)

        # 2. Options d'affichage 3D et Viseur interactif (zoom par tracé de diagonale)
        anaglyph_bar = ttk.Frame(zone3)
        anaglyph_bar.pack(fill="x", pady=(4, 4))

        ttk.Checkbutton(
            anaglyph_bar,
            text="👓 Viseur Anaglyphe 3D actif",
            variable=self.show_anaglyph_var,
            command=self._toggle_anaglyph_view
        ).pack(side="left", padx=(0, 10))

        ttk.Label(anaglyph_bar, text="Mode :", font=("Helvetica", 9)).pack(side="left", padx=(6, 2))
        ttk.Combobox(
            anaglyph_bar,
            textvariable=self.anaglyph_mode_var,
            values=["red_green", "optimized", "monochrome", "side_by_side"],
            state="readonly",
            width=14
        ).pack(side="left", padx=2)
        self.anaglyph_mode_var.trace_add("write", lambda *_: self._on_anaglyph_options_changed())

        self.zoom_info_lbl = ttk.Label(
            anaglyph_bar,
            text="🔍 Vue entière (100%) — Tracez la diagonale d'un rectangle sur l'image pour zoomer",
            font=("Helvetica", 8, "italic"),
            foreground="#0369a1"
        )
        self.zoom_info_lbl.pack(side="left", padx=(12, 6))

        self.reset_zoom_btn = ttk.Button(
            anaglyph_bar,
            text="🔍 Dézoomer / Vue 100%",
            command=self._reset_anaglyph_zoom,
            state="disabled"
        )
        self.reset_zoom_btn.pack(side="right", padx=2)

        # Viseur Anaglyphe interactif (Canvas permettant de tracer la diagonale d'un rectangle de zoom)
        self.anaglyph_canvas = tk.Canvas(
            zone3,
            height=460,
            bg="#020617",
            highlightthickness=1,
            highlightbackground="#334155",
            cursor="crosshair"
        )
        self.anaglyph_canvas.pack(fill="x", pady=(2, 6))
        self.anaglyph_lbl = self.anaglyph_canvas  # Alias de compatibilité

        self.anaglyph_canvas.bind("<ButtonPress-1>", self._on_anaglyph_mouse_down)
        self.anaglyph_canvas.bind("<B1-Motion>", self._on_anaglyph_mouse_drag)
        self.anaglyph_canvas.bind("<ButtonRelease-1>", self._on_anaglyph_mouse_up)
        self.anaglyph_canvas.bind("<Button-2>", lambda _: self._reset_anaglyph_zoom())
        self.anaglyph_canvas.bind("<Button-3>", lambda _: self._reset_anaglyph_zoom())
        self.anaglyph_canvas.bind("<Double-Button-1>", lambda _: self._reset_anaglyph_zoom())
        self.anaglyph_canvas.bind("<Configure>", lambda _: self._render_anaglyph_from_cache())

        # 3. Contrôles d'alignement optique (horizontal X et vertical Y)
        align_box = ttk.Frame(zone3)
        align_box.pack(fill="x", pady=(2, 0))

        align_row1 = ttk.Frame(align_box)
        align_row1.pack(fill="x", pady=(0, 4))

        self.align_label = ttk.Label(
            align_row1,
            text="🎯 Alignement Optique : [Sélectionnez une paire]",
            font=("Helvetica", 10, "bold"),
            foreground="#0284c7"
        )
        self.align_label.pack(side="left", padx=(0, 10))

        ttk.Button(align_row1, text="⚡ Calculer alignement auto sur cette zone / scène", command=self._auto_align_current_scene).pack(side="left", padx=4)

        # Ligne de réglage fin manuel
        align_row2 = ttk.Frame(align_box)
        align_row2.pack(fill="x", pady=(2, 0))

        ttk.Label(align_row2, text="Décalage X (convergence) :", font=("Helvetica", 8, "bold")).pack(side="left", padx=(0, 2))
        for val in [-10, -5, -1]:
            ttk.Button(align_row2, text=f"{val:+d}", width=3, command=lambda v=val: self._adjust_optical_offset(v, 0)).pack(side="left", padx=1)
        for val in [1, 5, 10]:
            ttk.Button(align_row2, text=f"{val:+d}", width=3, command=lambda v=val: self._adjust_optical_offset(v, 0)).pack(side="left", padx=1)

        ttk.Label(align_row2, text="   |   Y (vertical) :", font=("Helvetica", 8, "bold")).pack(side="left", padx=(6, 2))
        for val in [-10, -5, -1]:
            ttk.Button(align_row2, text=f"{val:+d}", width=3, command=lambda v=val: self._adjust_optical_offset(0, v)).pack(side="left", padx=1)
        for val in [1, 5, 10]:
            ttk.Button(align_row2, text=f"{val:+d}", width=3, command=lambda v=val: self._adjust_optical_offset(0, v)).pack(side="left", padx=1)

        ttk.Button(align_row2, text="🔄 Réinitialiser (0,0)", command=self._reset_optical_offset).pack(side="right", padx=2)
        ttk.Button(align_row2, text="📋 Appliquer (X,Y) à toutes", command=self._apply_current_optical_to_all).pack(side="right", padx=2)

        # ==============================================================================
        # ZONE 4 : OPTIONS DE MONTAGE 3D & QUALITÉ
        # ==============================================================================
        zone4 = ttk.LabelFrame(main_frame, text=" ⚙️ 4. Options de Montage 3D & Encodage ", padding="10")
        zone4.pack(fill="x", pady=(0, 10))

        opt_row1 = ttk.Frame(zone4)
        opt_row1.pack(fill="x", pady=(0, 4))

        ttk.Label(opt_row1, text="Format 3D :", font=("Helvetica", 9, "bold")).pack(side="left", padx=(0, 6))
        ttk.Radiobutton(
            opt_row1,
            text="Full SbS (Résolution native doublée 7680x2160 / 120 FPS - Recommandé)",
            variable=self.format_var,
            value="full_sbs",
            command=self._on_format_changed
        ).pack(side="left", padx=6)

        ttk.Radiobutton(
            opt_row1,
            text="Half SbS (Résolution 16:9 standard 3840x2160 - Vidéoprojecteur 3D DLP)",
            variable=self.format_var,
            value="half_sbs",
            command=self._on_format_changed
        ).pack(side="left", padx=6)

        opt_row2 = ttk.Frame(zone4)
        opt_row2.pack(fill="x", pady=(4, 0))

        ttk.Label(opt_row2, text="Débit HEVC :", font=("Helvetica", 9, "bold")).pack(side="left", padx=(0, 4))
        self.bitrate_spin = ttk.Spinbox(opt_row2, from_=10, to=150, increment=5, textvariable=self.bitrate_var, width=5)
        self.bitrate_spin.pack(side="left", padx=2)
        ttk.Label(opt_row2, text="Mbps").pack(side="left", padx=(0, 10))

        ttk.Label(opt_row2, text="Fréquence :", font=("Helvetica", 9, "bold")).pack(side="left", padx=(6, 4))
        ttk.Label(opt_row2, text="120 FPS (hevc_videotoolbox Mac)").pack(side="left", padx=(0, 12))

        ttk.Checkbutton(
            opt_row2,
            text="🎧 Mixage Stéréo réel (G -> Oreille G, D -> Oreille D)",
            variable=self.real_stereo_var
        ).pack(side="left", padx=6)

        ttk.Checkbutton(
            opt_row2,
            text="🎯 Appliquer la compensation d'alignement optique (ΔX, ΔY)",
            variable=self.align_optique_var,
            command=self._on_align_optique_toggled
        ).pack(side="right", padx=4)

        opt_row3 = ttk.Frame(zone4)
        opt_row3.pack(fill="x", pady=(4, 0))

        ttk.Checkbutton(
            opt_row3,
            text="🎬 Conserver la vidéo avant le clap (début commun synchronisé)",
            variable=self.keep_pre_clap_var,
            command=self._on_keep_pre_clap_toggled
        ).pack(side="left", padx=6)

        ttk.Label(
            opt_row3,
            text="(Recommandé : la vidéo commence dès la première image commune aux deux caméras)",
            font=("Helvetica", 8),
            foreground="#64748b"
        ).pack(side="left", padx=2)

        opt_row4 = ttk.Frame(zone4)
        opt_row4.pack(fill="x", pady=(4, 0))

        ttk.Checkbutton(
            opt_row4,
            text="🌐 Ajouter la métadonnée 3D (st3d) pour YouTube / Casques VR",
            variable=self.youtube_3d_meta_var,
            command=self._save_current_settings
        ).pack(side="left", padx=6)

        ttk.Label(
            opt_row4,
            text="(Permet à YouTube d'afficher 1 œil en 2D sur PC/téléphone et la 3D sur casque VR — inutile pour le projecteur BenQ)",
            font=("Helvetica", 8),
            foreground="#64748b"
        ).pack(side="left", padx=2)

        # ==============================================================================
        # ZONE 5 : DÉCOUPAGE — INTERVALLES DE TEMPS À TRONQUER AVANT ENCODAGE
        # ==============================================================================
        zone_cuts = ttk.LabelFrame(
            main_frame,
            text=" ✂️ 5. Découpage : Intervalles de Temps à Tronquer (Supprimer avant encodage) ",
            padding="10"
        )
        zone_cuts.pack(fill="x", pady=(0, 10))

        cut_help_row = ttk.Frame(zone_cuts)
        cut_help_row.pack(fill="x", pady=(0, 6))
        ttk.Label(
            cut_help_row,
            text=(
                "💡 Indiquez les plages horaires de la vidéo synchronisée à retirer (ex: temps morts, pauses, début/fin inutiles). "
                "Ces parties ne seront pas encodées et les séquences conservées seront assemblées sans perte en une seule vidéo 3D."
            ),
            font=("Helvetica", 8, "italic"),
            foreground="#64748b",
            wraplength=880,
            justify="left"
        ).pack(anchor="w")

        # Ligne 1 : Saisie manuelle (MM:SS, HH:MM:SS ou secondes) + Boutons de capture depuis le curseur de la Zone 3
        cut_input_row = ttk.Frame(zone_cuts)
        cut_input_row.pack(fill="x", pady=(0, 6))

        ttk.Label(cut_input_row, text="De :", font=("Helvetica", 9, "bold")).pack(side="left", padx=(0, 3))
        self.cut_start_entry = ttk.Entry(cut_input_row, textvariable=self.cut_start_var, width=9)
        self.cut_start_entry.pack(side="left", padx=2)
        self.cut_start_entry.bind("<Return>", lambda _: self._add_cut_interval())

        ttk.Button(
            cut_input_row,
            text="📍 [ Curseur",
            command=self._set_cut_start_from_cursor
        ).pack(side="left", padx=2)

        ttk.Button(
            cut_input_row,
            text="⏮️ 00:00",
            width=7,
            command=lambda: self.cut_start_var.set("00:00.00")
        ).pack(side="left", padx=(1, 8))

        ttk.Label(cut_input_row, text="À :", font=("Helvetica", 9, "bold")).pack(side="left", padx=(2, 3))
        self.cut_end_entry = ttk.Entry(cut_input_row, textvariable=self.cut_end_var, width=9)
        self.cut_end_entry.pack(side="left", padx=2)
        self.cut_end_entry.bind("<Return>", lambda _: self._add_cut_interval())

        ttk.Button(
            cut_input_row,
            text="📍 Curseur ]",
            command=self._set_cut_end_from_cursor
        ).pack(side="left", padx=2)

        ttk.Button(
            cut_input_row,
            text="⏭️ Fin",
            width=6,
            command=self._set_cut_end_to_max
        ).pack(side="left", padx=(1, 8))

        ttk.Button(
            cut_input_row,
            text="➕ Ajouter l'intervalle à tronquer",
            command=self._add_cut_interval
        ).pack(side="left", padx=2)

        # Ligne 2 : Frise chronologique visuelle (Vert = conservé / encodé, Rouge = tronqué / ignoré, Jaune = curseur Zone 3)
        self.cut_timeline_canvas = tk.Canvas(
            zone_cuts,
            height=26,
            bg="#0f172a",
            highlightthickness=1,
            highlightbackground="#334155",
            cursor="hand2"
        )
        self.cut_timeline_canvas.pack(fill="x", pady=(2, 6))
        self.cut_timeline_canvas.bind("<Configure>", lambda _: self._draw_cut_timeline())
        self.cut_timeline_canvas.bind("<Button-1>", self._on_click_cut_timeline)
        self.cut_timeline_canvas.bind("<B1-Motion>", self._on_click_cut_timeline)

        # Ligne 3 : Liste des intervalles tronqués + boutons de suppression
        cut_list_row = ttk.Frame(zone_cuts)
        cut_list_row.pack(fill="x", pady=(0, 4))

        cut_tree_frame = ttk.Frame(cut_list_row)
        cut_tree_frame.pack(side="left", fill="both", expand=True)

        cut_cols = ("idx", "start", "end", "dur")
        self.cut_tree = ttk.Treeview(cut_tree_frame, columns=cut_cols, show="headings", height=3)
        self.cut_tree.heading("idx", text="#")
        self.cut_tree.heading("start", text="Début à tronquer")
        self.cut_tree.heading("end", text="Fin à tronquer")
        self.cut_tree.heading("dur", text="Durée retirée (économisée)")

        self.cut_tree.column("idx", width=36, anchor="center")
        self.cut_tree.column("start", width=180, anchor="center")
        self.cut_tree.column("end", width=180, anchor="center")
        self.cut_tree.column("dur", width=190, anchor="center")

        cut_scroll = ttk.Scrollbar(cut_tree_frame, orient="vertical", command=self.cut_tree.yview)
        self.cut_tree.configure(yscrollcommand=cut_scroll.set)
        self.cut_tree.pack(side="left", fill="both", expand=True)
        cut_scroll.pack(side="right", fill="y")

        self.cut_tree.bind("<Double-Button-1>", self._on_cut_tree_double_click)
        self.cut_tree.bind("<Delete>", lambda _: self._remove_selected_cut_interval())
        self.cut_tree.bind("<BackSpace>", lambda _: self._remove_selected_cut_interval())

        cut_btns_col = ttk.Frame(cut_list_row)
        cut_btns_col.pack(side="right", fill="y", padx=(8, 0))

        ttk.Button(
            cut_btns_col,
            text="🗑️ Supprimer la coupe sélectionnée",
            command=self._remove_selected_cut_interval
        ).pack(fill="x", pady=(0, 4))

        ttk.Button(
            cut_btns_col,
            text="🧹 Tout effacer (garder 100%)",
            command=self._clear_cut_intervals
        ).pack(fill="x", pady=(0, 4))

        ttk.Button(
            cut_btns_col,
            text="📤 Exporter découpes (.json)...",
            command=self._export_cut_intervals
        ).pack(fill="x", pady=(0, 2))

        # Ligne 4 : Bilan du découpage (durée retirée, durée finale conservée, nombre de segments)
        self.cut_summary_lbl = ttk.Label(
            zone_cuts,
            text="✅ Aucun intervalle tronqué — Sélectionnez une paire pour configurer les découpes.",
            font=("Helvetica", 9, "bold"),
            foreground="#16a34a"
        )
        self.cut_summary_lbl.pack(anchor="w", pady=(2, 0))

        # ==============================================================================
        # ZONE 6 : EXPORTATION & RENDU VIDÉO 3D
        # ==============================================================================
        zone5 = ttk.LabelFrame(main_frame, text=" 🚀 6. Exportation & Rendu Vidéo 3D ", padding="10")
        zone5.pack(fill="x", pady=(0, 6))

        btn_bar = ttk.Frame(zone5)
        btn_bar.pack(fill="x", pady=(0, 8))

        dur_init = int(round(self._get_sample_duration()))
        self.sample_btn = ttk.Button(
            btn_bar,
            text=f"🧪 Tester l'échantillon ({dur_init}s)",
            command=self._render_selected_pair_sample
        )
        self.sample_btn.pack(side="left", padx=(0, 4))

        ttk.Label(btn_bar, text="Durée :", font=("Helvetica", 9)).pack(side="left", padx=(4, 2))
        self.sample_dur_spin = ttk.Spinbox(
            btn_bar,
            from_=3,
            to=120,
            increment=5,
            width=4,
            textvariable=self.sample_duration_var,
            command=self._on_sample_duration_changed
        )
        self.sample_dur_spin.pack(side="left", padx=2)
        self.sample_dur_spin.bind("<Return>", lambda _: self._on_sample_duration_changed())
        self.sample_dur_spin.bind("<FocusOut>", lambda _: self._on_sample_duration_changed())
        ttk.Label(btn_bar, text="s").pack(side="left", padx=(0, 10))

        self.launch_btn = ttk.Button(
            btn_bar,
            text="🚀 Lancer tout le montage",
            command=self._start_processing
        )
        self.launch_btn.pack(side="left", padx=6)

        self.cancel_btn = ttk.Button(
            btn_bar,
            text="⛔ Arrêter le rendu",
            command=self._cancel_render,
            state="disabled"
        )
        self.cancel_btn.pack(side="left", padx=6)

        self.pause_btn = self.cancel_btn  # Compatibilité

        ttk.Button(
            btn_bar,
            text="📁 Ouvrir le dossier d'export",
            command=self._open_out_dir
        ).pack(side="right", padx=2)

        # Barre de progression et état
        self.progress_bar = ttk.Progressbar(zone5, orient="horizontal", mode="determinate")
        self.progress_bar.pack(fill="x", pady=(0, 4))

        self.status_lbl = ttk.Label(
            zone5,
            textvariable=self.status_var,
            font=("Helvetica", 9, "bold"),
            foreground="#0284c7"
        )
        self.status_lbl.pack(anchor="w")

    # --------------------------------------------------------------------------
    # GESTION DES CHEMINS & PROJETS (ZONE 1)
    # --------------------------------------------------------------------------
    def _get_current_fps(self) -> float:
        if 0 <= self.current_pair_idx < len(self.pairs):
            return self.pairs[self.current_pair_idx].fps
        return 120.0

    def _choose_pair_files(self) -> None:
        files = filedialog.askopenfilenames(
            title="Sélectionnez les 2 vidéos de la paire (Gauche et Droite)",
            filetypes=[("Vidéos MP4 / MOV", "*.mp4 *.MP4 *.mov *.MOV"), ("Tous fichiers", "*.*")]
        )
        if not files or len(files) < 2:
            return
        files_sorted = sorted(files)
        self.left_dir_var.set(str(files_sorted[0]))
        self.right_dir_var.set(str(files_sorted[1]))
        if not self.out_dir_var.get().strip():
            self.out_dir_var.set(str(Path(files_sorted[0]).parent))
        self._scan_and_pair()

    def _choose_left_file(self) -> None:
        curr = self.left_dir_var.get().strip()
        init_dir = str(Path(curr).parent) if curr and Path(curr).exists() else None
        f = filedialog.askopenfilename(title="Choisir la vidéo Caméra Gauche", initialdir=init_dir)
        if f:
            self.left_dir_var.set(f)
            self._auto_set_out_dir(Path(f).parent)

    def _choose_left_dir(self) -> None:
        curr = self.left_dir_var.get().strip()
        d = filedialog.askdirectory(title="Choisir le dossier Caméra Gauche", initialdir=curr or None)
        if d:
            self.left_dir_var.set(d)
            self._auto_set_out_dir(Path(d).parent)

    def _choose_right_file(self) -> None:
        curr = self.right_dir_var.get().strip()
        init_dir = str(Path(curr).parent) if curr and Path(curr).exists() else None
        f = filedialog.askopenfilename(title="Choisir la vidéo Caméra Droite", initialdir=init_dir)
        if f:
            self.right_dir_var.set(f)

    def _choose_right_dir(self) -> None:
        curr = self.right_dir_var.get().strip()
        d = filedialog.askdirectory(title="Choisir le dossier Caméra Droite", initialdir=curr or None)
        if d:
            self.right_dir_var.set(d)

    def _choose_out_dir(self) -> None:
        curr = self.out_dir_var.get().strip()
        d = filedialog.askdirectory(title="Choisir le dossier d'exportation", initialdir=curr or None)
        if d:
            self.out_dir_var.set(d)

    def _auto_set_out_dir(self, parent_dir: Path) -> None:
        if not self.out_dir_var.get().strip():
            export_candidate = parent_dir / "Export_3D_SbS"
            self.out_dir_var.set(str(export_candidate))

    def _open_out_dir(self) -> None:
        out_str = self.out_dir_var.get().strip()
        if not out_str:
            messagebox.showwarning("Dossier d'export", "Aucun dossier d'export n'est défini.")
            return
        p = Path(out_str)
        target = p if p.is_dir() else p.parent
        target.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(["open", str(target)])
        except Exception:
            pass

    def _create_tree_context_menu(self) -> None:
        self.tree_menu = tk.Menu(self.root, tearoff=0)
        self.tree_menu.add_command(
            label="📋 Copier les réglages de cette paire vers d'autres...",
            command=self._open_copy_settings_dialog
        )
        self.tree_menu.add_command(
            label="🎯 Appliquer cet alignement optique (X,Y) à toutes les paires",
            command=self._apply_current_optical_to_all
        )
        self.tree_menu.add_separator()
        self.tree_menu.add_command(
            label="🔄 Réinitialiser le calage de cette paire (recalcul auto)",
            command=self._reset_current_pair_calib
        )
        self.tree_menu.add_command(
            label="💾 Enregistrer tous les calages maintenant",
            command=self._manual_save_calibrations
        )

        def show_menu(event):
            item = self.tree.identify_row(event.y)
            if item:
                self.tree.selection_set(item)
                vals = self.tree.item(item, "values")
                if vals:
                    try:
                        self.current_pair_idx = int(vals[0]) - 1
                        self._on_pair_selected(None)
                    except Exception:
                        pass
            if self.pairs:
                self.tree_menu.post(event.x_root, event.y_root)

        self.tree.bind("<Button-2>", show_menu)
        self.tree.bind("<Button-3>", show_menu)
        self.tree.bind("<Control-Button-1>", show_menu)

    def _open_copy_settings_dialog(self) -> None:
        if not self.pairs:
            messagebox.showwarning("Aucune paire", "Aucune paire chargée.")
            return
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.current_pair_idx = 0
            if self.tree.get_children():
                self.tree.selection_set(self.tree.get_children()[0])
        if len(self.pairs) <= 1:
            messagebox.showinfo("Une seule paire", "Chargez au moins deux paires pour dupliquer les réglages.")
            return
        CopySettingsDialog(self, self.current_pair_idx)

    def _apply_current_optical_to_all(self) -> None:
        if not self.pairs:
            messagebox.showwarning("Aucune paire", "Aucune paire chargée.")
            return
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            messagebox.showwarning("Aucune sélection", "Veuillez sélectionner une paire dans la liste.")
            return
        if len(self.pairs) <= 1:
            messagebox.showinfo("Une seule paire", "Une seule paire est chargée.")
            return

        src = self.pairs[self.current_pair_idx]
        dx, dy, conf = src.align_dx, src.align_dy, src.align_confidence
        nb_others = len(self.pairs) - 1

        nl = chr(10)
        msg = (
            f"Voulez-vous copier l'alignement optique de la paire #{self.current_pair_idx+1} :{nl}{nl}"
            f"   • Décalage horizontal : {dx:+d} px{nl}"
            f"   • Décalage vertical   : {dy:+d} px{nl}{nl}"
            f"sur l'ensemble des {nb_others} autre(s) paire(s) du projet ?{nl}{nl}"
            f"(Idéal pour un tournage réalisé avec le même rig de caméras)"
        )
        ans = messagebox.askyesno("Appliquer l'alignement optique à toutes les paires", msg)
        if not ans:
            return

        for idx, pair in enumerate(self.pairs):
            if idx == self.current_pair_idx:
                continue
            pair.align_dx = dx
            pair.align_dy = dy
            pair.align_confidence = conf
            pair.align_computed = True
            pair.calibrated = True

        self._refresh_tree_display()
        self._update_calib_summary()
        self._perform_save_calibrations()
        self.status_var.set(f"✓ Alignement optique (X:{dx:+d}, Y:{dy:+d}) appliqué à {nb_others} paire(s) et sauvegardé.")
        messagebox.showinfo("Alignement optique copié", f"L'alignement optique (X:{dx:+d}, Y:{dy:+d} px) a été appliqué avec succès à {nb_others} paire(s) et sauvegardé.")

    def _scan_and_pair(self) -> None:
        l_str = self.left_dir_var.get().strip()
        r_str = self.right_dir_var.get().strip()
        if not l_str or not r_str:
            messagebox.showwarning("Champs requis", "Veuillez renseigner les sources pour la Caméra Gauche et la Caméra Droite.")
            return

        p_l = Path(l_str)
        p_r = Path(r_str)
        if not p_l.exists() or not p_r.exists():
            messagebox.showerror("Chemin introuvable", "L'une des sources spécifiées n'existe pas sur le disque.")
            return

        if p_l.is_file() and p_r.is_file():
            files_l = [p_l]
            files_r = [p_r]
        elif p_l.is_dir() and p_r.is_dir():
            files_l = get_video_files_sorted(p_l)
            files_r = get_video_files_sorted(p_r)
        else:
            messagebox.showerror("Types incompatibles", "Les deux sources doivent être soit 2 fichiers vidéo uniques, soit 2 dossiers.")
            return

        if not files_l or not files_r:
            messagebox.showwarning("Aucune vidéo trouvée", "Aucun fichier vidéo n'a été détecté dans les sources fournies.")
            return

        min_len = min(len(files_l), len(files_r))
        self.pairs = [SbSPairItem(files_l[i], files_r[i], fps=120.0) for i in range(min_len)]

        # Charger calages connus
        calibs_map = self._load_known_calibrations()
        matched = 0
        for p in self.pairs:
            key = f"{p.left_path.name}___{p.right_path.name}"
            if key in calibs_map:
                apply_calib_to_pair(p, calibs_map[key])
                matched += 1

        self.tree.delete(*self.tree.get_children())
        for i, pair in enumerate(self.pairs):
            align_str = f"X:{pair.align_dx:+d} Y:{pair.align_dy:+d} px" if (pair.align_dx != 0 or pair.align_dy != 0) else "Aligné (0,0)"
            status_str = "💾 Calibré" if getattr(pair, "calibrated", False) else "⚡ Auto"
            self.tree.insert("", "end", values=(
                i + 1,
                pair.left_path.name,
                pair.right_path.name,
                f"{pair.sync_time_left:.3f}s",
                f"{pair.sync_time_right:.3f}s",
                f"{pair.offset_frames:+d} f ({pair.offset_frames / pair.fps:+.3f}s)",
                align_str,
                status_str
            ))

        self.current_pair_idx = 0
        if self.tree.get_children():
            self.tree.selection_set(self.tree.get_children()[0])
            self._on_pair_selected(None)

        self._update_calib_summary()
        self.launch_btn.config(text=f"🚀 Lancer tout le montage ({len(self.pairs)} paires)")
        self.status_var.set(f"✓ {len(self.pairs)} paire(s) chargée(s). {matched} calage(s) pré-enregistré(s) restauré(s).")

    def _perform_save_calibrations(self) -> list[Path]:
        self._save_calib_timer = None
        if not self.pairs:
            return []
        calibs_dict = {f"{p.left_path.name}___{p.right_path.name}": pair_to_calib_dict(p) for p in self.pairs}
        saved_files = []
        if save_calibrations_to_file(calibs_dict, GLOBAL_CALIBRATIONS_FILE):
            saved_files.append(GLOBAL_CALIBRATIONS_FILE)

        out_str = self.out_dir_var.get().strip()
        if out_str:
            p_out = Path(out_str)
            d_out = p_out if (p_out.is_dir() or not p_out.suffix) else p_out.parent
            if d_out.exists():
                out_f = d_out / CALIBRATIONS_FILENAME
                if save_calibrations_to_file(calibs_dict, out_f):
                    saved_files.append(out_f)

        left_str = self.left_dir_var.get().strip()
        if left_str:
            p_l = Path(left_str)
            d_l = p_l if p_l.is_dir() else p_l.parent
            if d_l.exists() and os.access(d_l, os.W_OK):
                left_f = d_l / CALIBRATIONS_FILENAME
                if save_calibrations_to_file(calibs_dict, left_f):
                    saved_files.append(left_f)

        return saved_files

    def _save_calibrations_auto(self) -> None:
        if getattr(self, "_save_calib_timer", None):
            self.root.after_cancel(self._save_calib_timer)
        self._save_calib_timer = self.root.after(350, self._perform_save_calibrations)

    def _manual_save_calibrations(self) -> None:
        if not self.pairs:
            messagebox.showwarning("Aucune paire", "Aucune paire chargée à enregistrer.")
            return
        saved_paths = self._perform_save_calibrations()

        # Si un fichier projet JSON a été chargé ou précédemment exporté, on le met également à jour directement
        if getattr(self, "_loaded_project_path", None) and self._loaded_project_path.exists():
            try:
                calibs_dict = {f"{p.left_path.name}___{p.right_path.name}": pair_to_calib_dict(p) for p in self.pairs}
                project_data = {
                    "version": "2.0",
                    "source_left": self.left_dir_var.get().strip(),
                    "source_right": self.right_dir_var.get().strip(),
                    "out_dir": self.out_dir_var.get().strip(),
                    "format": self.format_var.get(),
                    "bitrate_mbps": self.bitrate_var.get(),
                    "crop_percent": self.crop_percent_var.get(),
                    "keep_pre_clap": self.keep_pre_clap_var.get(),
                    "align_optique": self.align_optique_var.get(),
                    "calibrations": calibs_dict,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
                }
                with open(self._loaded_project_path, "w", encoding="utf-8") as fp:
                    json.dump(project_data, fp, indent=2, ensure_ascii=False)
                if self._loaded_project_path not in saved_paths:
                    saved_paths.append(self._loaded_project_path)
            except Exception as exc:
                logging.warning(f"Mise à jour du projet {self._loaded_project_path} : {exc}")

        count = sum(1 for p in self.pairs if getattr(p, "calibrated", False))
        paths_str = (chr(10) + "• ").join(str(p) for p in saved_paths)
        messagebox.showinfo("Calages enregistrés", f"{count}/{len(self.pairs)} paire(s) ont été enregistrées avec succès dans :{chr(10)}{chr(10)}• {paths_str}")
        self.status_var.set(f"✓ {count}/{len(self.pairs)} calages enregistrés avec succès.")

    def _load_known_calibrations(self) -> dict[str, dict]:
        merged = {}
        merged.update(load_calibrations_from_file(GLOBAL_CALIBRATIONS_FILE))
        left_str = self.left_dir_var.get().strip()
        if left_str:
            d_l = Path(left_str) if Path(left_str).is_dir() else Path(left_str).parent
            merged.update(load_calibrations_from_file(d_l / CALIBRATIONS_FILENAME))
        out_str = self.out_dir_var.get().strip()
        if out_str:
            p_out = Path(out_str)
            d_out = p_out if (p_out.is_dir() or not p_out.suffix) else p_out.parent
            merged.update(load_calibrations_from_file(d_out / CALIBRATIONS_FILENAME))
        if hasattr(self, "_loaded_project_calibs") and self._loaded_project_calibs:
            merged.update(self._loaded_project_calibs)
        return merged

    def _save_project_as(self) -> None:
        if not self.pairs:
            messagebox.showwarning("Aucune paire", "Aucune paire à sauvegarder.")
            return

        now_str = time.strftime("%Y%m%d_%H%M%S")
        init_file = f"projet_calages_3d_{now_str}.json"

        out_str = self.out_dir_var.get().strip()
        left_str = self.left_dir_var.get().strip()
        if out_str:
            p_out = Path(out_str)
            init_dir = str(p_out if (p_out.is_dir() or not p_out.suffix) else p_out.parent)
        elif left_str:
            p_l = Path(left_str)
            init_dir = str(p_l if p_l.is_dir() else p_l.parent)
        else:
            init_dir = None

        f = filedialog.asksaveasfilename(
            title="Enregistrer le Projet de Montage 3D (JSON)",
            defaultextension=".json",
            initialdir=init_dir,
            initialfile=init_file,
            filetypes=[("Projet JSON 3D", "*.json"), ("Tous fichiers", "*.*")]
        )
        if not f:
            return
        p_path = Path(f)
        self._loaded_project_path = p_path
        calibs_dict = {f"{p.left_path.name}___{p.right_path.name}": pair_to_calib_dict(p) for p in self.pairs}
        project_data = {
            "version": "2.0",
            "source_left": self.left_dir_var.get().strip(),
            "source_right": self.right_dir_var.get().strip(),
            "out_dir": self.out_dir_var.get().strip(),
            "format": self.format_var.get(),
            "bitrate_mbps": self.bitrate_var.get(),
            "crop_percent": self.crop_percent_var.get(),
            "keep_pre_clap": self.keep_pre_clap_var.get(),
            "align_optique": self.align_optique_var.get(),
            "calibrations": calibs_dict,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        try:
            with open(p_path, "w", encoding="utf-8") as fp:
                json.dump(project_data, fp, indent=2, ensure_ascii=False)
            messagebox.showinfo("Projet sauvegardé", f"Projet et calibrages sauvegardés avec succès dans :{chr(10)}{p_path.name}")
        except Exception as e:
            messagebox.showerror("Erreur de sauvegarde", f"Impossible d'écrire le fichier projet :{chr(10)}{e}")

    def _load_project_file_dialog(self) -> None:
        f = filedialog.askopenfilename(
            title="Charger un Projet ou Calibrage (JSON)",
            filetypes=[("Fichier JSON", "*.json"), ("Tous fichiers", "*.*")]
        )
        if not f:
            return
        p_path = Path(f)
        self._loaded_project_path = p_path
        try:
            with open(p_path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except Exception as e:
            messagebox.showerror("Erreur de lecture", f"Impossible de lire le fichier JSON :{chr(10)}{e}")
            return

        calibs_map = data.get("calibrations", data if isinstance(data, dict) else {})
        self._loaded_project_calibs = calibs_map
        if "source_left" in data and data["source_left"]:
            self.left_dir_var.set(data["source_left"])
        if "source_right" in data and data["source_right"]:
            self.right_dir_var.set(data["source_right"])
        if "out_dir" in data and data["out_dir"]:
            self.out_dir_var.set(data["out_dir"])
        if "format" in data and data["format"]:
            self.format_var.set(data["format"])
        if "bitrate_mbps" in data and data["bitrate_mbps"]:
            self.bitrate_var.set(str(data["bitrate_mbps"]))
        if "crop_percent" in data and data["crop_percent"]:
            self.crop_percent_var.set(int(data["crop_percent"]))
        if "keep_pre_clap" in data:
            self.keep_pre_clap_var.set(bool(data["keep_pre_clap"]))
            self.cut_at_clap_var.set(not self.keep_pre_clap_var.get())
        if "align_optique" in data:
            self.align_optique_var.set(bool(data["align_optique"]))

        if self.pairs:
            applied = 0
            for p in self.pairs:
                k = f"{p.left_path.name}___{p.right_path.name}"
                if k in calibs_map:
                    apply_calib_to_pair(p, calibs_map[k])
                    applied += 1
            self._refresh_tree_display()
            self._update_calib_summary()
            self._refresh_cuts_ui()
            self._perform_save_calibrations()
            messagebox.showinfo("Calibrages appliqués", f"{applied} paire(s) ont été mises à jour avec les calages du fichier JSON.")
        else:
            self._scan_and_pair()

    def _reset_current_pair_calib(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            messagebox.showwarning("Aucune paire", "Veuillez sélectionner une paire dans la liste.")
            return
        pair = self.pairs[self.current_pair_idx]
        ans = messagebox.askyesno("Réinitialiser le calage", f"Réinitialiser le calage de la paire #{self.current_pair_idx+1} et relancer la détection automatique ?")
        if not ans:
            return
        pair.calibrated = False
        self.status_var.set(f"Recalcul automatique de la paire #{self.current_pair_idx+1}...")

        def worker():
            pair.auto_sync()
            if self.align_optique_var.get():
                pair.auto_align(crop_factor=self._get_crop_factor())
            def done():
                self._update_tree_row(pair)
                self._update_sync_l_time_label()
                self._update_sync_r_time_label()
                self._update_offset_labels()
                self._update_optical_labels()
                self._update_calib_summary()
                self._draw_waveforms()
                self._schedule_left_thumb_update()
                self._schedule_right_thumb_update()
                self._schedule_anaglyph_update()
                self.status_var.set(f"Paire #{self.current_pair_idx+1} réinitialisée.")
            self.root.after(0, done)
        threading.Thread(target=worker, daemon=True).start()

    def _update_calib_summary(self) -> None:
        if not hasattr(self, "calib_summary_lbl"):
            return
        if not self.pairs:
            self.calib_summary_lbl.config(text="")
            return
        nb = sum(1 for p in self.pairs if getattr(p, "calibrated", False))
        tot = len(self.pairs)
        if nb == tot and tot > 0:
            self.calib_summary_lbl.config(text=f"✓ Toutes les paires sont calibrées ({nb}/{tot})", foreground="#16a34a")
        else:
            self.calib_summary_lbl.config(text=f"💾 {nb}/{tot} paire(s) calibrée(s)", foreground="#0284c7")

    def _refresh_tree_display(self) -> None:
        for idx, item_id in enumerate(self.tree.get_children()):
            if idx < len(self.pairs):
                pair = self.pairs[idx]
                align_str = f"X:{pair.align_dx:+d} Y:{pair.align_dy:+d} px" if (pair.align_dx != 0 or pair.align_dy != 0) else "Aligné (0,0)"
                status_str = "💾 Calibré" if getattr(pair, "calibrated", False) else "Auto"
                self.tree.item(item_id, values=(
                    idx + 1,
                    pair.left_path.name,
                    pair.right_path.name,
                    f"{pair.sync_time_left:.3f}s",
                    f"{pair.sync_time_right:.3f}s",
                    f"{pair.offset_frames:+d} f ({pair.offset_frames / pair.fps:+.3f}s)",
                    align_str,
                    status_str
                ))

    def _update_tree_row(self, pair: SbSPairItem) -> None:
        selected = self.tree.selection()
        if selected:
            vals = list(self.tree.item(selected[0], "values"))
            vals[3] = f"{pair.sync_time_left:.3f}s"
            vals[4] = f"{pair.sync_time_right:.3f}s"
            vals[5] = f"{pair.offset_frames:+d} f ({pair.offset_frames / pair.fps:+.3f}s)"
            vals[6] = f"X:{pair.align_dx:+d} Y:{pair.align_dy:+d} px" if (pair.align_dx != 0 or pair.align_dy != 0) else "Aligné (0,0)"
            vals[7] = "💾 Calibré" if getattr(pair, "calibrated", False) else "Auto"
            self.tree.item(selected[0], values=vals)

    def _on_pair_selected(self, _) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        item_values = self.tree.item(selected[0], "values")
        if not item_values:
            return
        idx = int(item_values[0]) - 1
        self.current_pair_idx = idx
        pair = self.pairs[self.current_pair_idx]

        # Calculer la durée du montage résultant
        cut_at_clap = not self.keep_pre_clap_var.get()
        start_l, start_r, res_dur, clap_in_m = pair.get_montage_params(cut_at_clap=cut_at_clap)
        max_slider = max(5.0, res_dur if res_dur > 0 else pair.max_video_duration())
        self.time_slider.configure(to=max_slider)

        t_insp = getattr(pair, "inspection_time", None)
        if t_insp is None or t_insp < 0:
            t_insp = 0.0
            pair.inspection_time = 0.0
        self.resulting_time = min(max_slider, t_insp)

        self._updating_slider = True
        try:
            self.time_slider.set(self.resulting_time)
            self.jump_time_var.set(f"{self.resulting_time:.2f}")
        finally:
            self._updating_slider = False

        if hasattr(self, "sample_btn"):
            dur = int(round(self._get_sample_duration()))
            self.sample_btn.config(text=f"🧪 Tester l'échantillon ({dur}s) (Paire #{idx+1})")

        self._update_sync_l_time_label()
        self._update_sync_r_time_label()
        self._update_offset_labels()
        self._update_optical_labels()
        self._update_inspect_time_label()
        self._refresh_cuts_ui()
        self._draw_waveforms()
        self._schedule_left_thumb_update()
        self._schedule_right_thumb_update()
        self._schedule_anaglyph_update()

    # --------------------------------------------------------------------------
    # ZONE 2 : SYNCHRONISATION TEMPORELLE (AUDIO & VIGNETTES INDÉPENDANTES)
    # --------------------------------------------------------------------------
    def _draw_waveforms(self) -> None:
        self._draw_waveform_l()
        self._draw_waveform_r()

    def _draw_waveform_l(self) -> None:
        if not hasattr(self, "waveform_canvas_l"):
            return
        self.waveform_canvas_l.delete("all")
        W = self.waveform_canvas_l.winfo_width()
        if W <= 1:
            W = 420
        H = 85
        center_x = W // 2
        px_per_s = self.waveform_zoom

        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.waveform_canvas_l.create_text(center_x, H // 2, text="Sélectionnez une paire", fill="#64748b", font=("Helvetica", 9))
            return

        pair = self.pairs[self.current_pair_idx]
        span_s = (W - center_x) / px_per_s
        needed_t = pair.sync_time_left + span_s + 0.5
        if needed_t > pair.loaded_duration_left:
            pair.ensure_audio_loaded_up_to(needed_t, camera="left")

        sr = 16000
        base_y = 38
        samples = pair.audio_samples_left
        sync_t = pair.sync_time_left

        if samples:
            pts = [0, base_y]
            step = 3
            for x in range(0, W + 1, step):
                t_s = sync_t + (x - center_x) / px_per_s
                idx_s = max(0, int(t_s * sr))
                idx_e = min(len(samples), int((t_s + (step / px_per_s)) * sr))
                val = max(abs(c) for c in samples[idx_s:idx_e]) if idx_s < idx_e else 0.0
                h = min(26, int(val * 30.0))
                pts.extend([x, base_y - h, x, base_y + h, x, base_y])
            pts.extend([W, base_y])
            self.waveform_canvas_l.create_line(pts, fill="#38bdf8", width=1)

        # Graduations de l'axe audio
        tick_interval = 1.0 if px_per_s < 350 else 0.5
        t_left_vis = sync_t - (center_x / px_per_s)
        t_right_vis = sync_t + ((W - center_x) / px_per_s)
        first_tick = math.floor(t_left_vis / tick_interval) * tick_interval
        t_curr = first_tick
        while t_curr <= t_right_vis:
            if t_curr >= 0:
                tx = center_x + (t_curr - sync_t) * px_per_s
                if 0 <= tx <= W:
                    is_main = abs(t_curr - round(t_curr)) < 1e-4
                    tick_len = 5 if is_main else 3
                    self.waveform_canvas_l.create_line(tx, H - tick_len, tx, H, fill="#475569")
                    if is_main and abs(tx - center_x) > 20:
                        self.waveform_canvas_l.create_text(tx, H - 9, anchor="center", text=f"{int(round(t_curr))}s", fill="#94a3b8", font=("Helvetica", 7))
            t_curr += tick_interval

        # Repère rouge central
        self.waveform_canvas_l.create_line(center_x, 0, center_x, H, fill="#ef4444", width=2)
        self.waveform_canvas_l.create_polygon(center_x - 4, 0, center_x + 4, 0, center_x, 6, fill="#ef4444", outline="")

    def _draw_waveform_r(self) -> None:
        if not hasattr(self, "waveform_canvas_r"):
            return
        self.waveform_canvas_r.delete("all")
        W = self.waveform_canvas_r.winfo_width()
        if W <= 1:
            W = 420
        H = 85
        center_x = W // 2
        px_per_s = self.waveform_zoom

        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.waveform_canvas_r.create_text(center_x, H // 2, text="Sélectionnez une paire", fill="#64748b", font=("Helvetica", 9))
            return

        pair = self.pairs[self.current_pair_idx]
        span_s = (W - center_x) / px_per_s
        needed_t = pair.sync_time_right + span_s + 0.5
        if needed_t > pair.loaded_duration_right:
            pair.ensure_audio_loaded_up_to(needed_t, camera="right")

        sr = 16000
        base_y = 38
        samples = pair.audio_samples_right
        sync_t = pair.sync_time_right

        if samples:
            pts = [0, base_y]
            step = 3
            for x in range(0, W + 1, step):
                t_s = sync_t + (x - center_x) / px_per_s
                idx_s = max(0, int(t_s * sr))
                idx_e = min(len(samples), int((t_s + (step / px_per_s)) * sr))
                val = max(abs(c) for c in samples[idx_s:idx_e]) if idx_s < idx_e else 0.0
                h = min(26, int(val * 30.0))
                pts.extend([x, base_y - h, x, base_y + h, x, base_y])
            pts.extend([W, base_y])
            self.waveform_canvas_r.create_line(pts, fill="#fbbf24", width=1)

        # Graduations de l'axe audio
        tick_interval = 1.0 if px_per_s < 350 else 0.5
        t_left_vis = sync_t - (center_x / px_per_s)
        t_right_vis = sync_t + ((W - center_x) / px_per_s)
        first_tick = math.floor(t_left_vis / tick_interval) * tick_interval
        t_curr = first_tick
        while t_curr <= t_right_vis:
            if t_curr >= 0:
                tx = center_x + (t_curr - sync_t) * px_per_s
                if 0 <= tx <= W:
                    is_main = abs(t_curr - round(t_curr)) < 1e-4
                    tick_len = 5 if is_main else 3
                    self.waveform_canvas_r.create_line(tx, H - tick_len, tx, H, fill="#57534e")
                    if is_main and abs(tx - center_x) > 20:
                        self.waveform_canvas_r.create_text(tx, H - 9, anchor="center", text=f"{int(round(t_curr))}s", fill="#a8a29e", font=("Helvetica", 7))
            t_curr += tick_interval

        # Repère rouge central
        self.waveform_canvas_r.create_line(center_x, 0, center_x, H, fill="#ef4444", width=2)
        self.waveform_canvas_r.create_polygon(center_x - 4, 0, center_x + 4, 0, center_x, 6, fill="#ef4444", outline="")

    # Interactions souris sur Onde Gauche (Affecte UNIQUEMENT Gauche)
    def _on_click_waveform_l(self, event):
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        self._drag_start_x_l = event.x
        W = self.waveform_canvas_l.winfo_width()
        center_x = W // 2
        dt = (event.x - center_x) / self.waveform_zoom
        if abs(dt) > 0.002:
            self._step_sync_left(dt)

    def _on_drag_waveform_l(self, event):
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        dx = event.x - getattr(self, "_drag_start_x_l", event.x)
        if dx == 0:
            return
        self._drag_start_x_l = event.x
        dt = -dx / self.waveform_zoom
        self._step_sync_left(dt)

    def _on_release_waveform_l(self, event):
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        self._update_tree_row(pair)
        self._save_calibrations_auto()

    # Interactions souris sur Onde Droite (Affecte UNIQUEMENT Droite)
    def _on_click_waveform_r(self, event):
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        self._drag_start_x_r = event.x
        W = self.waveform_canvas_r.winfo_width()
        center_x = W // 2
        dt = (event.x - center_x) / self.waveform_zoom
        if abs(dt) > 0.002:
            self._step_sync_right(dt)

    def _on_drag_waveform_r(self, event):
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        dx = event.x - getattr(self, "_drag_start_x_r", event.x)
        if dx == 0:
            return
        self._drag_start_x_r = event.x
        dt = -dx / self.waveform_zoom
        self._step_sync_right(dt)

    def _on_release_waveform_r(self, event):
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        self._update_tree_row(pair)
        self._save_calibrations_auto()

    def _step_sync_left(self, delta_s: float) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        max_dur = pair.get_duration_left()
        pair.sync_time_left = max(0.0, min(max_dur, pair.sync_time_left + delta_s))
        pair.clap_time_left = pair.sync_time_left
        pair.calibrated = True

        self._draw_waveform_l()
        self._update_sync_l_time_label()
        self._update_offset_labels()
        self._schedule_left_thumb_update()
        self._update_inspect_time_label()
        self._refresh_cuts_ui()
        self._schedule_anaglyph_update()

    def _step_sync_right(self, delta_s: float) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        max_dur = pair.get_duration_right()
        pair.sync_time_right = max(0.0, min(max_dur, pair.sync_time_right + delta_s))
        pair.clap_time_right = pair.sync_time_right
        pair.calibrated = True

        self._draw_waveform_r()
        self._update_sync_r_time_label()
        self._update_offset_labels()
        self._schedule_right_thumb_update()
        self._update_inspect_time_label()
        self._refresh_cuts_ui()
        self._schedule_anaglyph_update()

    def _adjust_offset(self, delta_frames: int) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        dt = -delta_frames / pair.fps
        self._step_sync_right(dt)
        self._update_tree_row(pair)
        self._save_calibrations_auto()

    def _detect_clap_left(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        self.status_var.set("Détection du clap sonore sur la Caméra Gauche...")
        def worker():
            if not pair.audio_samples_left:
                pair.audio_samples_left = extract_audio_chunk(pair.left_path, start_s=0.0, duration_s=10.0)
            clap_t = detect_clap_time(pair.audio_samples_left)
            def done():
                pair.sync_time_left = clap_t
                pair.clap_time_left = clap_t
                pair.calibrated = True
                self._draw_waveform_l()
                self._update_sync_l_time_label()
                self._update_offset_labels()
                self._schedule_left_thumb_update()
                self._update_tree_row(pair)
                self._save_calibrations_auto()
                self.status_var.set(f"Clap Gauche détecté à {clap_t:.3f}s")
            self.root.after(0, done)
        threading.Thread(target=worker, daemon=True).start()

    def _detect_clap_right(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        self.status_var.set("Détection du clap sonore sur la Caméra Droite...")
        def worker():
            if not pair.audio_samples_right:
                pair.audio_samples_right = extract_audio_chunk(pair.right_path, start_s=0.0, duration_s=10.0)
            clap_t = detect_clap_time(pair.audio_samples_right)
            def done():
                pair.sync_time_right = clap_t
                pair.clap_time_right = clap_t
                pair.calibrated = True
                self._draw_waveform_r()
                self._update_sync_r_time_label()
                self._update_offset_labels()
                self._schedule_right_thumb_update()
                self._update_tree_row(pair)
                self._save_calibrations_auto()
                self.status_var.set(f"Clap Droit détecté à {clap_t:.3f}s")
            self.root.after(0, done)
        threading.Thread(target=worker, daemon=True).start()

    def _detect_both_claps(self) -> None:
        self._detect_clap_left()
        self._detect_clap_right()

    def _zoom_in_audio(self) -> None:
        self.waveform_zoom = min(1200.0, self.waveform_zoom * 1.35)
        self._draw_waveforms()

    def _zoom_out_audio(self) -> None:
        self.waveform_zoom = max(60.0, self.waveform_zoom / 1.35)
        self._draw_waveforms()

    def _update_sync_l_time_label(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        p = self.pairs[self.current_pair_idx]
        f = int(round(p.sync_time_left * p.fps))
        self.sync_l_time_lbl.config(text=f"Clap G : {p.sync_time_left:.3f}s (f #{f})")

    def _update_sync_r_time_label(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        p = self.pairs[self.current_pair_idx]
        f = int(round(p.sync_time_right * p.fps))
        self.sync_r_time_lbl.config(text=f"Clap D : {p.sync_time_right:.3f}s (f #{f})")

    def _update_offset_labels(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.offset_label.config(text="🎯 Décalage Relatif : [Sélectionnez une paire]")
            return
        p = self.pairs[self.current_pair_idx]
        diff_s = p.sync_time_left - p.sync_time_right
        f_diff = p.offset_frames
        self.offset_label.config(
            text=f"🎯 Décalage Relatif : ΔT = {diff_s:+.3f}s ({f_diff:+d} frames à {p.fps:.0f} FPS)"
        )

    # Extraction indépendante des vignettes du clap
    def _schedule_left_thumb_update(self) -> None:
        if getattr(self, "_thumb_timer_l", None):
            self.root.after_cancel(self._thumb_timer_l)
        self._thumb_timer_l = self.root.after(80, self._update_left_thumb)

    def _update_left_thumb(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        t = pair.sync_time_left
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        thumb_path = CACHE_DIR / f"thumb_sync_L_{pair.left_path.stem}.jpg"

        def worker():
            ok = extract_frame_thumbnail(pair.left_path, t, thumb_path)
            if ok and thumb_path.exists():
                try:
                    img = Image.open(thumb_path)
                    img.thumbnail((440, 248))
                    tk_img = ImageTk.PhotoImage(img)
                    def apply():
                        self._tk_img_sync_l = tk_img
                        self.left_thumb_lbl.config(image=self._tk_img_sync_l, text="", height=0)
                        self.root.update_idletasks()
                        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
                    self.root.after(0, apply)
                except Exception as e:
                    logging.warning(f"Thumb L error: {e}")
        threading.Thread(target=worker, daemon=True).start()

    def _schedule_right_thumb_update(self) -> None:
        if getattr(self, "_thumb_timer_r", None):
            self.root.after_cancel(self._thumb_timer_r)
        self._thumb_timer_r = self.root.after(80, self._update_right_thumb)

    def _update_right_thumb(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        t = pair.sync_time_right
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        thumb_path = CACHE_DIR / f"thumb_sync_R_{pair.right_path.stem}.jpg"

        def worker():
            ok = extract_frame_thumbnail(pair.right_path, t, thumb_path)
            if ok and thumb_path.exists():
                try:
                    img = Image.open(thumb_path)
                    img.thumbnail((440, 248))
                    tk_img = ImageTk.PhotoImage(img)
                    def apply():
                        self._tk_img_sync_r = tk_img
                        self.right_thumb_lbl.config(image=self._tk_img_sync_r, text="", height=0)
                        self.root.update_idletasks()
                        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
                    self.root.after(0, apply)
                except Exception as e:
                    logging.warning(f"Thumb R error: {e}")
        threading.Thread(target=worker, daemon=True).start()

    # --------------------------------------------------------------------------
    # ZONE 3 : ALIGNEMENT OPTIQUE STÉRÉOSCOPIQUE 3D & AXE DU TEMPS RÉSULTANT
    # --------------------------------------------------------------------------
    def _on_timeline_slider_moved(self, val_str: str) -> None:
        if getattr(self, "_updating_slider", False):
            return
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        try:
            target_t = float(val_str)
            self.resulting_time = max(0.0, target_t)
            pair = self.pairs[self.current_pair_idx]
            pair.inspection_time = self.resulting_time
            self.jump_time_var.set(f"{self.resulting_time:.2f}")
            self._update_inspect_time_label()
            self._draw_cut_timeline()
            self._schedule_anaglyph_update()
            self._save_calibrations_auto()
        except ValueError:
            pass

    def _adjust_resulting_time(self, delta_s: float) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        new_t = max(0.0, self.resulting_time + delta_s)
        self._updating_slider = True
        try:
            self.time_slider.set(new_t)
            self.resulting_time = new_t
            pair = self.pairs[self.current_pair_idx]
            pair.inspection_time = new_t
            self.jump_time_var.set(f"{new_t:.2f}")
        finally:
            self._updating_slider = False
        self._update_inspect_time_label()
        self._draw_cut_timeline()
        self._schedule_anaglyph_update()
        self._save_calibrations_auto()

    def _jump_to_clap(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        p = self.pairs[self.current_pair_idx]
        cut_at_clap = not self.keep_pre_clap_var.get()
        start_l, start_r, res_dur, clap_in_m = p.get_montage_params(cut_at_clap=cut_at_clap)
        self._adjust_resulting_time(clap_in_m - self.resulting_time)

    def _on_jump_to_time(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        p = self.pairs[self.current_pair_idx]
        cut_at_clap = not self.keep_pre_clap_var.get()
        start_l, start_r, res_dur, clap_in_m = p.get_montage_params(cut_at_clap=cut_at_clap)
        txt = self.jump_time_var.get().strip().replace(",", ".")
        try:
            if txt.startswith("-"):
                # Saisie négative : interprétée comme X secondes avant le clap (ex: -2.5s)
                t = float(txt)
                target_t = max(0.0, clap_in_m + t)
            else:
                parsed = parse_timecode_str(txt, max_duration=res_dur)
                if parsed is None:
                    raise ValueError("Format invalide")
                target_t = min(res_dur, max(0.0, parsed))
            self._adjust_resulting_time(target_t - self.resulting_time)
        except ValueError:
            messagebox.showwarning(
                "Valeur invalide",
                "Veuillez saisir un temps valide (ex: 12.5, 02:15, ou -2.0 pour 2s avant clap)."
            )

    def _update_inspect_time_label(self) -> None:
        if not hasattr(self, "inspect_label"):
            return
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.inspect_label.config(text="")
            return
        p = self.pairs[self.current_pair_idx]
        cut_at_clap = not self.keep_pre_clap_var.get()
        start_l, start_r, res_dur, clap_in_m = p.get_montage_params(cut_at_clap=cut_at_clap)
        total_d = max(0.0, res_dur)
        t_cur = self.resulting_time
        in_cut = any(s <= t_cur <= e for s, e in normalize_cut_intervals(getattr(p, "cut_intervals", []), max_duration=total_d))
        cut_badge = " [✂️ TRONQUÉ]" if in_cut else ""
        fg_color = "#dc2626" if in_cut else "#0369a1"
        if cut_at_clap:
            self.inspect_label.config(
                text=f"t = {format_timecode_mmss(t_cur)} ({t_cur:.2f}s / {format_timecode_mmss(total_d)}){cut_badge}",
                foreground=fg_color
            )
        else:
            diff_clap = t_cur - clap_in_m
            if abs(diff_clap) < 0.04:
                clap_pos_str = "🎯 Au clap"
            elif diff_clap < 0:
                clap_pos_str = f"◀ {abs(diff_clap):.2f}s avant clap"
            else:
                clap_pos_str = f"▶ +{diff_clap:.2f}s après clap"
            self.inspect_label.config(
                text=f"t = {format_timecode_mmss(t_cur)} ({t_cur:.2f}s) [{clap_pos_str} | {format_timecode_mmss(total_d)}]{cut_badge}",
                foreground=fg_color
            )

    def _get_sample_duration(self) -> float:
        try:
            val = float(str(self.sample_duration_var.get()).strip().replace(",", "."))
            return max(1.0, min(300.0, val))
        except Exception:
            return 10.0

    def _on_sample_duration_changed(self) -> None:
        dur = int(round(self._get_sample_duration()))
        self.settings["sample_duration_s"] = dur
        self._save_current_settings()
        if hasattr(self, "sample_btn"):
            idx_str = f" (Paire #{self.current_pair_idx+1})" if (hasattr(self, "current_pair_idx") and self.current_pair_idx >= 0) else ""
            self.sample_btn.config(text=f"🧪 Tester l'échantillon ({dur}s){idx_str}")

    def _toggle_anaglyph_view(self) -> None:
        self._save_current_settings()
        if self.show_anaglyph_var.get():
            self.anaglyph_canvas.configure(height=460)
            self._schedule_anaglyph_update()
        else:
            self.anaglyph_canvas.delete("all")
            self.anaglyph_canvas.configure(height=90)
            cw = max(400, self.anaglyph_canvas.winfo_width())
            self.anaglyph_canvas.create_text(
                cw // 2, 45,
                text="[Viseur Anaglyphe désactivé]",
                fill="#94a3b8",
                font=("Helvetica", 10)
            )

    def _on_anaglyph_options_changed(self) -> None:
        self._save_current_settings()
        if self._crop_img_l is not None and self._crop_img_r is not None:
            self._render_anaglyph_from_cache()
        else:
            self._schedule_anaglyph_update()

    def _is_zoomed(self) -> bool:
        rx0, ry0, rx1, ry1 = self._zoom_rect
        return (rx0 > 0.001) or (ry0 > 0.001) or (rx1 < 0.999) or (ry1 < 0.999)

    def _update_zoom_ui_state(self) -> None:
        if not hasattr(self, "zoom_info_lbl") or not hasattr(self, "reset_zoom_btn"):
            return
        if self._is_zoomed():
            rx0, ry0, rx1, ry1 = self._zoom_rect
            zw_pct = max(1, int(round((rx1 - rx0) * 100)))
            zh_pct = max(1, int(round((ry1 - ry0) * 100)))
            zoom_factor = 1.0 / max(0.01, max(rx1 - rx0, ry1 - ry0))
            if self._anaglyph_disp_bbox is not None:
                _, _, _, _, bx0, by0, bw, bh, _, _ = self._anaglyph_disp_bbox
                self.zoom_info_lbl.config(
                    text=f"🔍 Zoom actif : {bw}×{bh} px (×{zoom_factor:.1f}) — Tracez une diagonale pour zoomer plus | Clic droit ou bouton pour dézoomer",
                    foreground="#0284c7"
                )
            else:
                self.zoom_info_lbl.config(
                    text=f"🔍 Zoom actif ({zw_pct}%×{zh_pct}%, ×{zoom_factor:.1f}) — Clic droit ou bouton pour dézoomer",
                    foreground="#0284c7"
                )
            self.reset_zoom_btn.config(state="normal")
        else:
            self.zoom_info_lbl.config(
                text="🔍 Vue entière (100%) — Tracez la diagonale d'un rectangle sur l'image pour zoomer",
                foreground="#0369a1"
            )
            self.reset_zoom_btn.config(state="disabled")

    def _reset_anaglyph_zoom(self) -> None:
        self._zoom_rect = (0.0, 0.0, 1.0, 1.0)
        self._rect_drag_start = None
        if hasattr(self, "anaglyph_canvas"):
            self.anaglyph_canvas.delete("zoom_rect_overlay")
        self._update_zoom_ui_state()
        if self._crop_img_l is not None and self._crop_img_r is not None:
            self._render_anaglyph_from_cache()
        else:
            self._schedule_anaglyph_update()

    def _on_anaglyph_mouse_down(self, event) -> None:
        if not self.show_anaglyph_var.get() or self._anaglyph_disp_bbox is None:
            return
        self._rect_drag_start = (int(event.x), int(event.y))
        self.anaglyph_canvas.delete("zoom_rect_overlay")

    def _on_anaglyph_mouse_drag(self, event) -> None:
        if self._rect_drag_start is None or self._anaglyph_disp_bbox is None:
            return
        x0, y0 = self._rect_drag_start
        x1, y1 = int(event.x), int(event.y)
        self.anaglyph_canvas.delete("zoom_rect_overlay")
        # Rectangle de sélection + diagonale tracée par l'utilisateur
        self.anaglyph_canvas.create_rectangle(
            x0, y0, x1, y1,
            outline="#38bdf8",
            width=2,
            dash=(6, 3),
            tags="zoom_rect_overlay"
        )
        self.anaglyph_canvas.create_line(
            x0, y0, x1, y1,
            fill="#fbbf24",
            width=1,
            dash=(3, 3),
            tags="zoom_rect_overlay"
        )

    def _on_anaglyph_mouse_up(self, event) -> None:
        if self._rect_drag_start is None or self._anaglyph_disp_bbox is None:
            return
        x0, y0 = self._rect_drag_start
        x1, y1 = int(event.x), int(event.y)
        self._rect_drag_start = None
        self.anaglyph_canvas.delete("zoom_rect_overlay")

        # Ignorer un simple clic (moins de 10 px de diagonale horizontale/verticale)
        if abs(x1 - x0) < 10 or abs(y1 - y0) < 10:
            return

        img_x0, img_y0, disp_w, disp_h, bx0, by0, bw, bh, W, H = self._anaglyph_disp_bbox
        if disp_w <= 1 or disp_h <= 1 or W <= 1 or H <= 1:
            return

        cx_min, cx_max = min(x0, x1), max(x0, x1)
        cy_min, cy_max = min(y0, y1), max(y0, y1)

        u0 = max(0.0, min(1.0, (cx_min - img_x0) / float(disp_w)))
        v0 = max(0.0, min(1.0, (cy_min - img_y0) / float(disp_h)))
        u1 = max(0.0, min(1.0, (cx_max - img_x0) / float(disp_w)))
        v1 = max(0.0, min(1.0, (cy_max - img_y0) / float(disp_h)))

        if self.anaglyph_mode_var.get() == "side_by_side":
            mid_u = 0.5 * (u0 + u1)
            if mid_u < 0.5:
                u0, u1 = max(0.0, min(1.0, u0 * 2.0)), max(0.0, min(1.0, u1 * 2.0))
            else:
                u0, u1 = max(0.0, min(1.0, (u0 - 0.5) * 2.0)), max(0.0, min(1.0, (u1 - 0.5) * 2.0))

        # Vérifier que le rectangle intersecte bien l'image d'au moins quelques pixels natifs
        if (u1 - u0) * bw < 8 or (v1 - v0) * bh < 8:
            return

        new_rx0 = max(0.0, min(1.0, (bx0 + u0 * bw) / float(W)))
        new_ry0 = max(0.0, min(1.0, (by0 + v0 * bh) / float(H)))
        new_rx1 = max(new_rx0 + 0.005, min(1.0, (bx0 + u1 * bw) / float(W)))
        new_ry1 = max(new_ry0 + 0.005, min(1.0, (by0 + v1 * bh) / float(H)))

        self._zoom_rect = (new_rx0, new_ry0, new_rx1, new_ry1)
        self._render_anaglyph_from_cache()

    def _render_anaglyph_from_cache(self) -> None:
        if not hasattr(self, "anaglyph_canvas") or not self.show_anaglyph_var.get():
            return
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        if self._crop_img_l is None or self._crop_img_r is None:
            return

        pair = self.pairs[self.current_pair_idx]
        mode = self.anaglyph_mode_var.get()
        dx = pair.align_dx
        dy = pair.align_dy

        anaglyph = make_anaglyph_crop(
            self._crop_img_l,
            self._crop_img_r,
            dx=dx,
            dy=dy,
            color_mode=mode,
            draw_crosshair=True,
            zoom_rect=self._zoom_rect,
        )
        bx0, by0, bw, bh, W, H = anaglyph.info.get(
            "crop_box",
            (0, 0, anaglyph.width, anaglyph.height, self._crop_img_l.width, self._crop_img_l.height),
        )

        cw = self.anaglyph_canvas.winfo_width()
        if cw <= 10:
            cw = 820
        ch = 460

        scale = min(cw / float(max(1, anaglyph.width)), ch / float(max(1, anaglyph.height)))
        disp_w = max(1, int(round(anaglyph.width * scale)))
        disp_h = max(1, int(round(anaglyph.height * scale)))

        resample_mode = Image.Resampling.NEAREST if scale >= 2.5 else Image.Resampling.BILINEAR
        resized = anaglyph.resize((disp_w, disp_h), resample_mode)
        self._anaglyph_tk = ImageTk.PhotoImage(resized)

        img_x0 = (cw - disp_w) // 2
        img_y0 = (ch - disp_h) // 2
        self._anaglyph_disp_bbox = (img_x0, img_y0, disp_w, disp_h, bx0, by0, bw, bh, W, H)

        self.anaglyph_canvas.delete("all")
        self.anaglyph_canvas.create_image(img_x0, img_y0, anchor="nw", image=self._anaglyph_tk)
        if self._is_zoomed():
            # Fin cadre bleu ciel indiquant qu'on visualise un rectangle zoomé
            self.anaglyph_canvas.create_rectangle(
                img_x0, img_y0, img_x0 + disp_w - 1, img_y0 + disp_h - 1,
                outline="#0284c7", width=2
            )
        self._update_zoom_ui_state()

    def _schedule_anaglyph_update(self) -> None:
        if getattr(self, "_anaglyph_timer", None):
            self.root.after_cancel(self._anaglyph_timer)
        self._anaglyph_timer = self.root.after(75, self._update_anaglyph_view)

    def _update_anaglyph_view(self) -> None:
        if not hasattr(self, "anaglyph_canvas") or not self.show_anaglyph_var.get():
            return
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.anaglyph_canvas.delete("all")
            cw = max(400, self.anaglyph_canvas.winfo_width())
            self.anaglyph_canvas.create_text(
                cw // 2, 230,
                text="[Sélectionnez une paire pour afficher l'anaglyphe 3D]",
                fill="#94a3b8",
                font=("Helvetica", 10)
            )
            return

        pair = self.pairs[self.current_pair_idx]
        cut_at_clap = not self.keep_pre_clap_var.get()
        start_l, start_r, res_dur, clap_in_m = pair.get_montage_params(cut_at_clap=cut_at_clap)
        t_l = max(0.0, min(pair.get_duration_left() - 0.1, start_l + self.resulting_time))
        t_r = max(0.0, min(pair.get_duration_right() - 0.1, start_r + self.resulting_time))

        cache_key = (str(pair.left_path), str(pair.right_path), round(t_l, 4), round(t_r, 4))
        if self._anaglyph_frame_cache_key == cache_key and self._crop_img_l is not None and self._crop_img_r is not None:
            self._render_anaglyph_from_cache()
            return

        self._anaglyph_req_id += 1
        req_id = self._anaglyph_req_id

        def worker():
            try:
                w_l, h_l, _ = get_video_properties(pair.left_path)
            except Exception:
                w_l, h_l = 3840, 2160
            full_l = extract_center_crop_rgb(pair.left_path, t_l, w_l, h_l, crop_factor=1.0)
            full_r = extract_center_crop_rgb(pair.right_path, t_r, w_l, h_l, crop_factor=1.0)

            if full_l is not None and full_r is not None:
                def apply():
                    if req_id != self._anaglyph_req_id:
                        return
                    self._crop_img_l = full_l
                    self._crop_img_r = full_r
                    self._anaglyph_frame_cache_key = cache_key
                    self._render_anaglyph_from_cache()
                    self.root.update_idletasks()
                    self.canvas.configure(scrollregion=self.canvas.bbox("all"))
                self.root.after(0, apply)
        threading.Thread(target=worker, daemon=True).start()

    def _auto_align_current_scene(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            messagebox.showwarning("Aucune paire", "Veuillez sélectionner une paire dans la liste.")
            return
        pair = self.pairs[self.current_pair_idx]
        cf = self._get_crop_factor()
        zoom_rect = self._zoom_rect if self._is_zoomed() else None
        cut_at_clap = not self.keep_pre_clap_var.get()
        start_l, start_r, _, _ = pair.get_montage_params(cut_at_clap=cut_at_clap)
        at_t = start_l + self.resulting_time
        zone_txt = "le rectangle zoomé" if zoom_rect else "la scène"
        self.status_var.set(f"Calcul de l'alignement optique 2D (X et Y) sur {zone_txt} à t={self.resulting_time:.2f}s...")

        def worker():
            pair.auto_align(at_timestamp=at_t, crop_factor=cf, crop_rect=zoom_rect)
            def done():
                self._update_optical_labels()
                self._update_tree_row(pair)
                self._render_anaglyph_from_cache()
                self._schedule_anaglyph_update()
                self._save_calibrations_auto()
                self.status_var.set(f"Alignement calculé : X={pair.align_dx:+d} px, Y={pair.align_dy:+d} px (confiance {pair.align_confidence*100:.0f}%)")
            self.root.after(0, done)
        threading.Thread(target=worker, daemon=True).start()

    def _adjust_optical_offset(self, dx: int, dy: int) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        pair.align_dx += dx
        pair.align_dy += dy
        pair.calibrated = True
        self._update_optical_labels()
        self._update_tree_row(pair)
        if self._crop_img_l is not None and self._crop_img_r is not None:
            self._render_anaglyph_from_cache()
        else:
            self._schedule_anaglyph_update()
        self._save_calibrations_auto()

    def _reset_optical_offset(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        pair.align_dx = 0
        pair.align_dy = 0
        pair.calibrated = True
        self._update_optical_labels()
        self._update_tree_row(pair)
        if self._crop_img_l is not None and self._crop_img_r is not None:
            self._render_anaglyph_from_cache()
        else:
            self._schedule_anaglyph_update()
        self._save_calibrations_auto()

    def _on_optical_key_adjust(self, dx: int, dy: int, event=None) -> str | None:
        focused = self.root.focus_get()
        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Spinbox", "TSpinbox", "Text"):
            return None
        self._adjust_optical_offset(dx, dy)
        return "break"

    def _update_optical_labels(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.align_label.config(text="🎯 Alignement Optique : [Sélectionnez une paire]", foreground="#64748b")
            return
        pair = self.pairs[self.current_pair_idx]
        conf_str = f" (Conf: {pair.align_confidence*100:.0f}%)" if pair.align_confidence > 0 else ""
        self.align_label.config(
            text=f"🎯 Alignement Optique : X: {pair.align_dx:+d} px  |  Y: {pair.align_dy:+d} px{conf_str}",
            foreground="#0284c7"
        )

    def _get_crop_factor(self) -> float:
        try:
            pct = int(self.crop_percent_var.get())
            pct = max(10, min(95, pct))
        except Exception:
            pct = 50
        return pct / 100.0

    def _on_crop_percent_changed(self) -> None:
        try:
            val = int(self.crop_percent_var.get())
            self.crop_percent_var.set(max(10, min(95, val)))
        except Exception:
            self.crop_percent_var.set(50)
        self._save_current_settings()
        self._schedule_anaglyph_update()

    def _on_align_optique_toggled(self) -> None:
        self._save_current_settings()
        self._update_optical_labels()
        self._schedule_anaglyph_update()

    def _on_keep_pre_clap_toggled(self) -> None:
        self.cut_at_clap_var.set(not self.keep_pre_clap_var.get())
        self._save_current_settings()
        if self.current_pair_idx >= 0 and self.current_pair_idx < len(self.pairs):
            p = self.pairs[self.current_pair_idx]
            cut_at_clap = not self.keep_pre_clap_var.get()
            start_l, start_r, res_dur, clap_in_m = p.get_montage_params(cut_at_clap=cut_at_clap)
            max_slider = max(5.0, res_dur if res_dur > 0 else p.max_video_duration())
            self.time_slider.configure(to=max_slider)
            self._update_inspect_time_label()
            self._refresh_cuts_ui()
            self._schedule_anaglyph_update()

    def _on_format_changed(self) -> None:
        self.full_sbs_var.set(self.format_var.get() == "full_sbs")
        self._save_current_settings()

    # --------------------------------------------------------------------------
    # ZONE 5 : DÉCOUPAGE — INTERVALLES DE TEMPS À TRONQUER AVANT ENCODAGE
    # --------------------------------------------------------------------------
    def _get_current_pair_res_dur(self) -> tuple[float, float]:
        """Retourne (res_dur, clap_in_m) pour la paire actuellement sélectionnée."""
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return 0.0, 0.0
        pair = self.pairs[self.current_pair_idx]
        cut_at_clap = not self.keep_pre_clap_var.get()
        _, _, res_dur, clap_in_m = pair.get_montage_params(cut_at_clap=cut_at_clap)
        if res_dur <= 0:
            res_dur = pair.max_video_duration()
        return max(0.0, res_dur), max(0.0, clap_in_m)

    def _set_cut_start_from_cursor(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        t_str = format_timecode_mmss(self.resulting_time)
        self.cut_start_var.set(t_str)
        self.status_var.set(f"📍 Début d'intervalle à tronquer fixé au curseur : {t_str} ({self.resulting_time:.2f}s)")

    def _set_cut_end_from_cursor(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        t_str = format_timecode_mmss(self.resulting_time)
        self.cut_end_var.set(t_str)
        self.status_var.set(f"📍 Fin d'intervalle à tronquer fixée au curseur : {t_str} ({self.resulting_time:.2f}s)")

    def _set_cut_end_to_max(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        res_dur, _ = self._get_current_pair_res_dur()
        t_str = format_timecode_mmss(res_dur)
        self.cut_end_var.set(t_str)
        self.status_var.set(f"⏭️ Fin d'intervalle fixée à la fin de la vidéo : {t_str} ({res_dur:.2f}s)")

    def _add_cut_interval(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            messagebox.showwarning("Aucune paire", "Veuillez d'abord sélectionner une paire dans la liste.")
            return
        pair = self.pairs[self.current_pair_idx]
        res_dur, _ = self._get_current_pair_res_dur()

        start_txt = self.cut_start_var.get().strip()
        end_txt = self.cut_end_var.get().strip()
        if not start_txt:
            start_txt = "0"
        if not end_txt:
            messagebox.showwarning(
                "Fin manquante",
                "Veuillez saisir l'instant de fin à tronquer (ex: 05:40, 340, ou cliquez sur '📍 Fin = curseur Zone 3 ]')."
            )
            return

        s_val = parse_timecode_str(start_txt, max_duration=res_dur)
        e_val = parse_timecode_str(end_txt, max_duration=res_dur)
        if s_val is None or e_val is None:
            messagebox.showwarning(
                "Format de temps invalide",
                "Format non reconnu. Exemples acceptés :\n"
                "• MM:SS ou MM:SS.xx (ex: 02:15 ou 02:15.50)\n"
                "• HH:MM:SS (ex: 01:05:30)\n"
                "• Secondes (ex: 135.5)\n"
                "• Mots-clés : 'debut' (0s) ou 'fin'"
            )
            return

        if e_val < s_val:
            s_val, e_val = e_val, s_val

        s_val = max(0.0, min(res_dur, s_val)) if res_dur > 0 else max(0.0, s_val)
        e_val = max(0.0, min(res_dur, e_val)) if res_dur > 0 else max(0.0, e_val)

        if e_val - s_val < 0.05:
            messagebox.showwarning(
                "Intervalle trop court",
                "La durée de l'intervalle à tronquer doit être d'au moins 0.05 seconde (Fin > Début)."
            )
            return

        candidate_list = list(getattr(pair, "cut_intervals", [])) + [(s_val, e_val)]
        merged = normalize_cut_intervals(candidate_list, max_duration=res_dur if res_dur > 0 else None)
        if res_dur > 0:
            total_cut = sum(e - s for s, e in merged)
            if total_cut >= res_dur - 0.1:
                messagebox.showwarning(
                    "Découpage complet impossible",
                    "Cet intervalle supprimerait 100% de la vidéo ! Veuillez conserver au moins une partie à encoder."
                )
                return

        pair.cut_intervals = merged
        pair.calibrated = True
        self._refresh_cuts_ui()
        self._update_inspect_time_label()
        self._update_tree_row(pair)
        self._update_calib_summary()
        self._save_calibrations_auto()
        self.status_var.set(
            f"✂️ Intervalle [{format_timecode_mmss(s_val)} → {format_timecode_mmss(e_val)}] "
            f"(-{format_timecode_mmss(e_val - s_val)}) ajouté aux parties à tronquer."
        )

    def _remove_selected_cut_interval(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        selected = self.cut_tree.selection()
        if not selected:
            messagebox.showinfo("Aucune sélection", "Sélectionnez d'abord une ligne dans la liste des intervalles à tronquer.")
            return
        res_dur, _ = self._get_current_pair_res_dur()
        norm_cuts = normalize_cut_intervals(getattr(pair, "cut_intervals", []), max_duration=res_dur if res_dur > 0 else None)
        indices_to_remove = set()
        for item_id in selected:
            vals = self.cut_tree.item(item_id, "values")
            if vals:
                try:
                    indices_to_remove.add(int(vals[0]) - 1)
                except ValueError:
                    pass
        pair.cut_intervals = [iv for i, iv in enumerate(norm_cuts) if i not in indices_to_remove]
        pair.calibrated = True
        self._refresh_cuts_ui()
        self._update_inspect_time_label()
        self._update_tree_row(pair)
        self._update_calib_summary()
        self._save_calibrations_auto()
        self.status_var.set(f"🗑️ {len(indices_to_remove)} intervalle(s) retiré(s) de la liste de découpage.")

    def _clear_cut_intervals(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        pair = self.pairs[self.current_pair_idx]
        if not getattr(pair, "cut_intervals", []):
            return
        if not messagebox.askyesno(
            "Effacer tous les découpages",
            f"Voulez-vous supprimer les {len(pair.cut_intervals)} intervalle(s) à tronquer et conserver 100% de la vidéo ?"
        ):
            return
        pair.cut_intervals = []
        pair.calibrated = True
        self._refresh_cuts_ui()
        self._update_inspect_time_label()
        self._update_tree_row(pair)
        self._update_calib_summary()
        self._save_calibrations_auto()
        self.status_var.set("🧹 Tous les intervalles à tronquer ont été effacés (100% de la vidéo conservée).")

    def _export_cut_intervals(self) -> None:
        if not self.pairs:
            messagebox.showwarning("Aucune paire", "Chargez d'abord une paire de vidéos avant d'exporter les découpes.")
            return
        cut_at_clap = not self.keep_pre_clap_var.get()
        export_pairs = []
        for p in self.pairs:
            cuts = normalize_cut_intervals(getattr(p, "cut_intervals", []))
            if not cuts:
                continue
            start_l, start_r, res_dur, _ = p.get_montage_params(cut_at_clap=cut_at_clap)
            export_pairs.append({
                "left_name": p.left_path.name,
                "right_name": p.right_path.name,
                "left_path": str(p.left_path),
                "right_path": str(p.right_path),
                "start_left_s": round(start_l, 4),
                "start_right_s": round(start_r, 4),
                "cut_intervals_sync": [[round(s, 3), round(e, 3)] for s, e in cuts],
                "cut_intervals_left": [[round(start_l + s, 3), round(start_l + e, 3)] for s, e in cuts],
                "cut_intervals_right": [[round(start_r + s, 3), round(start_r + e, 3)] for s, e in cuts],
            })

        if not export_pairs:
            messagebox.showinfo(
                "Aucune découpe à exporter",
                "Aucun intervalle à tronquer n'est défini pour le moment."
            )
            return

        init_dir = self.out_dir_var.get().strip() or str(self.pairs[0].left_path.parent)
        init_file = f"decoupes_3d_{self.pairs[0].left_path.stem}.json"
        save_path = filedialog.asksaveasfilename(
            title="Exporter les intervalles à tronquer (pour Monteur Vidéo 2D)",
            defaultextension=".json",
            initialdir=init_dir,
            initialfile=init_file,
            filetypes=[("Fichier JSON de découpes", "*.json"), ("Tous fichiers", "*.*")]
        )
        if not save_path:
            return

        payload = {
            "version": "1.0",
            "source": "monteur_3D_SbS",
            "keep_pre_clap": self.keep_pre_clap_var.get(),
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "pairs": export_pairs,
        }
        try:
            with open(save_path, "w", encoding="utf-8") as fp:
                json.dump(payload, fp, indent=2, ensure_ascii=False)
            self.status_var.set(f"📤 Découpes exportées vers : {Path(save_path).name}")
            messagebox.showinfo(
                "Découpes exportées",
                f"{len(export_pairs)} paire(s) avec découpes exportées dans :\n{Path(save_path).name}\n\n"
                f"Vous pouvez maintenant l'importer directement dans monteur_Video.py !"
            )
        except Exception as exc:
            messagebox.showerror("Erreur d'export", f"Impossible d'écrire le fichier :\n{exc}")

    def _on_cut_tree_double_click(self, _) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        selected = self.cut_tree.selection()
        if not selected:
            return
        vals = self.cut_tree.item(selected[0], "values")
        if not vals:
            return
        try:
            idx = int(vals[0]) - 1
        except ValueError:
            return
        pair = self.pairs[self.current_pair_idx]
        res_dur, _ = self._get_current_pair_res_dur()
        norm_cuts = normalize_cut_intervals(getattr(pair, "cut_intervals", []), max_duration=res_dur if res_dur > 0 else None)
        if 0 <= idx < len(norm_cuts):
            s_val, e_val = norm_cuts[idx]
            self.cut_start_var.set(format_timecode_mmss(s_val))
            self.cut_end_var.set(format_timecode_mmss(e_val))
            self._adjust_resulting_time(s_val - self.resulting_time)

    def _on_click_cut_timeline(self, event) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            return
        res_dur, _ = self._get_current_pair_res_dur()
        if res_dur <= 0:
            return
        W = max(1, self.cut_timeline_canvas.winfo_width())
        ratio = max(0.0, min(1.0, float(event.x) / float(W)))
        target_t = ratio * res_dur
        self._adjust_resulting_time(target_t - self.resulting_time)

    def _refresh_cuts_ui(self) -> None:
        if not hasattr(self, "cut_tree") or not hasattr(self, "cut_summary_lbl"):
            return
        self.cut_tree.delete(*self.cut_tree.get_children())
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            self.cut_summary_lbl.config(
                text="✅ Aucun intervalle tronqué — Sélectionnez une paire pour configurer les découpes.",
                foreground="#64748b"
            )
            self._draw_cut_timeline()
            return

        pair = self.pairs[self.current_pair_idx]
        res_dur, _ = self._get_current_pair_res_dur()
        norm_cuts = normalize_cut_intervals(getattr(pair, "cut_intervals", []), max_duration=res_dur if res_dur > 0 else None)
        pair.cut_intervals = norm_cuts

        for i, (s_val, e_val) in enumerate(norm_cuts):
            dur_val = max(0.0, e_val - s_val)
            self.cut_tree.insert(
                "",
                "end",
                values=(
                    i + 1,
                    f"{format_timecode_mmss(s_val)}  ({s_val:.2f}s)",
                    f"{format_timecode_mmss(e_val)}  ({e_val:.2f}s)",
                    f"-{format_timecode_mmss(dur_val)}  (-{dur_val:.2f}s)",
                ),
            )

        if not norm_cuts:
            self.cut_summary_lbl.config(
                text=(
                    f"✅ Aucun intervalle tronqué — Durée totale encodée : "
                    f"{format_timecode_mmss(res_dur)} ({format_time(res_dur)}, 100% conservé)"
                ),
                foreground="#16a34a",
            )
        else:
            kept_segs = compute_kept_segments(norm_cuts, res_dur)
            kept_dur = sum(e - s for s, e in kept_segs)
            cut_dur = max(0.0, res_dur - kept_dur)
            saved_pct = (cut_dur / res_dur * 100.0) if res_dur > 0 else 0.0
            nb_segs = len(kept_segs)
            seg_info = (
                f"assemblée sans perte à partir de {nb_segs} segments conservés"
                if nb_segs > 1
                else "1 segment continu conservé"
            )
            self.cut_summary_lbl.config(
                text=(
                    f"✂️ {len(norm_cuts)} coupe(s) : -{format_timecode_mmss(cut_dur)} retirés "
                    f"(-{saved_pct:.0f}% d'encodage économisé)   →   "
                    f"🎬 Vidéo 3D finale : {format_timecode_mmss(kept_dur)} ({seg_info})"
                ),
                foreground="#0284c7",
            )
        self._draw_cut_timeline()

    def _draw_cut_timeline(self) -> None:
        if not hasattr(self, "cut_timeline_canvas"):
            return
        c = self.cut_timeline_canvas
        c.delete("all")
        W = c.winfo_width()
        if W <= 10:
            W = 860
        H = 26

        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            c.create_text(
                W // 2, H // 2,
                text="Frise de découpage : sélectionnez une paire",
                fill="#64748b",
                font=("Helvetica", 8)
            )
            return

        pair = self.pairs[self.current_pair_idx]
        res_dur, clap_in_m = self._get_current_pair_res_dur()
        if res_dur <= 0:
            return

        norm_cuts = normalize_cut_intervals(getattr(pair, "cut_intervals", []), max_duration=res_dur)
        kept_segs = compute_kept_segments(norm_cuts, res_dur)

        # 1. Segments conservés en vert
        for s_val, e_val in kept_segs:
            x0 = int(round((s_val / res_dur) * W))
            x1 = max(x0 + 1, int(round((e_val / res_dur) * W)))
            c.create_rectangle(x0, 2, x1, H - 2, fill="#15803d", outline="#22c55e", width=1)
            if x1 - x0 >= 65:
                c.create_text(
                    (x0 + x1) // 2, H // 2,
                    text=f"✓ {format_timecode_mmss(e_val - s_val)}",
                    fill="#dcfce7",
                    font=("Helvetica", 8, "bold")
                )

        # 2. Intervalles tronqués en rouge hachuré
        for s_val, e_val in norm_cuts:
            x0 = int(round((s_val / res_dur) * W))
            x1 = max(x0 + 2, int(round((e_val / res_dur) * W)))
            c.create_rectangle(x0, 2, x1, H - 2, fill="#991b1b", outline="#ef4444", width=1)
            for hx in range(x0 + 4, x1 - 2, 8):
                c.create_line(hx, 3, max(x0, hx - 6), H - 3, fill="#dc2626", width=1)
            if x1 - x0 >= 48:
                c.create_text(
                    (x0 + x1) // 2, H // 2,
                    text=f"✂️ -{format_timecode_mmss(e_val - s_val)}",
                    fill="#fee2e2",
                    font=("Helvetica", 8, "bold")
                )

        # 3. Repère du Clap (si keep_pre_clap est actif et clap > 0)
        if self.keep_pre_clap_var.get() and 0 < clap_in_m < res_dur:
            cx = int(round((clap_in_m / res_dur) * W))
            c.create_line(cx, 0, cx, H, fill="#38bdf8", width=1, dash=(2, 2))

        # 4. Curseur actuel de la Zone 3 (ligne jaune vif + triangle)
        cur_x = max(1, min(W - 2, int(round((self.resulting_time / res_dur) * W))))
        c.create_line(cur_x, 0, cur_x, H, fill="#facc15", width=2)
        c.create_polygon(cur_x - 4, 0, cur_x + 4, 0, cur_x, 5, fill="#facc15", outline="")
        c.create_polygon(cur_x - 4, H, cur_x + 4, H, cur_x, H - 5, fill="#facc15", outline="")

    # --------------------------------------------------------------------------
    # ZONE 6 : EXPORTATION & RENDU VIDÉO 3D
    # --------------------------------------------------------------------------
    def _render_selected_pair_sample(self) -> None:
        if self.current_pair_idx < 0 or self.current_pair_idx >= len(self.pairs):
            messagebox.showwarning("Aucune paire", "Veuillez d'abord sélectionner une paire dans la liste.")
            return
        self._start_processing(single_pair_idx=self.current_pair_idx, force_sample_20s=True)

    def _start_processing(self, single_pair_idx: Optional[int] = None, force_sample_20s: bool = False) -> None:
        if not self.pairs:
            messagebox.showwarning("Aucune paire", "Veuillez d'abord scanner et associer les vidéos.")
            return

        self._save_current_settings()
        self._perform_save_calibrations()

        out_dir_str = self.out_dir_var.get().strip()
        if out_dir_str:
            p_out = Path(out_dir_str)
            final_out_dir = p_out if (p_out.is_dir() or not p_out.suffix) else p_out.parent
        else:
            final_out_dir = self.pairs[0].left_path.parent

        final_out_dir.mkdir(parents=True, exist_ok=True)

        is_full_sbs = (self.format_var.get() == "full_sbs")
        cut_at_clap = not self.keep_pre_clap_var.get()
        underwater = self.underwater_var.get()
        eco = self.eco_var.get()
        align_optique = self.align_optique_var.get()
        youtube_3d_meta = self.youtube_3d_meta_var.get()

        is_single = (single_pair_idx is not None)
        pairs_to_process = [self.pairs[single_pair_idx]] if is_single else self.pairs
        test_sample = True if force_sample_20s else self.test_sample_var.get()
        sample_dur_val = self._get_sample_duration()
        dur_tag = int(round(sample_dur_val))
        sample_duration = sample_dur_val if test_sample else None

        left_files = [p.left_path for p in pairs_to_process]
        right_files = [p.right_path for p in pairs_to_process]
        target_bitrate = estimate_bitrate(left_files, right_files, is_full_sbs)

        self.scan_btn.config(state="disabled")
        self.launch_btn.config(state="disabled")
        if hasattr(self, "sample_btn"):
            self.sample_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.progress_bar["value"] = 0

        now_str = time.strftime("%Y%m%d_%H%M%S")
        sbs_label = "FullSbS" if is_full_sbs else "HalfSbS"
        sample_tag = f"_Sample{dur_tag}s" if test_sample else ""

        tracker = SbSProgressTracker()
        self._active_tracker = tracker
        self._is_rendering = True
        self._estimates_ready = False
        self._current_render_prefix = "Préparation du rendu 3D..."
        self._last_overall_pct = 0.0
        self.status_var.set("Traitement 3D en cours... Calcul de l'estimation à partir de l'historique...")

        def refresh_status_bar() -> None:
            if not getattr(self, "_is_rendering", False):
                return
            if not getattr(self, "_estimates_ready", False):
                return
            elapsed, remaining = tracker.get_elapsed_and_remaining()
            pct = getattr(self, "_last_overall_pct", 0.0)
            est_gb = tracker.est_size_bytes / (1024**3)
            prefix = getattr(self, "_current_render_prefix", "Rendu SbS")
            if pct >= 99.9:
                self.status_var.set(f"{prefix} (100%) — Écoulé : {format_time(elapsed)} | Finalisation...")
            else:
                self.status_var.set(
                    f"{prefix} ({pct:.1f}%) — Écoulé : {format_time(elapsed)} | "
                    f"Reste : {format_time(remaining)} | Taille estimée : {est_gb:.2f} Go"
                )

        def tick_progress_timer() -> None:
            if not getattr(self, "_is_rendering", False):
                return
            if getattr(self, "_estimates_ready", False):
                refresh_status_bar()
            self.root.after(1000, tick_progress_timer)

        self.root.after(1000, tick_progress_timer)

        def worker():
            workload = compute_3d_workload_metrics(
                pairs_to_process=pairs_to_process,
                cut_at_clap=cut_at_clap,
                sample_duration=sample_duration,
            )
            pair_durations = workload["pair_durations_s"]
            total_encode_dur = max(0.5, float(workload["total_duration_s"]))
            total_encode_bytes = int(workload["total_size_bytes"])

            est_phases, est_size = estimate_3d_phases_from_history(
                total_size_bytes=total_encode_bytes,
                total_duration_s=total_encode_dur,
                is_full_sbs=is_full_sbs,
                underwater_filter=underwater,
                eco_mode=eco,
                concat_mode=False,
            )
            tracker.set_initial_estimates(est_phases, est_size)
            tracker.start()
            self._estimates_ready = True

            output_paths: list[Path] = []
            total_pairs = len(pairs_to_process)
            cumul_dur_before = 0.0

            for i, pair in enumerate(pairs_to_process):
                pair_dur = pair_durations[i]
                pair_idx_display = (single_pair_idx + 1) if is_single else (i + 1)
                sample_info = f" (Échantillon {dur_tag}s)" if test_sample else ""
                self._current_render_prefix = (
                    f"[{pair_idx_display}/{total_pairs}] Rendu SbS{sample_info} : "
                    f"{pair.left_path.name} & {pair.right_path.name}"
                )
                self.root.after(0, refresh_status_bar)

                if is_single:
                    if test_sample:
                        pair_output = final_out_dir / f"Test_Sample{dur_tag}s_Paire_{pair_idx_display:02d}_{pair.left_path.stem}_{now_str}.mp4"
                    else:
                        pair_output = final_out_dir / f"Montage_3D_Paire_{pair_idx_display:02d}_{sbs_label}_{now_str}.mp4"
                else:
                    pair_output = final_out_dir / f"Montage_3D_{sbs_label}{sample_tag}_{pair_idx_display:02d}_{pair.left_path.stem}.mp4"

                def on_pair_progress(pct: float, base_dur=cumul_dur_before, cur_dur=pair_dur):
                    done_dur = base_dur + (max(0.0, min(100.0, pct)) / 100.0) * cur_dur
                    overall_pct = min(99.9, (done_dur / total_encode_dur) * 100.0)
                    self._last_overall_pct = overall_pct
                    tracker.update_phase(1, overall_pct)
                    def _ui_upd(p=overall_pct):
                        self.progress_bar.configure(value=p)
                        refresh_status_bar()
                    self.root.after(0, _ui_upd)

                def set_proc(p):
                    self.current_ffmpeg_process = p

                try:
                    seg = render_sbs_pair(
                        pair=pair,
                        output_path=pair_output,
                        is_full_sbs=is_full_sbs,
                        cut_at_clap=cut_at_clap,
                        underwater_filter=underwater,
                        eco_mode=eco,
                        target_bitrate=target_bitrate,
                        align_optique=align_optique,
                        sample_duration=sample_duration,
                        youtube_3d_meta=youtube_3d_meta,
                        progress_callback=on_pair_progress,
                        set_process_callback=set_proc,
                    )
                    output_paths.append(seg)
                    cumul_dur_before += pair_dur
                    overall_done = min(100.0, (cumul_dur_before / total_encode_dur) * 100.0)
                    self._last_overall_pct = overall_done
                    tracker.update_phase(1, overall_done)
                    tree_idx = single_pair_idx if is_single else i
                    self.root.after(0, lambda idx=tree_idx: self._mark_pair_rendered_in_tree(idx))
                except Exception as exc:
                    self._is_rendering = False
                    self.root.after(0, lambda err=exc: self._on_error(err))
                    return

            tracker.update_phase(1, 100.0)
            elapsed_total, _ = tracker.get_elapsed_and_remaining()
            output_size_bytes = sum(p.stat().st_size for p in output_paths if p.exists())
            save_3d_processing_history(
                duration_s=elapsed_total,
                total_size_bytes=total_encode_bytes,
                total_video_duration_s=total_encode_dur,
                output_size_bytes=output_size_bytes,
                target_bitrate_bps=target_bitrate,
                is_full_sbs=is_full_sbs,
                align_optique=align_optique,
                underwater_filter=underwater,
                eco_mode=eco,
                nb_pairs=total_pairs,
                is_sample=test_sample,
                phase1_s=tracker.phase_elapsed[1] if tracker.phase_elapsed[1] > 0 else elapsed_total,
                phase2_s=0.0,
            )
            self._is_rendering = False
            self.root.after(
                0,
                lambda paths=output_paths, s=is_single, el=elapsed_total, dt=dur_tag, ts=test_sample: self._on_success_distinct(
                    paths, final_out_dir, is_single=s, elapsed_s=el, sample_dur_tag=dt, is_sample=ts
                )
            )

        threading.Thread(target=worker, daemon=True).start()

    def _mark_pair_rendered_in_tree(self, idx: int) -> None:
        children = self.tree.get_children()
        if 0 <= idx < len(children):
            row_id = children[idx]
            vals = list(self.tree.item(row_id, "values"))
            if len(vals) > 7:
                vals[7] = "✅ Exporté"
                self.tree.item(row_id, values=vals)

    def _on_success_distinct(
        self,
        output_paths: list[Path],
        out_dir: Path,
        is_single: bool = False,
        elapsed_s: float = 0.0,
        sample_dur_tag: int = 10,
        is_sample: bool = False,
    ) -> None:
        self._is_rendering = False
        self.progress_bar["value"] = 100
        self.scan_btn.config(state="normal")
        self.launch_btn.config(state="normal")
        if hasattr(self, "sample_btn"):
            self.sample_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")

        el_str = f" (Écoulé : {format_time(elapsed_s)})" if elapsed_s > 0 else ""

        if is_single and output_paths:
            p = output_paths[0]
            label_s = f"Échantillon {sample_dur_tag}s" if is_sample else "Montage 3D"
            self.status_var.set(f"{label_s} terminé avec succès : {p.name}{el_str}")
            nl = chr(10)
            msg = f"{label_s} créé avec succès{el_str} !{nl}{nl}Fichier :{nl}{p.name}{nl}{nl}Souhaitez-vous l'ouvrir dès maintenant dans votre lecteur vidéo ?"
            ans = messagebox.askyesno("Rendu 3D créé", msg)
            if ans:
                try:
                    subprocess.Popen(["open", str(p)])
                except Exception:
                    pass
        else:
            count = len(output_paths)
            self.status_var.set(f"{count} vidéo(s) 3D distincte(s) créée(s) avec succès dans : {out_dir.name}{el_str}")
            nl = chr(10)
            msg = f"{count} vidéo(s) 3D distincte(s) ont été créées avec succès{el_str} !{nl}{nl}(Aucune concaténation forcée, prêtes pour votre montage et générique){nl}{nl}Dossier de destination :{nl}{out_dir}{nl}{nl}Souhaitez-vous ouvrir ce dossier dans le Finder ?"
            ans = messagebox.askyesno("Exportation 3D terminée", msg)
            if ans:
                try:
                    subprocess.Popen(["open", str(out_dir)])
                except Exception:
                    pass

    def _on_error(self, exc: Exception) -> None:
        self._is_rendering = False
        self.scan_btn.config(state="normal")
        self.launch_btn.config(state="normal")
        if hasattr(self, "sample_btn"):
            self.sample_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")
        err_msg = str(exc)
        self.status_var.set(f"Erreur lors du rendu : {err_msg}")
        messagebox.showerror("Erreur lors du rendu", f"Le rendu a échoué :{chr(10)}{chr(10)}{err_msg}")

    def _cancel_render(self) -> None:
        if self.current_ffmpeg_process and self.current_ffmpeg_process.poll() is None:
            ans = messagebox.askyesno("Arrêter le rendu", "Voulez-vous vraiment interrompre le rendu en cours ?")
            if ans:
                try:
                    self._is_rendering = False
                    self.current_ffmpeg_process.terminate()
                    self.status_var.set("Rendu interrompu par l'utilisateur.")
                except Exception as e:
                    logging.warning(f"Erreur d'interruption FFmpeg: {e}")

    # --------------------------------------------------------------------------
    # SAUVEGARDE ET CHARGEMENT DE LA CONFIGURATION
    # --------------------------------------------------------------------------
    def _load_initial_values(self) -> None:
        self.left_dir_var.set(self.settings.get("left_dir", ""))
        self.right_dir_var.set(self.settings.get("right_dir", ""))
        self.out_dir_var.set(self.settings.get("out_dir", ""))
        self.format_var.set(self.settings.get("format", "full_sbs"))
        self.full_sbs_var.set(self.format_var.get() == "full_sbs")
        self.crop_percent_var.set(int(self.settings.get("crop_percent", 50)))
        self.show_anaglyph_var.set(self.settings.get("show_anaglyph", True))
        self.anaglyph_mode_var.set(self.settings.get("anaglyph_mode", "red_green"))
        self.anaglyph_zoom_var.set(self.settings.get("anaglyph_zoom", "fit"))
        self.align_optique_var.set(self.settings.get("align_optique", True))
        self.youtube_3d_meta_var.set(bool(self.settings.get("youtube_3d_meta", False)))

    def _save_current_settings(self) -> None:
        self.settings["left_dir"] = self.left_dir_var.get()
        self.settings["right_dir"] = self.right_dir_var.get()
        self.settings["out_dir"] = self.out_dir_var.get()
        self.settings["keep_pre_clap"] = self.keep_pre_clap_var.get()
        self.settings["sample_duration_s"] = int(round(self._get_sample_duration()))
        self.settings["format"] = self.format_var.get()
        self.settings["crop_percent"] = self.crop_percent_var.get()
        self.settings["show_anaglyph"] = self.show_anaglyph_var.get()
        self.settings["anaglyph_mode"] = self.anaglyph_mode_var.get()
        self.settings["anaglyph_zoom"] = self.anaglyph_zoom_var.get()
        self.settings["align_optique"] = self.align_optique_var.get()
        self.settings["youtube_3d_meta"] = self.youtube_3d_meta_var.get()
        save_settings(self.settings)

    def _on_window_close(self) -> None:
        self._save_current_settings()
        self._perform_save_calibrations()
        self.root.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description="Monteur Vidéo 3D Side-by-Side (SbS) à 120 FPS")
    parser.add_argument("videos", nargs="*", help="Deux vidéos ou deux dossiers en arguments positionnels (gauche droite)")
    parser.add_argument("--left", "-l", default=None, help="Vidéo ou dossier pour la Caméra Gauche")
    parser.add_argument("--right", "-r", default=None, help="Vidéo ou dossier pour la Caméra Droite")
    parser.add_argument("--video-left", "-vl", default=None, help="Fichier vidéo unique pour la Caméra Gauche")
    parser.add_argument("--video-right", "-vr", default=None, help="Fichier vidéo unique pour la Caméra Droite")
    parser.add_argument("--folder-left", default=None, help="Dossier ou vidéo de la Caméra Gauche")
    parser.add_argument("--folder-right", default=None, help="Dossier ou vidéo de la Caméra Droite")
    parser.add_argument("--output-dir", "-o", default=None, help="Dossier ou fichier de sortie pour la vidéo finale")
    parser.add_argument("--calibrations", "-c", default=None, help="Fichier JSON contenant les calages pré-enregistrés des paires")
    parser.add_argument("--pair-index", type=int, default=None, help="Index de la paire spécifique à traiter (1 pour la première paire)")
    parser.add_argument("--concat", action="store_true", help="Concatène toutes les paires en un seul fichier final (désactivé par défaut : produit des vidéos distinctes)")
    parser.add_argument("--half-sbs", action="store_true", help="Produit du Half-SbS (16:9 standard) au lieu du Full-SbS")
    parser.add_argument("--underwater-filter", action="store_true", help="Applique la correction des couleurs sous-marines")
    parser.add_argument("--eco", action="store_true", help="Mode Éco (limiter à 4 cœurs)")
    parser.add_argument("--no-align-optique", action="store_true", help="Désactive le réalignement optique par autocorrélation")
    parser.add_argument("--crop-percent", type=int, default=50, help="Pourcentage central de l'image analysé pour l'alignement optique (ex: 50)")
    parser.add_argument("--cut-at-clap", action="store_true", help="Coupe la vidéo au clap au lieu de commencer au début commun synchronisé (désactivé par défaut)")
    parser.add_argument("--youtube-3d-meta", action="store_true", help="Injecte l'atome MP4 st3d (Side-by-Side) pour YouTube et les casques VR")
    parser.add_argument("--sample-duration", type=float, default=None, help="Durée personnalisée de l'échantillon de test en secondes (ex: 10.0)")
    parser.add_argument("--sample-10s", action="store_true", help="Limite le rendu aux 10 premières secondes pour test sur échantillon")
    parser.add_argument("--sample-20s", action="store_true", help="Limite le rendu aux 20 premières secondes pour test sur échantillon")
    parser.add_argument("--gui", action="store_true", help="Force l'ouverture de l'interface graphique Tkinter")
    args = parser.parse_args()

    # Résolution des sources gauche et droite
    left_arg = args.left or args.video_left or args.folder_left
    right_arg = args.right or args.video_right or args.folder_right

    if args.videos and len(args.videos) >= 2:
        left_arg = left_arg or args.videos[0]
        right_arg = right_arg or args.videos[1]

    # Si aucune source n'est fournie ou si --gui est actif, lancement du GUI Tkinter
    if not left_arg or not right_arg or args.gui:
        root = tk.Tk()
        app = Monteur3DApp(root, initial_left=left_arg, initial_right=right_arg, auto_load=bool(left_arg and right_arg))
        root.mainloop()
        return

    # Mode CLI
    src_left = Path(left_arg)
    src_right = Path(right_arg)

    if not src_left.exists():
        print(f"Erreur : La source gauche n'existe pas : {src_left}", file=sys.stderr)
        sys.exit(1)
    if not src_right.exists():
        print(f"Erreur : La source droite n'existe pas : {src_right}", file=sys.stderr)
        sys.exit(1)

    if src_left.is_file():
        files_l = [src_left]
    elif src_left.is_dir():
        files_l = get_video_files_sorted(src_left)
    else:
        print(f"Erreur : Format non reconnu pour {src_left}", file=sys.stderr)
        sys.exit(1)

    if src_right.is_file():
        files_r = [src_right]
    elif src_right.is_dir():
        files_r = get_video_files_sorted(src_right)
    else:
        print(f"Erreur : Format non reconnu pour {src_right}", file=sys.stderr)
        sys.exit(1)

    if len(files_l) != len(files_r):
        print(f"Erreur : Nombre différent de vidéos ({len(files_l)} à gauche vs {len(files_r)} à droite)", file=sys.stderr)
        sys.exit(1)

    if not files_l:
        print("Erreur : Aucun fichier vidéo trouvé.", file=sys.stderr)
        sys.exit(1)

    is_full_sbs = not args.half_sbs
    align_optique = not args.no_align_optique
    if args.sample_duration is not None and args.sample_duration > 0:
        sample_dur = float(args.sample_duration)
    elif args.sample_10s:
        sample_dur = 10.0
    elif args.sample_20s:
        sample_dur = 20.0
    else:
        sample_dur = None
    sample_tag = f"_Sample{int(sample_dur)}s" if sample_dur else ""
    crop_factor = max(0.1, min(0.95, args.crop_percent / 100.0))
    now_str = time.strftime("%Y%m%d_%H%M%S")

    if args.output_dir:
        out_p = Path(args.output_dir)
        if out_p.suffix.lower() in {".mp4", ".mov", ".mkv", ".m4v"}:
            out_dir = out_p.parent
            final_path = out_p
        else:
            out_dir = out_p
            final_path = out_dir / f"Montage_3D_{'FullSbS' if is_full_sbs else 'HalfSbS'}{sample_tag}_{now_str}.mp4"
    elif src_left.is_dir():
        out_dir = src_left
        final_path = out_dir / f"Montage_3D_{'FullSbS' if is_full_sbs else 'HalfSbS'}{sample_tag}_{now_str}.mp4"
    else:
        out_dir = src_left.parent
        final_path = out_dir / f"Montage_3D_{'FullSbS' if is_full_sbs else 'HalfSbS'}{sample_tag}_{now_str}.mp4"

    out_dir.mkdir(parents=True, exist_ok=True)

    # Recherche des calages connus
    known_calibs = {}
    if args.calibrations:
        known_calibs.update(load_calibrations_from_file(Path(args.calibrations)))
    else:
        known_calibs.update(load_calibrations_from_file(GLOBAL_CALIBRATIONS_FILE))
        if src_left.is_dir():
            known_calibs.update(load_calibrations_from_file(src_left / CALIBRATIONS_FILENAME))
        else:
            known_calibs.update(load_calibrations_from_file(src_left.parent / CALIBRATIONS_FILENAME))
        if out_dir:
            known_calibs.update(load_calibrations_from_file(out_dir / CALIBRATIONS_FILENAME))

    pairs = []
    pairs_count = len(files_l)
    print(f"Préparation de {pairs_count} {'paire' if pairs_count == 1 else 'paires'} de vidéos...")

    restored_count = 0
    for fl, fr in zip(files_l, files_r):
        _, _, fps_str = get_video_properties(fl)
        fps = parse_fps(fps_str)
        p = SbSPairItem(fl, fr, fps=fps)

        pair_key = f"{fl.name}___{fr.name}"
        saved_c = known_calibs.get(pair_key) or known_calibs.get(fl.name)
        if saved_c and "sync_time_left" in saved_c and "sync_time_right" in saved_c:
            apply_calib_to_pair(p, saved_c)
            restored_count += 1
            align_txt = f" | Optique: dx={p.align_dx:+d} px, dy={p.align_dy:+d} px" if align_optique else ""
            print(f"  • {fl.name} & {fr.name} -> [Calage restauré] Décalage: {p.offset_frames:+d} f ({p.offset_frames/fps:+.3f}s){align_txt}")
        else:
            p.auto_sync()
            if align_optique:
                p.auto_align(max_duration_s=20.0, crop_factor=crop_factor)
                align_txt = f" | Optique (zone {args.crop_percent}%): dx={p.align_dx:+d} px, dy={p.align_dy:+d} px (conf={p.align_confidence:.0%})"
            else:
                align_txt = ""
            print(f"  • {fl.name} & {fr.name} -> [Auto-détection] Décalage: {p.offset_frames:+d} f ({p.offset_frames/fps:+.3f}s){align_txt}")

        pairs.append(p)

    if restored_count > 0:
        print(f"--> {restored_count}/{len(pairs)} calages pré-enregistrés appliqués avec succès !")

    if args.pair_index is not None:
        idx = args.pair_index - 1
        if 0 <= idx < len(pairs):
            pairs = [pairs[idx]]
            print(f"--> Traitement limité à la paire #{args.pair_index} ({pairs[0].left_path.name})")
        else:
            print(f"Erreur : Index de paire #{args.pair_index} invalide (doit être entre 1 et {len(pairs)})", file=sys.stderr)
            sys.exit(1)

    target_bitrate = estimate_bitrate(files_l, files_r, is_full_sbs)
    workload_cli = compute_3d_workload_metrics(
        pairs_to_process=pairs,
        cut_at_clap=args.cut_at_clap,
        sample_duration=sample_dur,
    )
    est_phases_cli, est_size_cli = estimate_3d_phases_from_history(
        total_size_bytes=int(workload_cli["total_size_bytes"]),
        total_duration_s=float(workload_cli["total_duration_s"]),
        is_full_sbs=is_full_sbs,
        underwater_filter=args.underwater_filter,
        eco_mode=args.eco,
        concat_mode=bool(args.concat and len(pairs) > 1),
    )
    est_tot_cli = sum(est_phases_cli.values())
    print(f"--> Durée de traitement estimée : {format_time(est_tot_cli)} | Taille estimée : {est_size_cli / (1024**3):.2f} Go")

    t0_cli = time.time()
    output_files = []

    for i, p in enumerate(pairs):
        sample_info = f" (Échantillon {int(sample_dur)}s)" if sample_dur else ""
        pair_out = out_dir / f"Montage_3D_{'FullSbS' if is_full_sbs else 'HalfSbS'}{sample_tag}_{i+1:02d}_{p.left_path.stem}.mp4"
        print(f"[{i+1}/{len(pairs)}] Rendu SbS{sample_info} : {p.left_path.name} & {p.right_path.name} -> {pair_out.name}...")
        seg = render_sbs_pair(
            pair=p,
            output_path=pair_out,
            is_full_sbs=is_full_sbs,
            cut_at_clap=args.cut_at_clap,
            underwater_filter=args.underwater_filter,
            eco_mode=args.eco,
            target_bitrate=target_bitrate,
            align_optique=align_optique,
            sample_duration=sample_dur,
            youtube_3d_meta=bool(args.youtube_3d_meta),
        )
        output_files.append(seg)

    t_p1_cli = time.time() - t0_cli
    t_p2_cli = 0.0
    if args.concat and len(output_files) > 1:
        t0_c = time.time()
        final_concat = out_dir / f"Montage_3D_{'FullSbS' if is_full_sbs else 'HalfSbS'}{sample_tag}_Concat_{now_str}.mp4"
        print("Concaténation finale en un seul fichier...")
        res = concat_sbs_segments(output_files, final_concat, youtube_3d_meta=bool(args.youtube_3d_meta))
        t_p2_cli = time.time() - t0_c
        out_size_cli = res.stat().st_size if res.exists() else 0
        print(f"Vidéo 3D concaténée créée avec succès : {res} (Écoulé : {format_time(t_p1_cli + t_p2_cli)})")
    else:
        out_size_cli = sum(f.stat().st_size for f in output_files if f.exists())
        print(f"--> {len(output_files)} vidéo(s) 3D distincte(s) créée(s) avec succès dans : {out_dir} (Écoulé : {format_time(t_p1_cli)})")

    save_3d_processing_history(
        duration_s=t_p1_cli + t_p2_cli,
        total_size_bytes=int(workload_cli["total_size_bytes"]),
        total_video_duration_s=float(workload_cli["total_duration_s"]),
        output_size_bytes=out_size_cli,
        target_bitrate_bps=target_bitrate,
        is_full_sbs=is_full_sbs,
        align_optique=align_optique,
        underwater_filter=args.underwater_filter,
        eco_mode=args.eco,
        nb_pairs=len(pairs),
        is_sample=bool(sample_dur is not None),
        phase1_s=t_p1_cli,
        phase2_s=t_p2_cli,
    )


if __name__ == "__main__":
    main()
