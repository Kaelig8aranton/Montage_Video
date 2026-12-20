# Montage Vidéo (`monteur_Video.py` & `monteur_3D_SbS.py`)

Suite de deux outils Python (interface Tkinter + FFmpeg / Pillow) conçus pour automatiser le montage de vidéos de sport (notamment caméras d'action DJI en 4K / 120 FPS, 2D et 3D stéréoscopique).

---

## 1. `monteur_Video.py` — Concaténation HEVC, Découpage & Générique

Outil de montage vidéo 2D (et compatibilité 3D déjà encodée) permettant d'assembler automatiquement des rushs en une vidéo finale prête pour YouTube ou l'archivage.

### Utilité & fonctionnalités
- **Concaténation automatique** : assemble toutes les vidéos d'un dossier (ou génère 1 vidéo par sous-dossier en mode batch).
- **Normalisation intelligente** : détecte résolution, orientation (`rotation=90°/270°`), FPS et colorimétrie, et utilise la copie directe (`-c:v copy`) lorsque possible ou réencode en HEVC matériel (`hevc_videotoolbox` sur macOS / VAAPI Linux / `libx265`).
- **Générique dynamique** : ajoute un générique de début avec incrustation de texte personnalisée (Saison, Date, Épisode, et automatiquement le nom du sous-dossier en 4e ligne en mode sous-dossiers).
- **Découpage avant encodage** : permet de tronquer des intervalles inutiles (saisie manuelle ou import `.json` depuis `monteur_3D_SbS.py` avec conversion automatique du décalage clap) pour ne pas encoder les temps morts.
- **Correction sous-marine & Mode Éco** : filtre optionnel pour les vidéos de plongée/hockey subaquatique et limitation des cœurs CPU.
- **Reprise & Vérification** : cache de segments pour reprise après interruption, nettoyage automatique des caches obsolètes et détection des gels d'image en fin de montage.

---

## 2. `monteur_3D_SbS.py` — Monteur 3D Stéréoscopique Side-by-Side (SbS)

Outil dédié à la fusion de deux flux vidéo filmés simultanément (caméra Gauche + caméra Droite) en une vidéo 3D **Side-by-Side** (Full SbS ou Half SbS).

### Utilité & fonctionnalités
- **Synchronisation audio & visuelle à la frame près** : détection automatique du clap sonore sur les deux pistes, affichage des formes d'onde et ajustement fin image par image.
- **Alignement optique stéréoscopique** : viseur anaglyphe rouge/cyan interactif avec réglage horizontal (`X` / convergence) et vertical (`Y`), plus calcul automatique de l'alignement.
- **Découpage avant encodage** : définition d'intervalles à tronquer sur la timeline synchronisée, avec export `.json` réutilisable directement dans `monteur_Video.py`.
- **Encodage 3D HEVC** : génération en **Full SbS** (résolution doublée) ou **Half SbS** (16:9 standard pour vidéoprojecteur 3D DLP-Link), mixage audio stéréo réel (`G -> Oreille G`, `D -> Oreille D`) et métadonnée 3D `st3d` optionnelle pour YouTube / casques VR.

---

## Prérequis

- Python 3.10+ (avec `tkinter`)
- `ffmpeg` et `ffprobe` installés et accessibles dans le `PATH`
- Dépendances Python : `Pillow` (et `numpy` / `opencv-python` selon les fonctions d'analyse)
